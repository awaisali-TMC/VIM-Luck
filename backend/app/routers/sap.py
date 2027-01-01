"""
SAP integration endpoints — fetch POs from SAP, sync to local DB, post invoices.

  GET  /api/sap/test           — test SAP connectivity
  GET  /api/sap/pos            — fetch PO list from SAP (live)
  GET  /api/sap/pos/{po_number} — fetch single PO detail from SAP
  POST /api/sap/pos/{po_number}/sync — sync a SAP PO into local database
  POST /api/sap/pos/sync-all   — sync all SAP POs into local database
  POST /api/sap/invoices/{id}/post — post an invoice to SAP (MIRO)
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.config import settings
from app.models.invoice import Invoice, InvoiceLineItem, InvoiceStatus
from app.models.purchase_order import PurchaseOrder, POLineItem
from app.models.internal_user import InternalUser
from app.security import get_current_internal_user, require_admin
from app.routers.role_permissions import role_labels, humanize_role
from app.services.duplicate_detection import duplicate_block_message, find_key_duplicates
from app.services.gr_suggest import (
    billed_by_po_item, choose_grs, freight_on_other_invoices, sibling_choices, suggest_freight, suggest_grs, why_not_suggested,
)
from app.services import sap_messages
from app.services.sap_credentials import decrypt_sap_password
from app.services.srn_list import check_receipts, listed_numbers
from app.services.invoice_line_rules import (
    find_zero_quantity_goods,
    route_invoice_lines,
    unrouted_lines_message,
    zero_quantity_message,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/sap", tags=["sap"])


def _sap_error_detail(exc: Exception) -> str:
    """One-line, safe summary of an RFC/SAP exception for the UI banner.

    PyRFC/ctypes RFC errors carry the SAP key (e.g. ``RFC_LOGON_FAILURE``) and a
    short message; surface that instead of a bare "see server logs" so staff can
    act on it without opening the console. Never includes credentials — RFC error
    messages carry none — and is capped to one line.
    """
    key = getattr(exc, "key", None)  # pyrfc sets .key, e.g. "RFC_LOGON_FAILURE"
    raw = (getattr(exc, "message", None) or str(exc) or "").strip()
    msg = raw.splitlines()[0][:300] if raw else type(exc).__name__
    return f"{key}: {msg}" if key and key not in msg else msg

# Only these roles may park/post (or dry-run validate) an invoice to SAP.
SAP_PARK_ROLES = ("admin", "ap_operator")


def _ensure_dll():
    """Add DLL directory so sapnwrfc.dll is findable."""
    try:
        os.add_dll_directory(os.path.join(settings.SAP_NWRFC_SDK_PATH, "lib"))
    except (OSError, AttributeError):
        pass


def _sap_mode() -> str:
    """"live" or "fake" — which connector is actually answering.

    Reported on every SAP response that could be mistaken for evidence. A green
    run against the fixture connector proves the app's plumbing, not that SAP
    accepted anything, and nobody reading a screenshot should have to guess which
    they are looking at.
    """
    return "fake" if (settings.SAP_MODE == "fake" and settings.DEBUG) else "live"


def _sap_target() -> dict:
    """Mode plus the system that was actually contacted.

    In fake mode the SAP_* settings still hold the live landscape's address, and
    echoing it back would put a real SAP host on screen beside a green tick for a
    system nothing ever spoke to. Report the fixture connector instead.
    """
    if _sap_mode() == "fake":
        return {"mode": "fake", "host": "in-process fixtures", "client": "n/a"}
    return {"mode": "live", "host": settings.SAP_ASHOST, "client": settings.SAP_CLIENT}


@router.get("/test")
async def test_connection():
    """Test SAP RFC connectivity — returns system info on success."""
    _ensure_dll()
    try:
        from app.services.sap_connector import SAPConnector
        sap = SAPConnector()
        sap.connect()
        ping_ok = sap.ping()
        info = sap.get_system_info()
        sap.disconnect()
        return {
            "connected": True,
            "ping": ping_ok,
            "system_info": info,
            **_sap_target(),
            "sysid": settings.SAP_SYSID if _sap_mode() == "live" else "FAKE",
        }
    except Exception as e:
        logger.warning("SAP connection check failed: %s", e)
        return {
            "connected": False,
            "error": "SAP connection failed — see server logs for details.",
            **_sap_target(),
        }


@router.post("/users/{user_id}/login-test")
async def test_user_sap_login(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: InternalUser = Depends(require_admin),
):
    """Admin: verify a user's stored SAP employee login actually authenticates
    over RFC.

    The workflow step logs into SAP *as this user* (their SAP ID + password), so
    those credentials must succeed over RFC before that can run — the document
    park itself uses TMC_VIM and is unaffected. This pings SAP under the user's
    identity and reports the real RFC reason (e.g. RFC_LOGON_FAILURE) on failure,
    so a wrong/expired password or missing S_RFC authorization is obvious here
    rather than surfacing only when a park tries to start the workflow.
    """
    from app.services.sap_credentials import set_sap_identity, decrypt_sap_password

    result = await db.execute(select(InternalUser).where(InternalUser.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if not (target.sap_username or "").strip():
        raise HTTPException(status_code=400, detail="This user has no SAP username set.")
    if not target.sap_password_enc:
        raise HTTPException(status_code=400, detail="This user has no SAP password saved.")

    if _sap_mode() == "fake":
        return {
            "ok": True,
            "sap_username": target.sap_username,
            "detail": "Fake SAP mode — no real RFC logon is performed on this instance.",
            **_sap_target(),
        }

    _ensure_dll()
    set_sap_identity(target.sap_username, decrypt_sap_password(target.sap_password_enc))
    try:
        from app.services.sap_connector import SAPConnector
        sap = SAPConnector()
        sap.connect()
        ok = sap.ping()
        sap.disconnect()
        return {"ok": bool(ok), "sap_username": target.sap_username, **_sap_target()}
    except Exception as exc:
        logger.warning(
            "SAP login test failed for user %s (%s): %s", user_id, target.sap_username, exc
        )
        from app.services.sap_auth_log import log_rfc_failure
        log_rfc_failure("per-user RFC login test", exc, rfc_user=target.sap_username,
                        actor=f"{target.id}:{target.email}", function="RFC_PING")
        return {
            "ok": False,
            "sap_username": target.sap_username,
            "detail": _sap_error_detail(exc),
            **_sap_target(),
        }
    finally:
        set_sap_identity(None, None)


# ── SAP employee login + approval-hierarchy check (services/sap_employee.py) ──

class EmployeeLoginRequest(BaseModel):
    user_id: str
    password: str


class HierarchyCheckRequest(BaseModel):
    amount: float
    currency: Optional[str] = None


def _employee_status(enabled: bool, user: InternalUser, check: dict | None = None) -> dict:
    return {
        "enabled": enabled,
        "hierarchy_check_enabled": settings.SAP_HIERARCHY_CHECK_ENABLED,
        "signed_in": bool(check and check.get("ok")),
        "pernr": (check or {}).get("pernr") or user.sap_username or "",
        "name": (check or {}).get("name", ""),
        "message": (check or {}).get("message", ""),
        "unreachable": bool((check or {}).get("unreachable")),
        "mode": _sap_mode(),
    }


@router.get("/employee-login")
async def get_employee_login(
    user: InternalUser = Depends(get_current_internal_user),
):
    """Is the current user signed in to SAP as an employee?

    Re-checks the stored SAP ID + password with the login service each time, so a
    changed or expired SAP password shows up on the Upload page rather than as a
    workflow that resolves to no approver.
    """
    import asyncio
    from app.services.sap_employee import verify_employee_login

    if not settings.SAP_EMPLOYEE_LOGIN_ENABLED:
        return _employee_status(False, user)
    if not (user.sap_username or "").strip() or not user.sap_password_enc:
        return _employee_status(True, user)
    check = await asyncio.to_thread(
        verify_employee_login, user.sap_username, decrypt_sap_password(user.sap_password_enc),
        f"{user.id}:{user.email}",
    )
    return _employee_status(True, user, check)


@router.post("/employee-login")
async def employee_login(
    req: EmployeeLoginRequest,
    db: AsyncSession = Depends(get_db),
    user: InternalUser = Depends(get_current_internal_user),
):
    """Sign the current user in to SAP with their employee ID + password.

    On success the ID (as an 8-digit PERNR) and the encrypted password are
    stored on the user — the same fields Admin → Users sets — so the parking
    workflow sends them as USERI / PWDI. A failed login changes nothing.
    """
    import asyncio
    from app.services.sap_credentials import encrypt_sap_password
    from app.services.sap_employee import verify_employee_login

    if not settings.SAP_EMPLOYEE_LOGIN_ENABLED:
        raise HTTPException(status_code=400, detail="SAP employee login is not enabled on this instance.")
    check = await asyncio.to_thread(verify_employee_login, req.user_id, req.password,
                                    f"{user.id}:{user.email}")
    if not check["ok"]:
        raise HTTPException(
            status_code=502 if check.get("unreachable") else 401,
            detail=check["message"] or "SAP login failed.",
        )
    user.sap_username = check["pernr"]
    user.sap_password_enc = encrypt_sap_password(req.password)
    await db.commit()
    logger.info("User %s signed in to SAP as employee %s", user.id, check["pernr"])
    return _employee_status(True, user, check)


async def _hierarchy_or_error(user: InternalUser, amount, currency: str) -> dict:
    """Run ZINI_VERIFY for the user's SAP employee ID. Raises when it cannot run."""
    import asyncio
    from app.services.sap_employee import check_hierarchy_now

    if not (user.sap_username or "").strip():
        raise HTTPException(
            status_code=422,
            detail="Sign in with your SAP employee ID (Upload Invoice page) before the "
                   "SAP approval hierarchy can be checked.",
        )
    _ensure_dll()
    try:
        return await asyncio.to_thread(check_hierarchy_now, user.sap_username, amount, currency,
                                       f"{user.id}:{user.email}")
    except Exception as exc:
        logger.exception("%s failed for %s", settings.SAP_HIERARCHY_RFC, user.sap_username)
        raise HTTPException(
            status_code=502,
            detail=f"SAP approval-hierarchy check ({settings.SAP_HIERARCHY_RFC}) failed: "
                   f"{_sap_error_detail(exc)}",
        )


@router.get("/auth-log", dependencies=[Depends(require_admin)])
async def sap_auth_log(lines: int = Query(200, ge=1, le=2000)):
    """Admin: the tail of the SAP authorization log (services/sap_auth_log.py) —
    login-service and RFC auth failures with a hint for the Basis team.
    Contains no passwords."""
    from app.services.sap_auth_log import log_file_path, tail
    return {"file": log_file_path() or None, "lines": tail(lines)}


@router.post("/hierarchy-check")
async def hierarchy_check(
    req: HierarchyCheckRequest,
    user: InternalUser = Depends(get_current_internal_user),
):
    """ZINI_VERIFY for the current user and an amount — shown on the review screen."""
    if not settings.SAP_HIERARCHY_CHECK_ENABLED:
        return {"enabled": False}
    if not settings.SAP_ENABLED:
        return {"enabled": False}
    result = await _hierarchy_or_error(user, req.amount, req.currency or "")
    return {"enabled": True, **result, **_sap_target()}


class ExchangeRateRequest(BaseModel):
    from_currency: str          # e.g. "CAD"
    to_currency: str            # e.g. "USD"
    rate_type: str = "M"        # M = standard, EURX, etc.
    valid_from: str             # YYYY-MM-DD
    rate: float                 # e.g. 0.73
    rate_indirect: Optional[float] = None  # indirect quotation (1/rate)


@router.post("/exchange-rate")
async def create_exchange_rate(req: ExchangeRateRequest):
    """
    Maintain a currency exchange rate in SAP via BAPI_EXCHANGERATE_CREATEMULTIPLE.

    This is the correct standard BAPI in S/4HANA — it accepts a RATE_LIST table
    and supports UPSERT (create OR update). Equivalent to transaction OB08.
    """
    _ensure_dll()
    try:
        from app.services.sap_connector import SAPConnector
        sap = SAPConnector()
        sap.connect()

        # Format date to SAP format YYYYMMDD
        valid_from = req.valid_from.replace("-", "").replace("/", "").replace(".", "")

        # Build the rate row — fields match TCURR / OB08 columns
        rate_row = {
            "RATE_TYPE": req.rate_type.upper(),
            "FROM_CURR": req.from_currency.upper(),
            "TO_CURRNCY": req.to_currency.upper(),
            "VALID_FROM": valid_from,
            "EXCH_RATE": str(req.rate),
            "FROM_FACTOR": "1",
            "TO_FACTOR": "1",
        }
        if req.rate_indirect:
            rate_row["EXCH_RATE_V"] = str(req.rate_indirect)

        # BAPI_EXCHANGERATE_CREATEMULTIPLE: takes RATE_LIST as a TABLE, with UPSERT flag
        result = sap.call(
            "BAPI_EXCHANGERATE_CREATEMULTIPLE",
            UPSERT_ALLOWED="X",  # allow updating existing rates
            input_tables={
                "RATE_LIST": [rate_row],
            },
            tables=["RETURN"],
            table_fields={
                "RETURN": ["TYPE", "ID", "NUMBER", "MESSAGE", "MESSAGE_V1", "MESSAGE_V2"],
            },
        )

        return_msgs = result.get("RETURN", [])
        errors = [m for m in return_msgs if m.get("TYPE", "").strip() in ("E", "A")]
        successes = [m for m in return_msgs if m.get("TYPE", "").strip() in ("S", "I")]

        if errors:
            error_texts = [m.get("MESSAGE", "Unknown error") for m in errors]
            try:
                sap.call("BAPI_TRANSACTION_ROLLBACK")
            except Exception:
                pass
            sap.disconnect()
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "; ".join(error_texts),
                    "return_messages": return_msgs,
                },
            )

        # Commit so the rate is persisted to TCURR
        sap.call("BAPI_TRANSACTION_COMMIT", WAIT="X")
        sap.disconnect()

        return {
            "success": True,
            "marker": "NEW_CODE_V2",
            "bapi_used": "BAPI_EXCHANGERATE_CREATEMULTIPLE",
            "message": (
                f"Exchange rate {req.from_currency}/{req.to_currency} = {req.rate} "
                f"set for {req.valid_from} (type: {req.rate_type})"
            ),
            "successes": [m.get("MESSAGE") for m in successes],
            "msg_count": len(return_msgs),
            "return_messages": return_msgs,
        }

    except HTTPException:
        raise
    except Exception as e:
        # If BAPI_EXCHANGERATE_CREATEMULTIPLE doesn't exist, fall back to single-create BAPI
        if "GetFunctionDesc" in str(e) or "not found" in str(e).lower():
            return await _create_rate_fallback(req)
        logger.exception("Exchange rate creation failed")
        raise HTTPException(status_code=500, detail="Exchange rate creation failed — see server logs.")


