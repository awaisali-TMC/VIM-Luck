"""SRB (Sindh) status of an invoice's vendor: read on SRB's portal by a user, kept here.

  GET /api/srb/invoices/{id}   the vendor's saved status
  PUT /api/srb/invoices/{id}   save what SRB's portal shows
Display only: nothing is blocked by it.
"""
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.internal_user import InternalUser
from app.models.invoice import Invoice
from app.models.srb_status import SrbStatus
from app.security import get_current_internal_user, require_roles
from app.services.fbr_verification import normalize_identifier

router = APIRouter(prefix="/api/srb", tags=["srb"])

STALE_DAYS = 30     # active taxpayer lists change monthly


class SrbStatusIn(BaseModel):
    status: Literal["active", "inactive", "not_registered"]


async def _tax_id(db: AsyncSession, invoice_id: int) -> tuple[str, str]:
    invoice = (await db.execute(select(Invoice).where(
        Invoice.id == invoice_id, Invoice.is_deleted == 0))).scalar_one_or_none()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    number, kind = normalize_identifier(invoice.supplier_ntn or "")
    if not number.strip("0"):
        return "", kind
    return (number if kind == "CNIC" else number[:7]), kind


def _out(tax_id: str, kind: str, row: SrbStatus | None) -> dict:
    out = {"tax_id": tax_id, "id_type": kind, "status": None, "checked_by": None, "checked_at": None, "stale": False}
    if row:
        at = row.checked_at if row.checked_at.tzinfo else row.checked_at.replace(tzinfo=timezone.utc)
        out.update(status=row.status, checked_by=row.checked_by, checked_at=at.isoformat(),
                   stale=datetime.now(timezone.utc) - at > timedelta(days=STALE_DAYS))
    return out


@router.get("/invoices/{invoice_id}")
async def get_srb_status(invoice_id: int, db: AsyncSession = Depends(get_db),
                         _user: InternalUser = Depends(get_current_internal_user)):
    tax_id, kind = await _tax_id(db, invoice_id)
    return _out(tax_id, kind, await db.get(SrbStatus, tax_id) if tax_id else None)


@router.put("/invoices/{invoice_id}")
async def set_srb_status(invoice_id: int, data: SrbStatusIn, db: AsyncSession = Depends(get_db),
                         user: InternalUser = Depends(require_roles("admin", "ap_manager", "ap_operator", "tax_manager"))):
    tax_id, kind = await _tax_id(db, invoice_id)
    if not tax_id:
        raise HTTPException(status_code=422, detail="The invoice has no vendor NTN or CNIC.")
    row = await db.get(SrbStatus, tax_id)
    if not row:
        row = SrbStatus(tax_id=tax_id)
        db.add(row)
    row.status = data.status
    row.checked_by = user.display_name or user.email
    row.checked_at = datetime.now(timezone.utc)
    await db.commit()
    return _out(tax_id, kind, row)