async def _create_rate_fallback(req: ExchangeRateRequest):
    """Fallback to BAPI_EXCHANGERATE_CREATE (older systems) if MULTIPLE not available."""
    from app.services.sap_connector import SAPConnector
    sap = SAPConnector()
    sap.connect()

    valid_from = req.valid_from.replace("-", "").replace("/", "").replace(".", "")
    exch_rate = {
        "RATE_TYPE": req.rate_type.upper(),
        "FROM_CURR": req.from_currency.upper(),
        "TO_CURRNCY": req.to_currency.upper(),
        "VALID_FROM": valid_from,
        "EXCH_RATE": str(req.rate),
        "FROM_FACTOR": "1",
        "TO_FACTOR": "1",
    }
    result = sap.call(
        "BAPI_EXCHANGERATE_CREATE",
        input_structures={"EXCH_RATE": exch_rate},
        tables=["RETURN"],
        table_fields={"RETURN": ["TYPE", "ID", "NUMBER", "MESSAGE", "MESSAGE_V1", "MESSAGE_V2"]},
    )
    return_msgs = result.get("RETURN", [])
    errors = [m for m in return_msgs if m.get("TYPE", "").strip() in ("E", "A")]
    if errors:
        sap.disconnect()
        raise HTTPException(
            status_code=422,
            detail={"message": "; ".join(m.get("MESSAGE", "") for m in errors), "return_messages": return_msgs},
        )
    sap.call("BAPI_TRANSACTION_COMMIT", WAIT="X")
    sap.disconnect()
    return {
        "success": True,
        "message": f"Exchange rate {req.from_currency}/{req.to_currency} = {req.rate} set (fallback BAPI)",
        "return_messages": return_msgs,
    }


@router.get("/vendors", dependencies=[Depends(require_admin)])
async def search_sap_vendors(
    search: str = Query(..., min_length=2, max_length=60),
    max_rows: int = Query(20, ge=1, le=50),
):
    """Live SAP vendor-master search — powers the admin "Add from SAP" supplier
    onboarding picker. Digit queries match the vendor number, text queries the
    name. Admin-only."""
    _ensure_dll()
    try:
        from app.services.sap_po_service import search_vendors
        vendors = search_vendors(search, max_rows=max_rows)
        return {"vendors": vendors, "count": len(vendors)}
    except Exception:
        logger.exception("SAP vendor search failed for %r", search)
        raise HTTPException(
            status_code=502,
            detail="SAP vendor search failed — check SAP connectivity and try again.",
        )


@router.get("/pos")
async def list_sap_pos(
    max_rows: int = Query(100, ge=1, le=500),
    company_code: str = None,
    vendor: str = None,
):
    """Fetch PO list directly from SAP (live query, not cached)."""
    _ensure_dll()
    try:
        from app.services.sap_po_service import fetch_po_list
        pos = fetch_po_list(max_rows=max_rows, company_code=company_code, vendor=vendor)
        return {"pos": pos, "total": len(pos), "source": "sap_live"}
    except Exception:
        logger.exception("SAP PO fetch failed")
        raise HTTPException(status_code=500, detail="SAP PO fetch failed — see server logs.")


@router.get("/pos/{po_number}")
async def get_sap_po_detail(po_number: str):
    """Fetch a single PO with line items from SAP."""
    _ensure_dll()
    try:
        from app.services.sap_po_service import fetch_po_detail
        detail = fetch_po_detail(po_number)
        if not detail:
            raise HTTPException(status_code=404, detail=f"PO {po_number} not found in SAP")
        return detail
    except HTTPException:
        raise
    except Exception:
        logger.exception("SAP PO detail fetch failed for %s", po_number)
        raise HTTPException(status_code=500, detail="SAP PO detail fetch failed — see server logs.")


@router.get("/reference-lookup")
async def reference_lookup(category: str, number: str, db: AsyncSession = Depends(get_db)):
    """MIR7 reference document category 2 (Delivery Note) / 4 (Service Entry Sheet):
    the PO and goods receipts behind that number, with the PO synced into VIM so
    the invoice can be matched to it. One PO only (several POs on one invoice is
    not built yet)."""
    _ensure_dll()
    from app.services.sap_po_service import find_grs_by_reference
    try:
        found = await asyncio.to_thread(find_grs_by_reference, category, number)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Reference lookup failed: %s %s", category, number)
        raise HTTPException(status_code=502, detail="Could not read goods receipts from SAP — see server logs.")
    label = "delivery note" if category == "delivery_note" else "service entry sheet"
    if not found["po_numbers"]:
        raise HTTPException(status_code=404, detail=f"No goods receipt in SAP refers to {label} {found['number']}.")
    if len(found["po_numbers"]) > 1:
        raise HTTPException(status_code=409, detail=(
            f"{label.capitalize()} {found['number']} is on several POs ({', '.join(found['po_numbers'])}). "
            "An invoice is matched to one PO: select the PO instead."))
    po_number = found["po_numbers"][0]
    po = (await db.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == po_number))).scalar_one_or_none()
    if po is None:
        try:
            await sync_single_po(po_number, db)
        except HTTPException as e:
            if e.status_code != 409:
                raise
        po = (await db.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == po_number))).scalar_one_or_none()
    if po is None:
        raise HTTPException(status_code=502, detail=f"PO {po_number} could not be loaded from SAP.")
    return {**found, "po_id": po.id, "po_number": po.po_number, "vendor_name": po.vendor_name,
            "total_amount": po.total_amount, "currency": po.currency}


@router.post("/pos/{po_number}/sync")
async def sync_single_po(po_number: str, db: AsyncSession = Depends(get_db)):
    """Fetch a PO from SAP and save/update it in the local database."""
    _ensure_dll()
    try:
        from app.services.sap_po_service import fetch_po_detail, sync_po_to_db

        # Check if PO already exists locally
        existing = await db.execute(
            select(PurchaseOrder).where(PurchaseOrder.po_number == po_number.strip())
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=409,
                detail=f"PO {po_number} already exists in local database"
            )

        # Fetch from SAP
        sap_po = fetch_po_detail(po_number)
        if not sap_po:
            raise HTTPException(status_code=404, detail=f"PO {po_number} not found in SAP")

        # Convert to local format
        po_data = sync_po_to_db(sap_po, None)

        # Save to DB
        po = PurchaseOrder(
            po_number=po_data["po_number"],
            vendor_name=po_data["vendor_name"],
            sap_vendor_number=(sap_po.get("vendor_number") or "").strip() or None,
            company_code=po_data["company_code"],
            vendor_ntn=po_data["vendor_ntn"], vendor_tax_numbers=po_data["vendor_tax_numbers"],
            po_date=po_data["po_date"],
            po_type=po_data["po_type"],
            total_amount=po_data["total_amount"],
            currency=po_data["currency"],
            status=po_data["status"],
            notes=po_data["notes"],
            source_type="sap",
        )
        db.add(po)
        await db.flush()

        for li_data in po_data["line_items"]:
            li = POLineItem(
                po_id=po.id,
                item_number=li_data["item_number"],
                description=li_data["description"],
                quantity=li_data["quantity"],
                unit=li_data["unit"],
                price_unit=li_data["price_unit"],
                unit_price=li_data["unit_price"],
                amount=li_data["amount"],
            )
            db.add(li)

        await db.commit()
        await db.refresh(po)

        logger.info(f"Synced PO {po_number} from SAP (id={po.id}, {len(po_data['line_items'])} items)")

        return {
            "message": f"PO {po_number} synced successfully",
            "po_id": po.id,
            "line_items_count": len(po_data["line_items"]),
            "vendor_name": po_data["vendor_name"],
            "total_amount": po_data["total_amount"],
        }

    except HTTPException:
        raise
    except Exception:
        logger.exception("SAP PO sync failed for %s", po_number)
        raise HTTPException(status_code=500, detail="SAP PO sync failed — see server logs.")


@router.post("/pos/sync-all")
async def sync_all_pos(
    max_rows: int = Query(100, ge=1, le=500),
    company_code: str = None,
    db: AsyncSession = Depends(get_db),
):
    """Fetch all POs from SAP and sync new ones into local database."""
    _ensure_dll()
    try:
        from app.services.sap_po_service import fetch_po_list, fetch_po_detail, sync_po_to_db

        # Get list from SAP
        sap_pos = fetch_po_list(max_rows=max_rows, company_code=company_code)

        synced = 0
        skipped = 0
        errors = []

        for sap_po in sap_pos:
            po_number = sap_po["po_number"]

            # Check if already exists
            existing = await db.execute(
                select(PurchaseOrder).where(PurchaseOrder.po_number == po_number)
            )
            if existing.scalar_one_or_none():
                skipped += 1
                continue

            try:
                # Fetch detail with line items
                detail = fetch_po_detail(po_number)
                if not detail:
                    skipped += 1
                    continue

                po_data = sync_po_to_db(detail, None)

                po = PurchaseOrder(
                    po_number=po_data["po_number"],
                    vendor_name=po_data["vendor_name"],
                    sap_vendor_number=(detail.get("vendor_number") or "").strip() or None,
                    company_code=po_data["company_code"],
                    vendor_ntn=po_data["vendor_ntn"], vendor_tax_numbers=po_data["vendor_tax_numbers"],
                    po_date=po_data["po_date"],
                    po_type=po_data["po_type"],
                    total_amount=po_data["total_amount"],
                    currency=po_data["currency"],
                    status=po_data["status"],
                    notes=po_data["notes"],
                    source_type="sap",
                )
                db.add(po)
                await db.flush()

                for li_data in po_data["line_items"]:
                    li = POLineItem(
                        po_id=po.id,
                        item_number=li_data["item_number"],
                        description=li_data["description"],
                        quantity=li_data["quantity"],
                        unit=li_data["unit"],
                        price_unit=li_data["price_unit"],
                        unit_price=li_data["unit_price"],
                        amount=li_data["amount"],
                    )
                    db.add(li)

                synced += 1

            except Exception:
                logger.exception("Sync failed for PO %s", po_number)
                errors.append(f"PO {po_number}: sync failed (see server logs)")

        await db.commit()

        return {
            "message": f"Sync complete: {synced} new, {skipped} already existed",
            "synced": synced,
            "skipped": skipped,
            "total_in_sap": len(sap_pos),
            "errors": errors[:10],  # limit error messages
        }

    except Exception:
        logger.exception("SAP sync-all failed")
        raise HTTPException(status_code=500, detail="SAP sync-all failed — see server logs.")


# ══════════════════════════════════════════════════════════════════════════════
#  Goods Received Notes (GRN) from SAP
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/pos/{po_number}/grn")
async def get_sap_grn(po_number: str):
    """Fetch goods-receipt notes (GRNs) for a PO live from SAP (EKBE history)."""
    _ensure_dll()
    try:
        from app.services.sap_po_service import fetch_grn_for_po
        grns = fetch_grn_for_po(po_number)
        return {
            "po_number": po_number.strip(),
            "grns": grns,
            "total": len(grns),
            "source": "sap_live",
        }
    except Exception:
        logger.exception("SAP GRN fetch failed for %s", po_number)
        raise HTTPException(status_code=500, detail="SAP GRN fetch failed — see server logs.")


@router.get("/invoices/{invoice_id}/open-grs")
async def get_invoice_open_grs(invoice_id: int, db: AsyncSession = Depends(get_db)):
    """Lucky Cement (observation F): goods receipts of the invoice's matched PO
    that are not yet fully invoiced (live from SAP EKBE), with the ones this
    invoice has selected; plus the closed ones and what else EKBE holds, so an
    empty list explains itself."""
    from app.models.purchase_order import PurchaseOrder
    inv = (await db.execute(select(Invoice).options(selectinload(Invoice.line_items))
                            .where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    selected = json.loads(inv.parking_gr_refs) if inv.parking_gr_refs else []
    if not inv.matched_po_id:
        return {"po_number": None, "grs": [], "selected": selected, "message": "Match a PO first."}
    po = (await db.execute(select(PurchaseOrder).options(selectinload(PurchaseOrder.line_items))
                           .where(PurchaseOrder.id == inv.matched_po_id))).scalar_one_or_none()
    if not po:
        return {"po_number": None, "grs": [], "selected": selected}
    if not settings.SAP_ENABLED:
        return {"po_number": po.po_number, "grs": [], "selected": selected, "message": "SAP is not enabled."}
    _ensure_dll()
    from app.services.invoice_pos import extra_po_ids as _extra_po_ids
    if _extra_po_ids(inv):
        return await _open_grs_several_pos(db, inv, po, selected)
    from app.services.sap_po_service import fetch_gr_overview
    try:
        ov = await asyncio.to_thread(fetch_gr_overview, po.po_number)
    except Exception as exc:
        logger.exception("Open-GR read failed for PO %s", po.po_number)
        reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
        raise HTTPException(status_code=502, detail=f"Could not read goods receipts from SAP — {reason}")
    lines = {li.item_number: li for li in po.line_items}
    for g in ov["open"] + ov["closed"]:
        li = lines.get(g["po_item"])
        g["description"] = li.description if li else ""
        g["unit"] = (li.unit if li else "") or ""
    receipts = json.loads(inv.srn_list) if inv.srn_list else []
    for g in ov["open"]:
        g["listed"] = bool(listed_numbers(receipts, g))
    return {"po_number": po.po_number, "po_numbers": [po.po_number], "grs": ov["open"], "closed": ov["closed"],
            "ekbe_rows": ov["rows"], "unused": ov["unused"], "selected": selected,
            # chosen: a selection was saved, even an empty one (the user unticked all).
            "chosen": inv.parking_gr_refs is not None,
            "suggested": (suggested := await suggest_grs(db, inv, po, ov["open"])),
            "why_not": None if suggested else await why_not_suggested(db, inv, po, ov["open"]),
            # Quantity the invoice bills per PO item (its lines paired to the PO).
            "billed": {str(k): v for k, v in (await billed_by_po_item(db, inv, po)).items()},
            # The attached GRN summary: how many SRNs it lists, and what SAP disagrees with.
            "srn_count": len(receipts), "srn_problems": check_receipts(receipts, ov["open"], ov["closed"])}


async def _open_grs_several_pos(db: AsyncSession, inv: Invoice, po, selected: list[str]) -> dict:
    """The Goods Receipts card of an invoice with several POs: the open GRs of every
    PO, what the ticked ones put on each PO, and each invoice line's POs."""
    from app.services import multi_po
    pos_all = await multi_po.invoice_pos(db, inv)
    try:
        ov = await multi_po.open_grs_of(pos_all)
    except Exception as exc:
        logger.exception("Open-GR read failed for POs %s", [p.po_number for p in pos_all])
        reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
        raise HTTPException(status_code=502, detail=f"Could not read goods receipts from SAP — {reason}")
    receipts = json.loads(inv.srn_list) if inv.srn_list else []
    for g in ov["open"]:
        g["listed"] = bool(listed_numbers(receipts, g))
    groups, _ = await multi_po.line_groups(db, inv, pos_all, multi_po.saved_selection(inv))
    numbers = {p.id: p.po_number for p in pos_all}
    suggested = await multi_po.suggest(db, inv, pos_all, ov["open"])
    return {
        "po_number": po.po_number, "po_numbers": [p.po_number for p in pos_all],
        "grs": ov["open"], "closed": ov["closed"], "ekbe_rows": ov["rows"], "unused": ov["unused"],
        "selected": selected, "chosen": inv.parking_gr_refs is not None, "suggested": suggested,
        "why_not": None if suggested else (
            "no single combination of the open receipts of these POs adds up to each invoice line; tick them by hand."),
        "billed": {},
        # Before parking: what the ticked GRs put on each PO, and where each line can go.
        "allocation": multi_po.allocation(groups, ov["open"], selected),
        "lines": [{"label": g.label(), "quantity": round(g.quantity, 3), "amount": round(g.amount, 2),
                   "on": sorted(f"{numbers[p]} item {i}" for p, i in g.cands)} for g in groups],
        "srn_count": len(receipts), "srn_problems": check_receipts(receipts, ov["open"], ov["closed"]),
    }


def _wht_estimate(r: dict, net: float, sales_tax: float) -> float | None:
    """Display estimate of one vendor WHT type (SAP calculates the real amount)."""
    portion = r["portion"] if r["portion"] is not None else 100.0
    amount = {"net": net, "sales_tax": sales_tax, "gross": net + sales_tax}.get(r["base_kind"])
    if r["rate"] is None or amount is None:
        return None
    return round(amount * portion / 100.0 * r["rate"] / 100.0, 2)


async def _entry_preview(db, invoice, po, sap_po, vendor_number, diff_inv, company_code, currency, posting_date,
                         items, tax_by_code, tax_amount, gross, calc_tax) -> dict:
    """The accounting entry VIM is about to send (point 4 of the client's email)."""
    from app.services import entry_preview
    note = None
    try:
        assignments = await asyncio.to_thread(entry_preview.account_assignments, [
            ((li.get("po_number") or po.po_number), int(li.get("po_item") or 0)) for li in items])
    except Exception as exc:
        assignments = {}
        note = "The PO's account assignment (EKKN) could not be read: " + " ".join(f"{type(exc).__name__}: {exc}".split())[:200]
        logger.warning("EKKN not read for invoice %s preview: %s", invoice.id, exc)
    if not note and not assignments:
        note = "Stock items have no cost center in SAP: the invoice clears the GR/IR account of their goods receipt."
    gl = None
    try:
        from app.services import gl_accounts
        gl = await asyncio.to_thread(
            gl_accounts.read, vendor_number=vendor_number, company_code=company_code,
            items=[((li.get("po_number") or po.po_number), int(li.get("po_item") or 0), bool(li.get("cond_type")))
                   for li in items],
            tax_codes=[*(k for k, v in tax_by_code.items() if v), *([li.get("tax_code") for li in items] if calc_tax else [])])
    except Exception as exc:
        gl = {"problems": ["The GL accounts could not be read from SAP."]}
        logger.warning("GL accounts not read for invoice %s preview: %s", invoice.id, exc)
    wht, wht_note = [], None
    try:
        w = await get_invoice_wht(invoice.id, db)
        if w.get("vendor_wht") and w.get("override") is None:
            wht_note = "Not chosen yet. Choose it in the Withholding Tax card."
        elif w.get("vendor_wht") and not w["override"]:
            wht_note = "None applies to this invoice (chosen in the Withholding Tax card)."
        picked = {(x["wht_type"], x.get("wht_code") or x["wht_type"]) for x in (w.get("override") or [])}
        wht = [{"wht_type": x["wht_type"], "wht_code": x.get("wht_code"), "name": x.get("name"), "rate": x.get("rate"),
                # On the net and tax of this entry, not the ones printed on the invoice.
                "estimate": _wht_estimate(x, round(gross - tax_amount, 2), tax_amount)}
               for x in w.get("vendor_wht", []) if (x["wht_type"], x.get("wht_code") or x["wht_type"]) in picked]
    except Exception as exc:  # the WHT card shows the reason
        wht_note = "The vendor's withholding tax could not be read from SAP."
        logger.warning("WHT not read for invoice %s preview: %s", invoice.id, exc)
    name = (sap_po.get("vendor_name") or po.vendor_name or "") if not diff_inv else (invoice.supplier_name or "")
    return {"ok": True, "sap_check_available": settings.SAP_SIMULATE_ENABLED, "preview": entry_preview.build(
        vendor_number=vendor_number, vendor_name=name, company_code=company_code, currency=currency,
        reference=invoice.invoice_number or "", document_date=invoice.invoice_date or "", posting_date=posting_date or "",
        items=items, default_po=po.po_number, tax_by_code=dict(tax_by_code), tax_amount=tax_amount, gross=gross,
        calc_tax=calc_tax, wht=wht, wht_note=wht_note, assignments=assignments, assignment_note=note, gl=gl)}


def _other_vendor(cost_vendor: str, vendor_number: str | None) -> bool:
    """A delivery cost SAP assigned to another (freight) vendor than the invoice's."""
    a, b = (cost_vendor or "").strip().lstrip("0"), (vendor_number or "").strip().lstrip("0")
    return bool(a and b and a != b)


def _foreign_freight(cost_vendor: str, po_vendor: str | None, party: str | None) -> bool:
    """May this party not bill this delivery cost? SAP defaults the freight vendor to
    the PO's vendor, so only a specific other freight vendor excludes a party."""
    return _other_vendor(cost_vendor, po_vendor) and _other_vendor(cost_vendor, party)


async def _invoice_party(inv: Invoice, company_code: str | None, po_vendor: str | None,
                         cost_vendors: list[str]) -> dict:
    from app.services.sap_po_service import freight_party
    return await asyncio.to_thread(freight_party, inv.supplier_ntn or "", inv.supplier_name or "",
                                   company_code or "", po_vendor or "", cost_vendors)


async def _attach_scan(db, inv, just_parked: bool = False) -> dict:
    """Put the invoice's scan on its SAP document and POs; the outcome is kept on the invoice.
    Right after a park VIM's POs are the document's. Later they can differ (re-matched since),
    so the POs are then read from SAP's document."""
    from app.services import sap_attach
    from app.services.invoice_pos import invoice_po_ids
    pos = (await db.execute(select(PurchaseOrder.id, PurchaseOrder.po_number)
                            .where(PurchaseOrder.id.in_(invoice_po_ids(inv) or [-1])))).all()
    numbers, unread = [p.po_number for p in pos], None
    if not just_parked:
        from app.services.sap_entry import document_pos
        try:
            numbers = await asyncio.to_thread(document_pos, inv.sap_document_number, inv.sap_fiscal_year or "")
            if not numbers:
                unread = "SAP shows no PO on this document, so the scan was not put on a PO."
        except Exception:
            logger.exception("POs of SAP document %s not read", inv.sap_document_number)
            numbers, unread = [], "Could not read this document's PO from SAP, so the scan was not put on a PO."
    state = await asyncio.to_thread(
        sap_attach.attach_invoice_scan, inv.stored_filepath or "", inv.original_filename or "",
        inv.invoice_number or str(inv.id), inv.sap_document_number, inv.sap_fiscal_year or "",
        numbers, sap_attach.load(inv))
    state["pos"] = None if unread else [n.strip().zfill(10) for n in numbers]
    if unread:
        state["problems"] = state["problems"] + [unread]
    inv.sap_scan = json.dumps(state)
    await db.commit()
    return state


@router.post("/invoices/{invoice_id}/attach-scan")
async def attach_invoice_scan_endpoint(invoice_id: int, db: AsyncSession = Depends(get_db),
                                       user: InternalUser = Depends(get_current_internal_user)):
    """Client 2026-11-27, point 5: attach the scan in SAP now (first time, or what failed after the park)."""
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if not inv.sap_document_number:
        raise HTTPException(status_code=409, detail="The invoice is not in SAP yet.")
    if not settings.SAP_ENABLED or not settings.SAP_ATTACH_SCAN:
        raise HTTPException(status_code=409, detail="Attaching the scan to SAP is switched off (SAP_ATTACH_SCAN).")
    _ensure_dll()
    state = await _attach_scan(db, inv)
    return {"links": state["links"], "problems": state["problems"], "at": state["at"]}


@router.get("/invoices/{invoice_id}/sap-duplicates")
async def get_invoice_sap_duplicates(invoice_id: int, db: AsyncSession = Depends(get_db),
                                     user: InternalUser = Depends(get_current_internal_user)):
    """Client 2026-11-27, point 2: SAP's own documents (parked or posted) this invoice would duplicate."""
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    from app.services.sap_duplicates import check_invoice
    return await check_invoice(db, inv)


@router.get("/invoices/{invoice_id}/sales-tax-check")
async def get_invoice_sales_tax_check(invoice_id: int, db: AsyncSession = Depends(get_db),
                                      user: InternalUser = Depends(get_current_internal_user)):
    """Client 2027-01-01: whether the supplier is active for Sales Tax (else the invoice can't be parked), and
    whether a goods invoice carries 18%."""
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    from app.services.sales_tax_check import check
    return await check(db, inv, want_kind=True)


async def _invoice_vendor(db: AsyncSession, inv: Invoice) -> dict:
    """{number, found_as, company, po_number, message}: the SAP vendor of an invoice. The
    matched PO's vendor; without a PO (or for a freight invoice) the one found by the
    invoice's NTN, else by its name. No number = `message` says why. Raises on SAP errors."""
    from app.services.sap_po_service import lookup_vendor
    po = (await db.execute(select(PurchaseOrder).where(PurchaseOrder.id == inv.matched_po_id))).scalar_one_or_none() \
        if inv.matched_po_id else None
    out = {"number": None, "found_as": None, "message": None, "po_number": "",
           "company": (po.company_code if po else None) or inv.sap_company_code or ""}
    if po and inv.sap_layout == "delivery":
        try:
            party = await _invoice_party(inv, out["company"], po.sap_vendor_number, [])
        except ValueError as exc:
            return {**out, "message": str(exc)}
        return {**out, "number": party["vendor_number"], "found_as": "the freight invoice's NTN"}
    if po and po.sap_vendor_number:
        return {**out, "number": po.sap_vendor_number, "found_as": "vendor on the matched PO", "po_number": po.po_number}
    hit = await asyncio.to_thread(lookup_vendor, inv.supplier_ntn or "", inv.supplier_name or "")
    if not hit.get("registered"):
        return {**out, "message": "No vendor in SAP has this invoice's NTN / CNIC or name."}
    return {**out, "number": hit["vendor_number"],
            "found_as": "same NTN / CNIC" if hit["matched_by"] == "ntn" else "similar name, please check"}


@router.get("/invoices/{invoice_id}/vendor-info")
async def get_invoice_vendor_info(invoice_id: int, db: AsyncSession = Depends(get_db),
                                  user: InternalUser = Depends(get_current_internal_user)):
    """Vendor Information card: who the invoice's vendor is in SAP (contact, tax numbers,
    bank, payment terms)."""
    from app.services import vendor_info
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    out = {"vendor": None, "found_as": None, "due": None, "message": None}
    if not settings.SAP_ENABLED:
        return {**out, "message": "SAP is not enabled."}
    _ensure_dll()
    try:
        who = await _invoice_vendor(db, inv)
        if not who["number"]:
            return {**out, "message": who["message"]}
        vendor = await asyncio.to_thread(vendor_info.read, who["number"], who["company"], who["po_number"])
    except Exception as exc:
        logger.exception("Vendor of invoice %s not read from SAP", invoice_id)
        raise HTTPException(status_code=502, detail="Could not read the vendor from SAP: "
                            + " ".join(f"{type(exc).__name__}: {exc}".split())[:200])
    if not vendor:
        return {**out, "message": f"SAP has no vendor {who['number'].lstrip('0')}."}
    return {**out, "vendor": vendor, "found_as": who["found_as"], "due": vendor_info.due_date(
        (vendor["terms"] or {}).get("net_days"), inv.sap_baseline_date, inv.invoice_date)}


@router.get("/invoices/{invoice_id}/vendor-open-items")
async def get_invoice_vendor_open_items(invoice_id: int, db: AsyncSession = Depends(get_db),
                                        user: InternalUser = Depends(get_current_internal_user)):
    """The vendor's posted, unpaid items in the invoice's company code (MIR4's OI button)."""
    from app.services import vendor_open_items
    from app.services.sap_entry import read_problem
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if not settings.SAP_ENABLED:
        raise HTTPException(status_code=409, detail="SAP is not enabled.")
    _ensure_dll()
    try:
        who = await _invoice_vendor(db, inv)
    except Exception as exc:
        logger.exception("Vendor of invoice %s not found in SAP", invoice_id)
        raise HTTPException(status_code=502, detail=read_problem("The vendor", "LFA1", exc))
    if not who["number"] or not who["company"]:
        raise HTTPException(status_code=409, detail=who["message"] or "Match a PO first: it gives the company code.")
    try:
        found = await asyncio.to_thread(vendor_open_items.read, who["number"], who["company"])
    except Exception as exc:
        logger.exception("Open items of vendor %s not read", who["number"])
        raise HTTPException(status_code=502, detail=read_problem("The open items", "BSIK", exc))
    return {"vendor_number": who["number"].lstrip("0"), "company_code": who["company"], **found}


@router.get("/invoices/{invoice_id}/sap-entry")
async def get_invoice_sap_entry(invoice_id: int, db: AsyncSession = Depends(get_db),
                                user: InternalUser = Depends(get_current_internal_user)):
    """Client 2026-11-27, point 6: what SAP recorded for the parked or posted invoice."""
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if not inv.sap_document_number:
        raise HTTPException(status_code=409, detail="The invoice is not in SAP yet.")
    if not settings.SAP_ENABLED:
        raise HTTPException(status_code=409, detail="SAP is not enabled on this instance.")
    _ensure_dll()
    from app.services.sap_entry import read_entry
    try:
        return await asyncio.to_thread(read_entry, inv.sap_document_number, inv.sap_fiscal_year or "",
                                       inv.sap_company_code or "")
    except Exception as exc:
        logger.exception("SAP entry of invoice %s not read", inv.id)
        raise HTTPException(status_code=502, detail="Could not connect to SAP — "
                            + " ".join(f"{type(exc).__name__}: {exc}".split())[:300])


@router.get("/invoices/{invoice_id}/delivery-costs")
async def get_invoice_delivery_costs(invoice_id: int, db: AsyncSession = Depends(get_db)):
    """The matched PO's open planned delivery costs (freight conditions, EKBZ) with
    the amount this invoice would park: the ticked GRs' share, or all that is open
    when none is ticked. `chosen` is what the user ticked (sap_delivery)."""
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    chosen = json.loads(inv.sap_delivery) if inv.sap_delivery else []
    if not inv.matched_po_id:
        return {"costs": [], "chosen": chosen, "message": "Match a PO first."}
    from app.services.invoice_pos import extra_po_ids as _extra_po_ids
    if _extra_po_ids(inv):
        return {"costs": [], "chosen": chosen, "message": (
            "This invoice has several POs, so it parks goods only. Freight is parked on an invoice with one PO.")}
    po = (await db.execute(select(PurchaseOrder).options(selectinload(PurchaseOrder.line_items))
                           .where(PurchaseOrder.id == inv.matched_po_id))).scalar_one_or_none()
    if not po or not settings.SAP_ENABLED:
        return {"costs": [], "chosen": chosen, "message": "SAP is not enabled." if po else "PO not found."}
    _ensure_dll()
    from app.services.sap_po_service import delivery_for_grs, fetch_delivery_costs, fetch_gr_overview
    try:
        overview = await asyncio.to_thread(fetch_gr_overview, po.po_number)
        costs = await asyncio.to_thread(fetch_delivery_costs, po.po_number, overview)
    except Exception as exc:
        logger.exception("Delivery cost read failed for PO %s", po.po_number)
        reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
        raise HTTPException(status_code=502, detail=f"Could not read planned delivery costs from SAP — {reason}")
    # Freight on its own invoice (layout "delivery") has its own GR choice; with
    # goods on the same invoice it follows the ticked goods receipts.
    alone = inv.sap_layout == "delivery"
    gr_keys = json.loads(inv.parking_gr_refs) if inv.parking_gr_refs and not alone else []
    own = {(x["po_item"], x["cond_type"]): x.get("gr_keys") for x in chosen}
    taken = await freight_on_other_invoices(db, inv)
    grs = {g["gr_key"]: g for g in overview["open"] + overview["closed"]}
    receipts = json.loads(inv.srn_list) if inv.srn_list else []
    siblings = await sibling_choices(db, inv) if alone else []
    lines = {li.item_number: li for li in po.line_items}
    po_vendor = po.sap_vendor_number
    vendor, party, party_problem = po_vendor, None, None
    if alone and costs:
        try:
            found = await _invoice_party(inv, po.company_code, po_vendor, [c["vendor"] for c in costs])
            vendor = found["vendor_number"]
            party = {**found, "different": _other_vendor(vendor, po_vendor)}
        except ValueError as exc:
            party_problem = str(exc)
        except Exception as exc:
            logger.exception("Vendor of freight invoice %s not read", inv.id)
            party_problem = ("Could not read the vendor from SAP — "
                             + " ".join(f"{type(exc).__name__}: {exc}".split())[:200])
    for c in costs:
        c["description"] = lines[c["po_item"]].description if c["po_item"] in lines else ""
        c["unit"] = (lines[c["po_item"]].unit if c["po_item"] in lines else "") or ""
        c["other_vendor"] = _foreign_freight(c["vendor"], po_vendor, vendor)
        c["grs"] = [] if abs(c["unassigned"]) > 0.01 else sorted(
            ({"gr_key": k, "srn": grs[k]["srn"], "posting_date": grs[k]["posting_date"], **v,
              "listed": bool(listed_numbers(receipts, grs[k])),
              "taken_by": taken.get((c["po_item"], c["cond_type"], k))}
             for k, v in c["by_gr"].items() if k in grs and v["amount"] > 0),
            key=lambda g: (g["posting_date"], g["srn"], g["gr_key"]))
        c["suggested"], c["suggested_from"] = suggest_freight(
            inv, [{**g, "gr": grs[g["gr_key"]]} for g in c["grs"]], siblings) if alone else ([], None)
        try:
            mine = (own.get((c["po_item"], c["cond_type"])) if alone else None) or gr_keys
            c["park_amount"], c["park_quantity"] = delivery_for_grs(c, mine)
            c["problem"] = None
        except ValueError as exc:
            c["park_amount"], c["park_quantity"], c["problem"] = None, None, str(exc)
    return {"costs": costs, "chosen": chosen, "grs_ticked": len(gr_keys), "message": None,
            "party": party, "party_problem": party_problem}


async def _invoice_supply_kind(db, inv) -> str | None:
    """"goods" / "service" from the PO items the invoice bills; None = both, or not readable."""
    if inv.sap_layout == "delivery":
        return "service"                      # freight
    from app.services.gr_suggest import billed_by_po_item
    from app.services.invoice_pos import invoice_po_ids
    from app.services.multi_po import load_pos
    from app.services.wht_suggest import read_item_kinds
    full = (await db.execute(select(Invoice).options(selectinload(Invoice.line_items))
                             .where(Invoice.id == inv.id))).scalar_one()
    kinds: set[str] = set()
    try:
        for p in await load_pos(db, invoice_po_ids(inv)):
            by_item = await asyncio.to_thread(read_item_kinds, p.po_number)
            billed = await billed_by_po_item(db, full, p)
            kinds |= {k for item, k in by_item.items() if not billed or item in billed}
    except Exception:
        logger.warning("Goods / service not read for invoice %s", inv.id, exc_info=True)
        return None
    return kinds.pop() if len(kinds) == 1 else None


@router.get("/invoices/{invoice_id}/wht")
async def get_invoice_wht(invoice_id: int, db: AsyncSession = Depends(get_db), suggest: bool = False,
                          it_status: str | None = None, st_status: str | None = None,
                          category: str | None = None):
    """Observation G: the vendor's withholding tax from its BP (LFBW, live from
    SAP) for the invoice's matched PO vendor and company code, the invoice's
    own override (sap_wht) and an estimate of each WHT amount on the net or the
    sales tax (SAP calculates the real amount when parking). Only types the
    vendor is subject to; the others are listed in not_subject.

    suggest=true also says which of them fit this invoice (services/wht_suggest.py);
    it_status / st_status are the vendor's ATL statuses and category its FBR taxpayer category, which the page
    already has."""
    from app.services.lucky_wht_codes import wht_base_kind, wht_code_info
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    override = json.loads(inv.sap_wht) if inv.sap_wht else None
    base = float(inv.subtotal_amount or 0) or max(float(inv.total_amount or 0) - float(inv.tax_amount or 0), 0.0)
    sales_tax = float(inv.tax_amount or inv.gst_amount or 0)
    if inv.sap_calc_tax and inv.sap_layout != "delivery":
        # "Calculate Tax": SAP works the tax out from the tax code, so WHT on the
        # sales tax is a share of that, not of the tax printed on the invoice.
        from app.services.sap_po_service import tax_rate_for_code
        rate = await asyncio.to_thread(tax_rate_for_code, inv.sap_company_code or "", inv.sap_tax_code or "")
        if rate is not None:
            sales_tax = round(base * rate / 100.0, 2)
    resp = {"vendor_number": None, "company_code": None, "vendor_wht": [], "override": override,
            "not_subject": [], "base": round(base, 2), "sales_tax": round(sales_tax, 2),
            "gross": round(base + sales_tax, 2), "message": None}
    po = None
    if inv.matched_po_id:
        po = (await db.execute(select(PurchaseOrder).where(PurchaseOrder.id == inv.matched_po_id))).scalar_one_or_none()
    vendor = (po.sap_vendor_number if po else None) or inv.sap_vendor_number
    company = (po.company_code if po else None) or inv.sap_company_code
    resp["vendor_number"], resp["company_code"] = vendor, company
    if not vendor or not company:
        resp["message"] = "Match a PO (vendor and company code) to read the vendor's withholding tax."
        return resp
    if not settings.SAP_ENABLED:
        resp["message"] = "SAP is not enabled."
        return resp
    _ensure_dll()
    if inv.sap_layout == "delivery":      # a freight invoice is parked for its own vendor
        try:
            vendor = (await _invoice_party(inv, company, vendor, []))["vendor_number"]
        except ValueError as exc:
            resp["message"] = str(exc)
            return resp
        except Exception as exc:
            logger.exception("Vendor of freight invoice %s not read", inv.id)
            raise HTTPException(status_code=502, detail="Could not read the vendor from SAP — "
                                + " ".join(f"{type(exc).__name__}: {exc}".split())[:300])
        resp["vendor_number"] = vendor
    from app.services.sap_po_service import fetch_vendor_wht
    try:
        rows = await asyncio.to_thread(fetch_vendor_wht, vendor, company)
    except Exception as exc:
        logger.exception("Vendor WHT read failed for %s/%s", vendor, company)
        reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
        raise HTTPException(status_code=502, detail=f"Could not read the vendor's withholding tax from SAP — {reason}")
    for r in rows:
        r["base_kind"] = wht_base_kind(r["name"])
        r["estimate"] = _wht_estimate(r, base, sales_tax)
    if override:
        bp = {r["wht_type"]: r for r in rows if r["subject"]}
        for o in override:
            r = bp.get(o["wht_type"])
            info = r or wht_code_info(o["wht_type"], o["wht_code"])
            o["name"], o["rate"] = info["name"], info["rate"]
            o["estimate"] = r["estimate"] if r else None
            o["base_kind"] = r["base_kind"] if r else None
            o["in_bp"] = r is not None
    # Only the types the vendor is subject to (LFBW-WT_SUBJCT = X).
    resp["vendor_wht"] = [r for r in rows if r["subject"]]
    resp["not_subject"] = [{"wht_type": r["wht_type"], "name": r["name"]} for r in rows if not r["subject"]]
    if suggest and resp["vendor_wht"]:
        from app.services import wht_suggest
        kind = await _invoice_supply_kind(db, inv)
        party = wht_suggest.vendor_party(category, inv.supplier_ntn)
        fits = wht_suggest.suggest(resp["vendor_wht"], kind, it_status, st_status, party)
        resp["missing_code"] = wht_suggest.missing_code(resp["vendor_wht"], fits, kind, it_status, party)
        for r in resp["vendor_wht"]:
            r.update(fits[r["wht_type"]])
        resp["supply_kind"], resp["filer"], resp["party"] = kind, wht_suggest.filer_status(it_status), party
    return resp


@router.post("/pos/{po_number}/grn/sync")
async def sync_sap_grn(po_number: str, db: AsyncSession = Depends(get_db)):
    """Fetch a PO's GRNs from SAP and persist them locally for 3-way matching.

    Ensures the PO exists locally (pulling it from SAP if needed), then creates a
    GoodsReceivedNote (+ line items) per SAP material document, mapping each PO
    item number to the local PO line item. GRNs already present (by grn_number)
    are skipped.
    """
    _ensure_dll()
    from app.services.sap_po_service import fetch_po_detail, sync_po_to_db, fetch_grn_for_po
    from app.models.purchase_order import GoodsReceivedNote, GRNLineItem

    ponum = po_number.strip()

    # 1. Ensure the local PO exists (with its line items) ───────────────
    res = await db.execute(
        select(PurchaseOrder)
        .options(selectinload(PurchaseOrder.line_items))
        .where(PurchaseOrder.po_number == ponum)
    )
    po = res.scalar_one_or_none()

    if po:
        item_map = {li.item_number: li.id for li in po.line_items}
    else:
        try:
            sap_po = fetch_po_detail(ponum)
        except Exception as exc:
            logger.exception("SAP PO fetch failed for %s", ponum)
            raise HTTPException(status_code=502, detail=f"Failed to fetch PO from SAP: {_sap_error_detail(exc)}")
        if not sap_po:
            raise HTTPException(status_code=404, detail=f"PO {ponum} not found in SAP.")
        po_data = sync_po_to_db(sap_po, None)
        po = PurchaseOrder(
            po_number=po_data["po_number"], vendor_name=po_data["vendor_name"],
            sap_vendor_number=(sap_po.get("vendor_number") or "").strip() or None,
            company_code=po_data["company_code"],
            vendor_ntn=po_data["vendor_ntn"], vendor_tax_numbers=po_data["vendor_tax_numbers"], po_date=po_data["po_date"],
            po_type=po_data["po_type"], total_amount=po_data["total_amount"],
            currency=po_data["currency"], status=po_data["status"],
            notes=po_data["notes"], source_type="sap",
        )
        db.add(po)
        await db.flush()
        new_lines = []
        for li_data in po_data["line_items"]:
            pli = POLineItem(
                po_id=po.id, item_number=li_data["item_number"],
                description=li_data["description"], quantity=li_data["quantity"],
                unit=li_data["unit"], price_unit=li_data["price_unit"], unit_price=li_data["unit_price"], amount=li_data["amount"],
            )
            db.add(pli)
            new_lines.append(pli)
        await db.flush()
        item_map = {pli.item_number: pli.id for pli in new_lines}

    # 2. Fetch GRNs from SAP ─────────────────────────────────────────────
    try:
        grns = fetch_grn_for_po(ponum)
    except Exception:
        logger.exception("SAP GRN fetch failed for %s", ponum)
        raise HTTPException(status_code=502, detail="Failed to fetch GRNs from SAP — see server logs.")

    created, skipped = 0, 0
    created_numbers = []
    for g in grns:
        grn_no = g["grn_number"]
        existing = await db.execute(
            select(GoodsReceivedNote).where(GoodsReceivedNote.grn_number == grn_no)
        )
        if existing.scalar_one_or_none():
            skipped += 1
            continue
        grn = GoodsReceivedNote(
            grn_number=grn_no,
            grn_date=g.get("grn_date"),
            po_id=po.id,
            plant_location=g.get("plant"),
            notes=f"Imported from SAP (material doc {grn_no}/{g.get('grn_year')})",
        )
        db.add(grn)
        await db.flush()
        line_count = 0
        for li in g["line_items"]:
            pli_id = item_map.get(li["po_item"])
            if not pli_id or (li.get("received_quantity") or 0) == 0:
                continue
            db.add(GRNLineItem(
                grn_id=grn.id,
                po_line_item_id=pli_id,
                received_quantity=li["received_quantity"],
                inspection_status="accepted",
            ))
            line_count += 1
        if line_count == 0:
            await db.delete(grn)  # no mappable lines — drop the empty GRN
        else:
            created += 1
            created_numbers.append(grn_no)

    await db.commit()
    return {
        "po_number": ponum,
        "po_id": po.id,
        "grns_created": created,
        "grns_skipped": skipped,
        "created_grn_numbers": created_numbers,
        "total_in_sap": len(grns),
    }


# ══════════════════════════════════════════════════════════════════════════════
#  Tax codes
# ══════════════════════════════════════════════════════════════════════════════


async def _sync_tax_codes(db: AsyncSession, company_code: str) -> dict:
    """Pull tax codes from SAP and replace the locally cached rows for the company."""
    from app.services.sap_po_service import fetch_tax_codes
    from app.models.sap_tax_code import SapTaxCode

    data = fetch_tax_codes(company_code)  # live RFC read from SAP
    await db.execute(delete(SapTaxCode).where(SapTaxCode.company_code == company_code))
    for c in data["tax_codes"]:
        db.add(SapTaxCode(
            company_code=company_code,
            country=data.get("country"),
            procedure=data.get("procedure"),
            code=c["code"],
            description=c["description"],
            tax_type=c["tax_type"],
            rate=c["rate"],
        ))
    await db.commit()
    return data


def _tax_codes_response(company_code, rows):
    return {
        "company_code": company_code,
        "procedure": rows[0].procedure if rows else None,
        "country": rows[0].country if rows else None,
        "source": "db",
        "tax_codes": [
            {"code": r.code, "description": r.description, "tax_type": r.tax_type, "rate": r.rate}
            for r in rows
        ],
    }


@router.get("/tax-codes")
async def get_sap_tax_codes(company_code: str = "1100", db: AsyncSession = Depends(get_db)):
    """Tax codes for the Park-to-SAP dropdown and the AI tax-code suggestion.

    Served from Lucky Cement's official list (services/lucky_tax_codes.py, from
    "Tax Codes Details.xlsx", 2026-11-23) for every company code. It replaced
    the local sap_tax_codes cache, which on the LAN box still held the fake-SAP
    fixture texts ("I1 — Sales Tax 18%"; in Lucky's SAP I1 is Zero Rated 0%),
    so 18% invoices were parked with I1 and refused by SAP with FF 724.
    """
    from app.services.lucky_tax_codes import tax_codes
    return {
        "company_code": company_code,
        "procedure": "TAXPK",
        "country": "PK",
        "source": "lucky_master",
        "tax_codes": tax_codes(),
    }


@router.post("/tax-codes/sync")
async def sync_sap_tax_codes(company_code: str = "1100", db: AsyncSession = Depends(get_db)):
    """Refresh the cached tax codes from SAP (admin/maintenance action)."""
    _ensure_dll()
    try:
        data = await _sync_tax_codes(db, company_code)
    except Exception:
        logger.exception("Tax-code sync failed")
        raise HTTPException(status_code=500, detail="Tax-code sync failed — see server logs.")
    return {"company_code": company_code, "procedure": data.get("procedure"), "synced": len(data["tax_codes"])}


# ── SAP currencies (TCURT) — cached locally for the Park currency dropdown ──

async def _sync_currencies(db: AsyncSession) -> list[dict]:
    """Pull currencies from SAP (TCURT) and replace the locally cached rows."""
    from app.services.sap_po_service import fetch_currencies
    from app.models.sap_currency import SapCurrency

    data = fetch_currencies()  # live RFC read from SAP
    await db.execute(delete(SapCurrency))
    for c in data:
        db.add(SapCurrency(code=c["code"], name=c.get("name")))
    await db.commit()
    return data


@router.get("/vendor-lookup")
async def sap_vendor_lookup(ntn: str = "", name: str = ""):
    """Is this supplier registered as a vendor in SAP (LFA1)? Matches by tax
    number (NTN/STRN/CNIC) or name. Drives the invoice's 'ERP Registration' badge."""
    if not (ntn or name).strip():
        raise HTTPException(status_code=400, detail="Provide ntn or name to look up.")
    # No-SAP instance: no vendor master to check — report 'unknown' so the ERP
    # Registration badge renders instead of erroring.
    if not settings.SAP_ENABLED:
        return {"found": False, "sap_disabled": True, "vendor_number": None,
                "vendor_name": None, "message": "SAP not configured for this instance."}
    _ensure_dll()
    try:
        from app.services.sap_po_service import lookup_vendor
        return lookup_vendor(ntn=ntn, name=name)
    except Exception:
        logger.exception("SAP vendor lookup failed (ntn=%s name=%s)", ntn, name)
        raise HTTPException(status_code=502, detail="SAP vendor lookup failed — see server logs.")


@router.get("/currencies")
async def get_sap_currencies(db: AsyncSession = Depends(get_db)):
    """Currency list for the Park-to-SAP dropdown — served from the local
    `sap_currencies` cache. On first use (empty cache) it lazily syncs from SAP."""
    from app.models.sap_currency import SapCurrency

    async def _load():
        res = await db.execute(select(SapCurrency).order_by(SapCurrency.code))
        return res.scalars().all()

    rows = await _load()
    if not rows:
        # No-SAP instance: serve a static currency set for the dropdown.
        if not settings.SAP_ENABLED:
            return {
                "source": "static",
                "currencies": [
                    {"code": "PKR", "name": "Pakistani Rupee"},
                    {"code": "USD", "name": "US Dollar"},
                    {"code": "EUR", "name": "Euro"},
                    {"code": "GBP", "name": "Pound Sterling"},
                ],
            }
        _ensure_dll()
        try:
            await _sync_currencies(db)
            rows = await _load()
        except Exception:
            logger.exception("Currency lazy sync failed")
            return {"currencies": [], "source": "empty"}
    return {
        "source": "db",
        "currencies": [{"code": r.code, "name": r.name} for r in rows],
    }


@router.post("/currencies/sync")
async def sync_sap_currencies(db: AsyncSession = Depends(get_db)):
    """Refresh the cached currencies from SAP (admin/maintenance action)."""
    _ensure_dll()
    try:
        data = await _sync_currencies(db)
    except Exception:
        logger.exception("Currency sync failed")
        raise HTTPException(status_code=500, detail="Currency sync failed — see server logs.")
    return {"synced": len(data)}


# ══════════════════════════════════════════════════════════════════════════════
#  Invoice Posting to SAP
# ══════════════════════════════════════════════════════════════════════════════


class SAPPostRequest(BaseModel):
    """Optional overrides when sending an invoice to SAP."""
    mode: str = "park"                     # "park" (MIR7, held — default) | "post" (MIRO, final)
    #                                        | "validate" (dry run) | "change" (resubmit a REJECTED parked doc)
    company_code: Optional[str] = None     # defaults to PO's company code from SAP
    posting_date: Optional[str] = None     # defaults to today
    tax_code: str = "I0"                   # SAP tax code (I0 = Exempt from Input Sales Tax; valid in TAXPK)
    header_text: Optional[str] = None
    exchange_rate: Optional[float] = None  # direct exchange rate (e.g. 0.72 for CAD→USD)
    layout: str = "goods"                  # SAP MIR7 item layout: "goods" | "delivery" | "both"
    line_item_ids: Optional[list[int]] = None  # if set, only these invoice lines are parked


async def _simulated_sap_result(db: AsyncSession, invoice: Invoice, req: SAPPostRequest) -> dict:
    """No-SAP instances (settings.SAP_ENABLED is False): assume the SAP process.

    - validate  → report success (nothing to check; parking is assumed to pass)
    - park/post → stamp a SIMULATED document number and advance the invoice,
                  mirroring the real path's DB updates so the rest of the app
                  (status stepper, badges) behaves identically.
    """
    if req.mode == "validate":
        return {
            "ok": True,
            "simulated": True,
            "message": "SAP is not configured for this instance — parking validation assumed to pass.",
            "sap_return": [],
        }

    doc_status = "posted" if req.mode == "post" else "parked"
    now = datetime.now(timezone.utc)
    sim_doc = f"90{invoice.id:08d}"[:10]           # 10-digit placeholder doc no.
    fiscal_year = (invoice.sap_posting_date or "")[:4] or str(now.year)

    invoice.sap_document_number = sim_doc
    invoice.sap_fiscal_year = fiscal_year
    invoice.sap_company_code = req.company_code or invoice.sap_company_code or "1000"
    invoice.sap_posted_at = now
    invoice.sap_doc_status = doc_status
    invoice.sap_tax_code = invoice.sap_tax_code or req.tax_code
    invoice.sap_layout = invoice.sap_layout or req.layout
    invoice.sap_posting_date = invoice.sap_posting_date or req.posting_date
    invoice.sap_baseline_date = invoice.sap_baseline_date or invoice.sap_posting_date
    invoice.status = doc_status
    await db.commit()

    logger.info("Invoice %s %s (SIMULATED — SAP disabled): doc=%s/%s",
                invoice.id, doc_status, sim_doc, fiscal_year)
    return {
        "success": True,
        "simulated": True,
        "invoice_id": invoice.id,
        "mode": req.mode,
        "sap_doc_status": doc_status,
        "sap_document_number": sim_doc,
        "sap_fiscal_year": fiscal_year,
        "company_code": invoice.sap_company_code,
        "message": f"Simulated SAP {doc_status} (no SAP configured for this instance).",
    }


@router.post("/invoices/{invoice_id}/post")
async def post_invoice_to_sap_endpoint(
    invoice_id: int,
    req: SAPPostRequest = SAPPostRequest(),
    db: AsyncSession = Depends(get_db),
    user: InternalUser = Depends(get_current_internal_user),
):
    """
    Send a matched invoice to SAP — PARK it (BAPI_INCOMINGINVOICE_PARK, the
    default) so a SAP user posts it later, or POST it outright
    (BAPI_INCOMINGINVOICE_CREATE1) when mode="post". mode="validate" is a
    non-persisting dry run used at submit-for-approval time.

    Only purchasers (ap_operator) and admins may park/post to SAP — enforced here so it
    cannot be bypassed by calling the API directly (the UI also hides the button
    for other roles).

    Prerequisites:
      - Invoice must be in 'validated' or 'approved' status
      - Invoice must have a matched PO (matched_po_id set)
      - The PO must exist in SAP (fetched live to get vendor_number + company_code)
    """
    if user.role not in SAP_PARK_ROLES:
        labels = await role_labels(db)
        allowed = ", ".join(labels.get(r) or humanize_role(r) for r in SAP_PARK_ROLES)
        raise HTTPException(
            status_code=403,
            detail=f"Only these roles can park invoices to SAP: {allowed}.",
        )

    # RFC (PO fetch + park/post) always runs as the technical user TMC_VIM
    # (settings.SAP_USER/SAP_PASSWD) — it holds the RFC authorizations. A user's
    # own SAP employee ID + password (internal_users.sap_username/_enc) is NOT
    # used for the RFC logon; it is reserved for initiating the SAP workflow on
    # the employee's behalf (see below). Logging RFC in as the employee breaks
    # park when that account lacks RFC rights (RFC_LOGON_FAILURE).

    # ── Load invoice with line items ────────────────────────────
    result = await db.execute(
        select(Invoice)
        .options(selectinload(Invoice.line_items))
        .where(Invoice.id == invoice_id)
    )
    invoice = result.scalar_one_or_none()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    # FV60 (invoice without a PO) is recorded only for now: this route parks
    # PO-based invoices (MIR7, BAPI_INCOMINGINVOICE_PARK) and must not send it.
    if (invoice.sap_transaction or "MIR7").upper() == "FV60":
        raise HTTPException(
            status_code=422,
            detail="This invoice is marked FV60 (invoice without a PO). Parking FV60 "
                   "invoices to SAP is not available yet; only MIR7 (PO-based) invoices are parked.",
        )

    # "preview" (client 2026-11-27, point 4): every check of a park, then the entry
    # VIM would send, without calling SAP's invoice BAPIs.
    # "simulate": SAP's own posting checks (CREATE1 + rollback), see SAP_SIMULATE_ENABLED.
    if req.mode not in ("park", "post", "validate", "change", "preview", "simulate"):
        raise HTTPException(status_code=400, detail=f"Unknown mode '{req.mode}'.")

    if req.mode == "change":
        # Resubmit: update the SAME parked document after SAP's workflow
        # rejected it; ZMIR7_PARK then restarts the workflow (REJ -> BLK).
        if not (invoice.status == "parked" and invoice.sap_document_number
                and invoice.sap_doc_status != "posted"):
            raise HTTPException(status_code=409, detail="Only an invoice parked in SAP can be resubmitted.")
        if (invoice.sap_wf_status or "").upper() != "REJ":
            raise HTTPException(status_code=409,
                                detail="Only an invoice REJECTED in the SAP workflow can be changed and resubmitted.")
        if not settings.SAP_ENABLED:
            raise HTTPException(status_code=409, detail="SAP is not enabled on this instance.")
    # Check status — must be validated or approved
    elif invoice.status not in ("validated", "approved"):
        raise HTTPException(
            status_code=400,
            detail={
                "draft": "Press Validate first. After that you can simulate and park the invoice.",
                "pending_processing": "Press Validate first. After that you can simulate and park the invoice.",
                "pending_approval": "The invoice is waiting for approval. It can go to SAP once it is approved.",
                "rejected": "The invoice was rejected. Correct it and press Validate first.",
                "exception": "The invoice needs attention. Correct what the warnings say and press Validate first.",
            }.get(invoice.status, f"An invoice with status '{invoice.status}' cannot be sent to SAP."),
        )

    # Check already sent (parked or posted)
    if invoice.sap_document_number and req.mode != "change":
        raise HTTPException(
            status_code=409,
            detail=f"Invoice already sent to SAP as document {invoice.sap_document_number}/{invoice.sap_fiscal_year} ({invoice.sap_doc_status or 'posted'})",
        )

    # A duplicate never reaches SAP — in any mode, so the submit-time dry run
    # (mode="validate") surfaces it before the approval chain starts.
    duplicates = await find_key_duplicates(db, invoice)
    if duplicates:
        raise HTTPException(status_code=409, detail=duplicate_block_message(duplicates))

    # Client (2026-11-27): an invoice whose vendor NTN does not match the SAP
    # vendor's is never parked, in any mode, and goes to the Exception queue with
    # the reason. Only a real mismatch blocks: no tax number on either side does not.
    from app.services.ntn_check import ntn_block_message, vendor_ntn_check
    ntn = await vendor_ntn_check(db, invoice)
    if ntn and ntn["status"] == "mismatch":
        msg = ntn_block_message(ntn)
        if invoice.status in ("validated", "approved") and req.mode != "preview":   # a preview changes nothing
            invoice.status = "exception"
            try:
                warns = json.loads(invoice.warnings) if invoice.warnings else []
            except (TypeError, ValueError):
                warns = []
            if msg not in warns:
                warns.append(msg)
            invoice.warnings = json.dumps(warns)
            await db.commit()
        raise HTTPException(status_code=422, detail=msg)

    # Client (2027-01-01): a supplier not active for Sales Tax is not parked, in any mode.
    from app.services.sales_tax_check import check as sales_tax_check
    st = await sales_tax_check(db, invoice)
    if st["blocked"]:
        raise HTTPException(status_code=422, detail=st["message"])

    # ── No-SAP instance (e.g. Martin Dow demo): assume the SAP process ──
    # Skip PO-in-SAP lookup and the live BAPI call entirely.
    if not settings.SAP_ENABLED:
        return await _simulated_sap_result(db, invoice, req)

    _ensure_dll()

    # ── Effective SAP parking values ──────────────────────────────
    # These are completed during review and saved on the invoice (locked at
    # approval). The persisted values win; the request is only a fallback.
    eff_layout = invoice.sap_layout or req.layout or "goods"
    eff_tax_code = invoice.sap_tax_code or req.tax_code or "I0"
    eff_posting_date = invoice.sap_posting_date or req.posting_date
    eff_baseline_date = invoice.sap_baseline_date or eff_posting_date  # BLINE_DATE
    eff_header_text = invoice.sap_header_text or req.header_text
    eff_item_text = invoice.sap_item_text  # Details-tab text → ITEM_TEXT (SGTXT)
    eff_currency = invoice.sap_currency or invoice.currency or "PKR"   # document currency
    eff_exchange_rate = invoice.exchange_rate or req.exchange_rate
    # SAP rejects an exchange rate on a local-currency document — only send it
    # when the chosen document currency differs from the company's base currency.
    if eff_currency == (invoice.base_currency or "PKR"):
        eff_exchange_rate = None

    # Item layout (mirrors SAP MIR7's item-selection dropdown):
    #   goods    → goods/service items only
    #   delivery → planned delivery costs only (freight conditions, e.g. ZFRT)
    #   both     → goods items + planned delivery costs
    if eff_layout not in ("goods", "delivery", "both"):
        raise HTTPException(status_code=400, detail=f"Invalid layout '{eff_layout}'. Use goods | delivery | both.")

    # Must have a matched PO
    if not invoice.matched_po_id:
        raise HTTPException(
            status_code=400,
            detail="Invoice has no matched Purchase Order. Run PO matching first.",
        )

    # ── Load local PO ──────────────────────────────────────────
    po_result = await db.execute(
        select(PurchaseOrder)
        .options(selectinload(PurchaseOrder.line_items))
        .where(PurchaseOrder.id == invoice.matched_po_id)
    )
    po = po_result.scalar_one_or_none()
    if not po:
        raise HTTPException(status_code=404, detail="Matched Purchase Order not found in local DB")

    # ── Fetch PO from SAP to get vendor_number + company_code ──
    try:
        from app.services.sap_po_service import fetch_po_detail
        sap_po = fetch_po_detail(po.po_number)
    except Exception as exc:
        logger.exception("Failed to fetch PO %s from SAP", po.po_number)
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch PO {po.po_number} from SAP: {_sap_error_detail(exc)}",
        )

    if not sap_po:
        raise HTTPException(
            status_code=404,
            detail=f"PO {po.po_number} not found in SAP. Cannot post invoice.",
        )

    vendor_number = sap_po.get("vendor_number", "")
    company_code = req.company_code or sap_po.get("company_code", "")

    if not vendor_number:
        raise HTTPException(
            status_code=400,
            detail="Could not determine vendor number from SAP PO.",
        )
    if not company_code:
        raise HTTPException(
            status_code=400,
            detail="Company code not found. Provide it in the request or ensure PO has one in SAP.",
        )

    # ── Several POs on one invoice (client 2026-11-27, point 7): goods only ──
    # The goods receipts ticked across the POs decide which PO gets how much of
    # each invoice line; one ITEMDATA row per GR, each with its own PO_NUMBER.
    from app.services.invoice_pos import extra_po_ids as _extra_po_ids
    multi_po_ids = _extra_po_ids(invoice)
    if multi_po_ids:
        from app.services import multi_po
        from app.services.sap_po_service import fetch_po_detail as _fetch_po_detail
        if eff_layout != "goods":
            raise HTTPException(status_code=422, detail=(
                "An invoice with several POs parks goods only. Set Items to Park to Goods/service items; "
                "freight is parked on an invoice with one PO."))
        pos_all = await multi_po.load_pos(db, [po.id, *multi_po_ids])
        sap_pos = {po.id: sap_po}
        for p in pos_all[1:]:
            try:
                detail = await asyncio.to_thread(_fetch_po_detail, p.po_number)
            except Exception as exc:
                logger.exception("Failed to fetch PO %s from SAP", p.po_number)
                raise HTTPException(status_code=502,
                                    detail=f"Failed to fetch PO {p.po_number} from SAP: {_sap_error_detail(exc)}")
            if not detail:
                raise HTTPException(status_code=404, detail=f"PO {p.po_number} not found in SAP. Cannot post invoice.")
            sap_pos[p.id] = detail
        problem = multi_po.same_party_problem(pos_all, sap_pos)
        if problem:
            raise HTTPException(status_code=422, detail=problem)
        selected_ids = None
        if req.line_item_ids is not None:
            selected_ids = set(req.line_item_ids)
        elif invoice.parking_line_item_ids:
            selected_ids = multi_po.saved_selection(invoice)
        try:
            goods_items, gr_selection, gr_auto = await multi_po.build_goods_items(
                db, invoice, pos_all, sap_pos, selected_ids, eff_tax_code)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except Exception:
            logger.exception("Goods receipts of POs %s not read", [p.po_number for p in pos_all])
            raise HTTPException(status_code=502, detail="Could not read goods receipts from SAP.")
        po_item_units = {}
    else:
        # ── Build line items for BAPI — one row per PO item ─────────
        # SAP rejects ITEMDATA that references the same PO item twice ("Document
        # contains same order item more than once"). So: map each invoice line to a
        # PO item using the saved match pairing (or the PO's only item), aggregate
        # amounts/quantities per PO item, and REFUSE any selected line that has no PO
        # counterpart (e.g. an extra delivery-charge line not present on the PO): the
        # park payload has no row type for it, and guessing a PO item would park the
        # wrong amount.
        from app.models.purchase_order import POMatchResult

        po_lines = sorted(sap_po.get("line_items", []), key=lambda x: x.get("item_number", 0))
        po_item_units = {pl.get("item_number"): (pl.get("unit") or "ST") for pl in po_lines}

        # invoice_line_item_id -> PO item number, from the most recent match result
        inv_to_po_item: dict[int, int] = {}
        mr_res = await db.execute(
            select(POMatchResult)
            .options(selectinload(POMatchResult.line_matches))
            .where(
                POMatchResult.invoice_id == invoice_id,
                POMatchResult.po_id == invoice.matched_po_id,
            )
            .order_by(POMatchResult.created_at.desc())
        )
        match_result = mr_res.scalars().first()
        if match_result:
            po_li_item_no = {li.id: li.item_number for li in po.line_items}
            for lm in match_result.line_matches:
                if lm.invoice_line_item_id and lm.po_line_item_id:
                    item_no = po_li_item_no.get(lm.po_line_item_id)
                    if item_no is not None:
                        inv_to_po_item[lm.invoice_line_item_id] = item_no

        # When the PO has a single line item — common for service POs, where several
        # invoice detail lines (e.g. inspection + mobilization) roll up into one
        # service line — every invoice line aggregates into that one PO item. Without
        # this, the positional fallback below only maps the first N invoice lines
        # (N = PO line count) and silently drops the rest, under-parking the invoice.
        single_po_item = po_lines[0].get("item_number") if len(po_lines) == 1 else None

        # Which invoice lines to park: the request's explicit selection wins;
        # otherwise fall back to the selection persisted on the invoice at
        # submit-for-approval (parking_line_item_ids). None = all lines.
        selected_ids = None
        if req.line_item_ids is not None:
            selected_ids = set(req.line_item_ids)
        elif invoice.parking_line_item_ids:
            try:
                import json as _json
                selected_ids = set(_json.loads(invoice.parking_line_item_ids)) or None
            except Exception:
                selected_ids = None

        routed, unrouted = route_invoice_lines(
            invoice.line_items, selected_ids, inv_to_po_item, single_po_item
        )
        if unrouted and eff_layout in ("goods", "both"):
            # Not on this PO: refuse by name instead of guessing an item or dropping
            # the line (the SAP document would silently total less than the invoice).
            matching_missing = (
                single_po_item is None
                and (match_result is None or not match_result.line_matches)
            )
            raise HTTPException(
                status_code=422,
                detail=unrouted_lines_message(unrouted, po.po_number, matching_missing),
            )

        agg: dict[int, dict] = {}
        # Which invoice lines fed each PO item — so a rule violation can name the
        # line the user has to fix, not just the PO item it aggregated into.
        line_ids_by_po_item: dict[int, list] = {}
        for inv_line in invoice.line_items:
            item_no = routed.get(inv_line.id)
            if item_no is None:
                continue  # not selected (unrouted lines were refused above)
            row = agg.setdefault(item_no, {"amount": 0.0, "quantity": 0.0, "po_unit": po_item_units.get(item_no, "ST")})
            row["amount"] += float(inv_line.amount or 0)
            row["quantity"] += float(inv_line.quantity or 0)
            line_ids_by_po_item.setdefault(item_no, []).append(inv_line.id)

        goods_items = [
            {
                "po_item": item_no,
                "amount": v["amount"],
                "quantity": v["quantity"],
                "po_unit": v["po_unit"],
                "tax_code": eff_tax_code,
            }
            for item_no, v in sorted(agg.items())
        ]

        # Items under GR-based invoice verification must reference the receipt doc,
        # else SAP rejects: service items (PSTYP=9, confirmed via a Service Entry
        # Sheet) need SHEET_NO/SHEET_ITEM (or SE 509); goods items with WEBRE='X'
        # need REF_DOC/REF_DOC_YEAR/REF_DOC_IT (or "Fill in mandatory field
        # REF_DOC…"). Both references come from the same EKBE (GR) history.
        service_po_items = {pl.get("item_number") for pl in po_lines if pl.get("is_service")}
        grbased_po_items = {pl.get("item_number") for pl in po_lines if pl.get("gr_based_iv")}

        # A goods line with an amount but no quantity would reach the BAPI as
        # QUANTITY=0 — a document billing a real amount for zero units — because the
        # value is defaulted to 0 both here (`or 0`, above) and in
        # sap_invoice_post.py. Refuse it instead. Service items are exempt: they are
        # value-based and SAP rejects QUANTITY on them. Checked here rather than in
        # the aggregation loop because `service_po_items` is only known now.
        zero_qty = find_zero_quantity_goods(agg, service_po_items, line_ids_by_po_item)
        if zero_qty:
            raise HTTPException(status_code=422, detail=zero_quantity_message(zero_qty))

        needs_ref = service_po_items | grbased_po_items
        if needs_ref and any(gi["po_item"] in needs_ref for gi in goods_items):
            from app.services.sap_po_service import fetch_service_grn_refs
            try:
                gr_refs = fetch_service_grn_refs(po.po_number)
            except Exception:
                logger.exception("Failed to read GR/entry-sheet refs for PO %s", po.po_number)
                raise HTTPException(status_code=502, detail="Could not read goods-receipt data from SAP.")
            for gi in goods_items:
                item_no = gi["po_item"]
                is_service = item_no in service_po_items
                is_grbased = item_no in grbased_po_items
                if not (is_service or is_grbased):
                    continue
                ref = gr_refs.get(item_no)
                has_service_ref = ref and ref.get("sheet_no")
                has_goods_ref = ref and ref.get("ref_doc")
                if is_service and not has_service_ref:
                    raise HTTPException(status_code=422, detail=(
                        f"PO {po.po_number} item {item_no} is a service line with no accepted "
                        "Service Entry Sheet in SAP. Enter and accept the service (ML81N) first."))
                if is_grbased and not is_service and not has_goods_ref:
                    raise HTTPException(status_code=422, detail=(
                        f"PO {po.po_number} item {item_no} needs a goods receipt before invoicing "
                        "(GR-based invoice verification). Post the goods receipt (MIGO) first."))
                if is_service:
                    gi["sheet_no"] = ref["sheet_no"]
                    gi["sheet_item"] = ref["sheet_item"]
                else:
                    gi["ref_doc"] = ref["ref_doc"]
                    gi["ref_doc_year"] = ref["ref_doc_year"]
                    gi["ref_doc_item"] = ref["ref_doc_item"]

        # ── Lucky Cement (observation F): park against the GRs the user ticked ──
        # One ITEMDATA row per selected GR (its open quantity, REF_DOC = that GR),
        # replacing the default "latest GR" reference for those PO items. Items
        # with no ticked GR keep the default. Service items are not affected.
        gr_selection = json.loads(invoice.parking_gr_refs) if invoice.parking_gr_refs else []
        gr_auto = False
        open_grs: dict[str, dict] = {}
        if eff_layout in ("goods", "both") and (
                gr_selection or any(gi["po_item"] in grbased_po_items - service_po_items for gi in goods_items)):
            from app.services.sap_po_service import fetch_open_grs
            try:
                open_grs = {g["gr_key"]: g for g in await asyncio.to_thread(fetch_open_grs, po.po_number)}
            except Exception:
                logger.exception("Open-GR read failed for PO %s", po.po_number)
                raise HTTPException(status_code=502, detail="Could not read goods receipts from SAP.")
            if invoice.parking_gr_refs is None:
                # Nobody chose (the card was never opened): what it would have ticked.
                gr_selection = await choose_grs(
                    db, invoice,
                    {gi["po_item"]: gi["quantity"] for gi in goods_items
                     if gi["po_item"] in grbased_po_items - service_po_items},
                    list(open_grs.values()))
                gr_auto = bool(gr_selection)
            # A GR-based item with no ticked GR goes on its latest GR as ONE row. That
            # only holds while the bill fits that GR: 424.94 MT once went on a 74.16 MT
            # receipt (invoice 58, PO 1010027885, 2026-11-24).
            ticked_items = {open_grs[k]["po_item"] for k in gr_selection if k in open_grs}
            for gi in goods_items:
                if gi["po_item"] not in grbased_po_items - service_po_items or gi["po_item"] in ticked_items:
                    continue
                latest = open_grs.get(f"{gi['ref_doc_year']}/{str(gi['ref_doc']).zfill(10)}/{str(gi['ref_doc_item']).zfill(4)}")
                open_qty = latest["open_qty"] if latest else 0.0
                if round(float(gi["quantity"]) - open_qty, 3) > 0.001:
                    raise HTTPException(status_code=422, detail=(
                        f"PO item {gi['po_item']}: the invoice bills {gi['quantity']:g}, but the latest goods receipt "
                        f"({gi['ref_doc']}) has only {open_qty:g} open. Tick the goods receipts this invoice covers in "
                        "the Goods Receipts card."))
        if gr_selection and eff_layout in ("goods", "both"):
            from app.services.sap_po_service import split_by_grs
            gone = [k for k in gr_selection if k not in open_grs]
            if gone:
                raise HTTPException(status_code=422, detail=(
                    "These selected goods receipts are no longer open in SAP (already invoiced or "
                    f"reversed): {', '.join(k.split('/')[1] + '/' + k.split('/')[2] for k in gone)}. "
                    "Refresh the Goods Receipts list and select again."))
            by_item: dict[int, list] = {}
            for k in gr_selection:
                g = open_grs[k]
                by_item.setdefault(g["po_item"], []).append(g)
            stray = sorted(set(by_item) - {gi["po_item"] for gi in goods_items})
            if stray:
                raise HTTPException(status_code=422, detail=(
                    f"Goods receipts are selected for PO item(s) {', '.join(map(str, stray))}, "
                    "but no invoice line is parked on them. Untick them or select those lines."))
            split_items = []
            try:
                for gi in goods_items:
                    grs_for = by_item.get(gi["po_item"])
                    if grs_for and gi["po_item"] not in service_po_items:
                        split_items.extend(split_by_grs(gi, sorted(grs_for, key=lambda g: (g["posting_date"], g["gr_key"]))))
                    else:
                        split_items.append(gi)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            goods_items = split_items

    # Planned delivery costs (freight conditions, e.g. FRC1) read live from SAP
    # (EKBZ): only those ticked on the invoice (sap_delivery), each with its own
    # tax code, for the ticked GRs (or everything still open when none is ticked).
    delivery_items = []
    po_vendor_number, diff_inv = vendor_number, ""
    if eff_layout in ("delivery", "both"):
        from app.services.sap_po_service import delivery_for_grs, fetch_delivery_costs, fetch_gr_overview
        chosen_dc = json.loads(invoice.sap_delivery) if invoice.sap_delivery else []
        freight_taken = await freight_on_other_invoices(db, invoice)
        if not chosen_dc:
            raise HTTPException(status_code=422, detail=(
                "Choose the planned delivery costs to park in the Planned Delivery Costs card, "
                "or set Items to Park to Goods/service items."))
        try:
            overview = await asyncio.to_thread(fetch_gr_overview, po.po_number)
            dcs = {(c["po_item"], c["cond_type"]): c
                   for c in await asyncio.to_thread(fetch_delivery_costs, po.po_number, overview)}
        except Exception:
            logger.exception("Failed to read delivery costs for PO %s", po.po_number)
            raise HTTPException(status_code=502, detail="Could not read planned delivery costs from SAP.")
        if eff_layout == "delivery":      # a freight invoice is parked for its own vendor
            picked = [dcs[k]["vendor"] for c in chosen_dc if (k := (c["po_item"], c["cond_type"])) in dcs]
            try:
                vendor_number = (await _invoice_party(invoice, company_code, po_vendor_number, picked))["vendor_number"]
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            except Exception:
                logger.exception("Vendor of freight invoice %s not read", invoice.id)
                raise HTTPException(status_code=502, detail="Could not read the freight invoice's vendor from SAP.")
            if _other_vendor(vendor_number, po_vendor_number):
                diff_inv = vendor_number
        for c in chosen_dc:
            cost = dcs.get((c["po_item"], c["cond_type"]))
            name = f"{c['cond_type']} (PO item {c['po_item']})"
            if cost is None:
                raise HTTPException(status_code=422, detail=(
                    f"Delivery cost {name} has nothing left to invoice in SAP: no goods receipt was posted "
                    "for it, or it is already invoiced."))
            if _foreign_freight(cost["vendor"], po_vendor_number, vendor_number):
                raise HTTPException(status_code=422, detail=(
                    f"Delivery cost {name} belongs to vendor {cost['vendor'].lstrip('0')}, but this invoice is "
                    f"parked for vendor {vendor_number.lstrip('0')}. Untick it."))
            share_of = gr_selection
            if eff_layout == "delivery":      # freight on its own invoice: its own GRs
                share_of = c.get("gr_keys") or []
                if c.get("gr_keys") == []:
                    raise HTTPException(status_code=422, detail=f"Tick the SRNs whose freight {name} this invoice bills.")
            for k in share_of:
                other = freight_taken.get((c["po_item"], c["cond_type"], k))
                if other:
                    raise HTTPException(status_code=422, detail=(
                        f"The freight {name} of goods receipt {k.split('/')[1]} is already on invoice "
                        f"{other['invoice_number']} (#{other['id']})."))
            try:
                amount, qty = delivery_for_grs(cost, share_of)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            if amount <= 0:
                raise HTTPException(status_code=422, detail=(
                    f"The ticked goods receipts carry no delivery cost {name}. Untick it, or tick its GRs."))
            delivery_items.append({
                "po_item": cost["po_item"],
                "amount": amount,
                "quantity": qty,
                "po_unit": po_item_units.get(cost["po_item"], "ST"),
                "tax_code": c["tax_code"],
                "cond_type": cost["cond_type"],   # marks this as a delivery cost
            })

    # ── Observation G: an invoice may only carry WHT types its vendor has in
    # its BP and is subject to (LFBW-WT_SUBJCT). Re-checked here because the BP
    # may have changed since the choice was saved.
    # SAP withholds nothing unless the codes are sent: its document from VIM
    # (5100000100/2027) had the BP's types with empty codes and zero amounts. So a
    # vendor with WHT types needs the user's choice ("none applies" is one).
    chosen_wht = json.loads(invoice.sap_wht) if invoice.sap_wht else None
    must_choose = (chosen_wht is None and settings.WHT_CHOICE_REQUIRED
                   and req.mode in ("validate", "park", "post", "change"))
    if chosen_wht or must_choose:
        from app.services.sap_po_service import fetch_vendor_wht
        try:
            bp_types = {w["wht_type"] for w in fetch_vendor_wht(vendor_number, company_code) if w["subject"]}
        except Exception:
            logger.exception("Vendor WHT read failed for %s/%s", vendor_number, company_code)
            raise HTTPException(status_code=502, detail="Could not read the vendor's withholding tax from SAP.")
        if must_choose and bp_types:
            raise HTTPException(status_code=422, detail=(
                "Choose the withholding tax first: open the Withholding Tax card, tick what applies to this "
                "invoice and press Save. SAP deducts only what is ticked."))
        foreign = sorted({w["wht_type"] for w in chosen_wht or []} - bp_types)
        if foreign:
            raise HTTPException(status_code=422, detail=(
                f"Withholding tax type(s) {', '.join(foreign)} are not maintained as subject in vendor {vendor_number}'s BP "
                f"for company code {company_code}. Choose from the vendor's own types in the Withholding Tax card."))

    if eff_layout == "goods":
        sap_line_items = goods_items
    elif eff_layout == "delivery":
        sap_line_items = delivery_items
    else:  # both
        sap_line_items = goods_items + delivery_items

    if not sap_line_items:
        if selected_ids is not None and not selected_ids:
            raise HTTPException(
                status_code=400,
                detail="No line items are selected for parking. Select at least one line.",
            )
        raise HTTPException(
            status_code=400,
            detail="No items to park for this layout. Run/adjust PO matching first.",
        )

    # Gross = sum of the items actually sent + tax. Goods are taxed with the invoice's
    # tax code, each delivery cost with its own.
    sent_net = round(sum(float(li["amount"]) for li in sap_line_items), 2)
    full_tax = float(invoice.tax_amount or invoice.gst_amount or 0)
    from app.services.sap_po_service import tax_rate_for_code
    code_rate = tax_rate_for_code(company_code, eff_tax_code)
    goods_net = round(sum(float(li["amount"]) for li in sap_line_items if not li.get("cond_type")), 2)
    tax_by_code: dict[str, float] = {}
    for li in delivery_items:
        rate = tax_rate_for_code(company_code, li["tax_code"]) or 0
        tax_by_code[li["tax_code"]] = tax_by_code.get(li["tax_code"], 0.0) + round(li["amount"] * rate / 100.0, 2)
    delivery_tax = round(sum(tax_by_code.values()), 2)
    # "Partial" = a proper subset of the invoice's lines (selected_ids is also
    # populated when the user keeps ALL lines — that's still a full park).
    all_line_ids = {li.id for li in invoice.line_items}
    partial_park = selected_ids is not None and bool(all_line_ids - selected_ids)
    if eff_layout == "delivery":
        tax_amount_used = 0
    elif partial_park:
        # Partial park: the header tax belongs to the FULL document and goes
        # stale when line quantities are edited, so prorating it can produce
        # impossible rates. Compute the selection's tax from the chosen SAP tax
        # code's rate — exactly what SAP itself would assess for these lines.
        if code_rate:
            tax_amount_used = round(goods_net * (code_rate / 100.0), 2)
        elif full_tax > 0:
            # No known rate for the code — fall back to prorating the header tax.
            full_net = round(sum(float(li.amount or 0) for li in invoice.line_items), 2) \
                or float(invoice.subtotal_amount or 0)
            tax_amount_used = round(full_tax * (goods_net / full_net), 2) if full_net else full_tax
        else:
            tax_amount_used = 0
    elif full_tax > 0:
        # Full park: the invoice carries its own tax — keep the document's value
        # (which includes the delivery costs' tax).
        tax_amount_used = round(max(full_tax - delivery_tax, 0), 2)
    else:
        # No tax on the invoice — derive it from the chosen SAP tax code's rate
        # (e.g. AY = 19.5%). Exempt/0% codes (I0) yield no tax.
        tax_amount_used = round(goods_net * (code_rate / 100.0), 2) if code_rate else 0

    tax_by_code[eff_tax_code] = round(tax_by_code.get(eff_tax_code, 0.0) + (tax_amount_used or 0), 2)
    tax_amount_used = round((tax_amount_used or 0) + delivery_tax, 2)
    # MIR7 "Calculate Tax" (client 2026-11-27): SAP works the tax out from each
    # item's tax code (CALC_TAX_IND = X, no TAXDATA). The gross is sent with the
    # same rates, so the document balances.
    calc_tax = bool(invoice.sap_calc_tax)
    if calc_tax:
        goods_tax = round(goods_net * (code_rate / 100.0), 2) if (code_rate and eff_layout != "delivery") else 0.0
        tax_amount_used = round(goods_tax + delivery_tax, 2)
    gross_amount = round(sent_net + tax_amount_used, 2)

    # Delivery costs come from the PO, not from the paper: never park more than
    # the vendor billed (a goods-only invoice with the PO's freight on top).
    # A freight-only invoice must come out at exactly what the vendor billed.
    billed_total = float(invoice.total_amount or 0)
    if (eff_layout == "delivery" and billed_total and eff_currency == (invoice.currency or "PKR")
            and abs(gross_amount - billed_total) > 1):
        raise HTTPException(status_code=422, detail=(
            f"The ticked freight with its tax comes to {gross_amount:,.2f}, but the vendor's invoice is "
            f"{billed_total:,.2f}. Check the ticked SRNs and the freight's tax code."))
    if delivery_items and billed_total and eff_currency == (invoice.currency or "PKR") and gross_amount > billed_total + 1:
        raise HTTPException(status_code=422, detail=(
            f"With the delivery costs SAP would get {gross_amount:,.2f}, but the vendor's invoice is "
            f"{billed_total:,.2f}. If the freight is not on this invoice, untick it or set Items to Park "
            "to Goods/service items."))

    # ── Duplicates with the goods receipts this park really uses (client 2026-11-27,
    # point 2): (b) same GR + same amount in VIM, and (a)+(b) in SAP itself, parked or
    # posted by any route. An unreadable SAP table does not stop the park; it is said.
    from app.services.duplicate_detection import find_gr_amount_duplicates
    gr_dups = await find_gr_amount_duplicates(db, invoice, gr_selection)
    if gr_dups:
        raise HTTPException(status_code=409, detail=duplicate_block_message(gr_dups))
    from app.services.sap_duplicates import find_in_sap, sap_block_message
    try:
        sap_dups = [] if not settings.SAP_DUPLICATE_CHECK else await asyncio.to_thread(
            find_in_sap, vendor_number, invoice.invoice_number or "", company_code, gr_selection, gross_amount,
            invoice.sap_document_number if req.mode == "change" else "")
    except Exception as exc:
        logger.warning("Duplicate check in SAP not possible for invoice %s: %s", invoice.id, exc)
        sap_dups = []
        from app.services.sap_entry import read_problem
        sap_messages.record(invoice, "duplicate", [{"TYPE": "W", "MESSAGE": read_problem(
            "The duplicate check in SAP (existing documents of this invoice)", "RBKP / RSEG", exc)}])
        await db.commit()
    if sap_dups:
        msg = sap_block_message(sap_dups)
        sap_messages.record(invoice, "duplicate", [{"TYPE": "E", "MESSAGE": msg}])
        await db.commit()
        raise HTTPException(status_code=409, detail=msg)

    if req.mode == "simulate" and not settings.SAP_SIMULATE_ENABLED:
        raise HTTPException(status_code=409, detail=(
            "Check in SAP is off: it posts with BKTXT = VALIDATE and rolls back, and SAP's workflow is not "
            "rolled back. It is switched on (SAP_SIMULATE_ENABLED) once Lucky's ABAP team has the VALIDATE "
            "check live for BAPI_INCOMINGINVOICE_CREATE1."))
    if req.mode == "preview":
        return await _entry_preview(db, invoice, po, sap_po, vendor_number, diff_inv, company_code, eff_currency,
                                    eff_posting_date, sap_line_items, tax_by_code, tax_amount_used, gross_amount,
                                    calc_tax)

    # ── Lucky Cement: approval hierarchy must exist (ZINI_VERIFY) ──
    # For the parking user's SAP employee ID and the gross amount actually sent.
    # Runs in validate mode too, so the submit dialog shows it before parking.
    if settings.SAP_HIERARCHY_CHECK_ENABLED and req.mode in ("park", "validate", "change"):
        hier = await _hierarchy_or_error(user, gross_amount, eff_currency)
        if not hier["ok"]:
            sap_messages.record(invoice, "hierarchy", None, summary=hier["message"], ok=False)
            await db.commit()
            if req.mode == "validate":
                return {"ok": False, "message": hier["message"], "sap_return": []}
            raise HTTPException(status_code=422, detail={"message": hier["message"], "sap_return": []})

    # ── No SAP dry run while SAP raises the workflow event itself ──
    # The dry run parks and rolls back, but the event ZMIR7_PARK raises during
    # the park outlived the rollback and started a workflow for a document
    # that was never kept (2026-11-20, invoice 46: submit's dry run + the real
    # park = two workflows). Until the ABAP side ties the event to the commit
    # (then set SAP_WF_DRY_RUN_SAFE=true), validate stops at VIM's own checks
    # above (duplicate, GR, line selection, hierarchy) and never calls SAP.
    if (req.mode == "validate" and settings.SAP_WORKFLOW_ENABLED
            and not settings.SAP_WF_RAISE_EVENT and not settings.SAP_WF_DRY_RUN_SAFE):
        logger.warning("[wf-diag] invoice %s: SAP dry run skipped (SAP raises the workflow "
                       "event during park; SAP_WF_DRY_RUN_SAFE=false)", invoice.id)
        return {
            "ok": True,
            "skipped_sap": True,
            "message": "VIM checks passed. SAP's own checks run when you park "
                       "(the SAP dry run is off: it would start an approval workflow).",
            "sap_return": [],
        }

    # ── Call SAP posting service ───────────────────────────────
    try:
        from app.services.sap_invoice_post import post_invoice_to_sap

        sap_result = post_invoice_to_sap(
            invoice_number=invoice.invoice_number or f"INV-{invoice.id}",
            invoice_date=invoice.invoice_date,
            posting_date=eff_posting_date,
            baseline_date=eff_baseline_date,
            vendor_number=vendor_number,
            company_code=company_code,
            currency=eff_currency,
            gross_amount=gross_amount,
            tax_amount=tax_amount_used,
            po_number=po.po_number,
            line_items=sap_line_items,
            tax_code=eff_tax_code,
            header_text=eff_header_text or f"einv-{invoice.invoice_number or invoice.id}",
            item_text=eff_item_text,
            exchange_rate=eff_exchange_rate,
            mode=req.mode,
            # Lucky Cement: parking also starts the SAP approval workflow, in
            # the same LUW (services/sap_workflow.py).
            workflow=settings.SAP_WORKFLOW_ENABLED,
            initiator_sap_user=(user.sap_username or ""),
            initiator_email=(user.email or ""),
            # The MIR7 workflow authenticates the initiator via USERI/PWDI, so it
            # needs this user's SAP password (decrypted from the stored token).
            initiator_sap_pwd=decrypt_sap_password(user.sap_password_enc),
            # Observation G: the WHT chosen on the invoice (SAP adds none itself).
            # Where the BP names no code, Lucky's only code of that type is the type.
            withtax_rows=(None if chosen_wht is None else
                          [{"WI_TAX_TYPE": w["wht_type"], "WI_TAX_CODE": w["wht_code"] or w["wht_type"]}
                           for w in chosen_wht]),
            tax_rows=sorted(tax_by_code.items()) if delivery_items else None,
            calc_tax=calc_tax,
            diff_inv=diff_inv,
            change_doc_number=(invoice.sap_document_number or "") if req.mode == "change" else "",
            change_fiscal_year=(invoice.sap_fiscal_year or "") if req.mode == "change" else "",
        )
    except Exception as exc:
        logger.exception("SAP posting call failed for invoice %s", invoice.id)
        from app.services.sap_auth_log import log_rfc_failure
        kind = log_rfc_failure(f"invoice {invoice.id} {req.mode}", exc, actor=f"{user.id}:{user.email}",
                               function={"post": "BAPI_INCOMINGINVOICE_CREATE1",
                                         "change": "BAPI_INCOMINGINVOICE_CHANGE"}.get(req.mode, "BAPI_INCOMINGINVOICE_PARK"),
                               po=po.po_number)
        # Show SAP's own error text in the reply (Network tab / toast), so a
        # failure can be read without shell access to the server log. RFC error
        # texts carry no credentials; PWDI is never echoed by SAP.
        reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:400]
        sap_messages.record(invoice, req.mode, None, summary=f"The call to SAP failed ({kind}): {reason}", ok=False)
        await db.commit()
        raise HTTPException(
            status_code=502,
            detail=f"SAP posting call failed ({kind}) — {reason}",
        )

    # ── VALIDATE / SIMULATE (dry runs): return the outcome; only SAP's messages are kept ──
    if req.mode in ("validate", "simulate") or not sap_result.get("success"):
        sap_messages.record(invoice, req.mode, sap_result.get("return_messages"),
                            summary=sap_result.get("message") or "", ok=bool(sap_result.get("success")))
        await db.commit()
    if req.mode in ("validate", "simulate"):
        return {
            "ok": sap_result.get("success", False),
            "message": sap_result.get("message"),
            "sap_return": sap_result.get("return_messages", []),
        }

    if not sap_result.get("success"):
        raise HTTPException(
            status_code=422,
            detail={
                "message": sap_result.get("message", "SAP posting failed"),
                "sap_return": sap_result.get("return_messages", []),
            },
        )

    # ── Update invoice in local DB ─────────────────────────────
    doc_status = "posted" if req.mode == "post" else "parked"   # park / change -> parked
    invoice.sap_document_number = sap_result["invoice_doc_number"]
    invoice.sap_fiscal_year = sap_result["fiscal_year"]
    invoice.sap_company_code = company_code
    if gr_auto:
        invoice.parking_gr_refs = json.dumps(gr_selection)   # what was really parked
    invoice.sap_vendor_number = vendor_number if diff_inv else (invoice.sap_vendor_number or vendor_number)
    po.company_code = po.company_code or company_code  # backfill POs synced before the column
    invoice.sap_posted_at = datetime.now(timezone.utc)
    invoice.sap_doc_status = doc_status
    invoice.sap_tax_code = eff_tax_code   # record the values actually used
    invoice.sap_layout = eff_layout
    invoice.sap_posting_date = eff_posting_date
    invoice.sap_baseline_date = eff_baseline_date
    invoice.sap_header_text = eff_header_text
    invoice.sap_item_text = eff_item_text
    invoice.sap_currency = eff_currency
    invoice.status = doc_status  # "parked" (held in SAP) or "posted"
    if sap_result.get("workflow_objkey"):
        invoice.sap_wf_objkey = sap_result["workflow_objkey"]
        invoice.sap_wf_event_id = sap_result.get("workflow_event_id") or None
        invoice.sap_wf_status = ""        # started; first read fills it in
        invoice.sap_wf_posted_doc = None
        invoice.sap_wf_message = None
        invoice.sap_wf_checked_at = None
    sap_messages.record(invoice, req.mode, sap_result.get("return_messages"), summary=sap_result.get("message") or "")

    await db.commit()

    logger.info(
        f"Invoice {invoice.id} {doc_status} to SAP: doc={sap_result['invoice_doc_number']}, "
        f"year={sap_result['fiscal_year']}, company={company_code}"
    )

    # Client point 5: the scan goes on the SAP document. The park is already committed,
    # so whatever happens here never fails it; the page shows it with a retry.
    if settings.SAP_ATTACH_SCAN:
        try:
            await _attach_scan(db, invoice, just_parked=True)
        except Exception:
            logger.exception("Scan of invoice %s not attached in SAP", invoice.id)
            await db.rollback()
            await db.refresh(invoice)

    return {
        "success": True,
        "invoice_id": invoice.id,
        "mode": req.mode,
        "sap_doc_status": doc_status,
        "sap_document_number": sap_result["invoice_doc_number"],
        "sap_fiscal_year": sap_result["fiscal_year"],
        "company_code": company_code,
        "sap_wf_objkey": invoice.sap_wf_objkey if sap_result.get("workflow_objkey") else None,
        "message": sap_result["message"],
    }


@router.post("/invoices/{invoice_id}/workflow/refresh")
async def refresh_invoice_workflow(
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    user: InternalUser = Depends(get_current_internal_user),
):
    """Read this invoice's SAP approval-workflow status (ZMIR7_WF_LOG /
    ZMIR7_ERROR_LOG) now, instead of waiting for the background poller."""
    result = await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))
    invoice = result.scalar_one_or_none()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if not invoice.sap_wf_objkey:
        raise HTTPException(status_code=409, detail="This invoice has no SAP approval workflow.")
    if not settings.SAP_ENABLED:
        raise HTTPException(status_code=409, detail="SAP is not enabled on this instance.")

    _ensure_dll()
    from app.services.sap_workflow import refresh_invoices, WF_LABELS
    try:
        await refresh_invoices(db, [invoice])
    except Exception as exc:
        logger.exception("SAP workflow status read failed for invoice %s", invoice.id)
        from app.services.sap_auth_log import log_rfc_failure
        kind = log_rfc_failure(f"invoice {invoice.id} workflow refresh", exc, actor=f"{user.id}:{user.email}",
                               function="RFC_READ_TABLE", objkey=invoice.sap_wf_objkey)
        # Show SAP's own text (e.g. FIELD_NOT_VALID for an unconfirmed
        # ZMIR7_WF_LOG column, NOT_AUTHORIZED for S_TABU_DIS), as the park does.
        reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:400]
        raise HTTPException(status_code=502,
                            detail=f"Could not read the SAP workflow status ({kind}) — {reason}")

    return {
        "invoice_id": invoice.id,
        "status": invoice.status,
        "sap_wf_objkey": invoice.sap_wf_objkey,
        "sap_wf_status": invoice.sap_wf_status,
        "sap_wf_label": WF_LABELS.get(invoice.sap_wf_status or "", "Waiting for SAP"),
        "sap_wf_posted_doc": invoice.sap_wf_posted_doc,
        "sap_wf_message": invoice.sap_wf_message,
        "sap_wf_checked_at": invoice.sap_wf_checked_at,
    }


@router.post("/invoices/{invoice_id}/unpark")
async def unpark_invoice_endpoint(
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Unpark (delete/reverse) an invoice's parked document in SAP, then
    soft-delete the invoice on our side.

    A parked invoice can't be deleted locally until it's removed from SAP — this
    is the supported path to do both in one action.
    """
    _ensure_dll()

    result = await db.execute(select(Invoice).where(Invoice.id == invoice_id, Invoice.is_deleted == 0))
    invoice = result.scalar_one_or_none()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    if not invoice.sap_document_number:
        raise HTTPException(status_code=409, detail="Invoice is not parked in SAP — nothing to unpark.")
    if invoice.sap_doc_status == "posted":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Invoice is POSTED in SAP as {invoice.sap_document_number}/{invoice.sap_fiscal_year}. "
                f"A posted document must be reversed in SAP (MR8M), not unparked."
            ),
        )
    if invoice.sap_wf_status in ("BLK", "APP"):
        # Deleting the document under a running workflow would leave approvers a
        # work item for an invoice that no longer exists.
        raise HTTPException(
            status_code=409,
            detail=("This invoice is in the SAP approval workflow"
                    + (" and has been approved" if invoice.sap_wf_status == "APP" else "")
                    + ". It can't be unparked from VIM — handle it in SAP."),
        )

    # ── Delete the parked document in SAP ──
    try:
        from app.services.sap_invoice_post import unpark_invoice_in_sap
        sap_result = unpark_invoice_in_sap(invoice.sap_document_number, invoice.sap_fiscal_year)
    except Exception as exc:
        logger.exception("SAP unpark call failed for invoice %s", invoice.id)
        reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:400]
        sap_messages.record(invoice, "unpark", None, summary=f"The call to SAP failed: {reason}", ok=False)
        await db.commit()
        raise HTTPException(status_code=502, detail=f"SAP unpark call failed — {reason}")

    sap_messages.record(invoice, "unpark", sap_result.get("return_messages"),
                        summary=sap_result.get("message") or "", ok=bool(sap_result.get("success")))
    if not sap_result.get("success"):
        await db.commit()
        raise HTTPException(
            status_code=422,
            detail={
                "message": sap_result.get("message", "SAP unpark failed"),
                "sap_return": sap_result.get("return_messages", []),
            },
        )

    # ── Reset on our side so the invoice can be parked again ──
    # Unparking deletes the SAP document; the invoice returns to "approved" with
    # its SAP fields cleared (rather than being soft-deleted) so a corrected
    # version can be re-parked.
    doc_ref = f"{invoice.sap_document_number}/{invoice.sap_fiscal_year}"
    invoice.sap_document_number = None
    invoice.sap_fiscal_year = None
    invoice.sap_doc_status = None
    invoice.sap_wf_objkey = None
    invoice.sap_wf_event_id = None
    invoice.sap_wf_status = None
    invoice.sap_wf_posted_doc = None
    invoice.sap_wf_message = None
    invoice.sap_wf_checked_at = None
    invoice.status = "approved"
    await db.commit()

    logger.info(f"Invoice {invoice.id} unparked from SAP ({doc_ref}) — reset to approved for re-parking")
    return {
        "success": True,
        "invoice_id": invoice.id,
        "sap_document": doc_ref,
        "already_gone": sap_result.get("already_gone", False),
        "message": sap_result.get("message", "Unparked from SAP — ready to park again."),
    }
