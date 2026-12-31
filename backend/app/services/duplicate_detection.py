"""
Duplicate invoice detection service.

The BLOCKING rule (Lucky Cement): an invoice is a duplicate of an EARLIER live
invoice with the same Reference (invoice number) from the same vendor (SAP vendor
number or NTN), whatever the PO (client, 2026-11-27); when neither invoice
identifies its vendor, the same Reference and PO. NTN, SAP vendor and company
code must agree wherever both carry them. See find_key_duplicates(). The same
number on DIFFERENT goods receipts is allowed with a warning (client, 2026-12-31);
while either side's goods receipts are not known it stays blocked. A duplicate cannot be
submitted for approval, moved forward by a status change, or sent to SAP.

Advisory warnings, shown on the invoice but never blocking:
  1. Same invoice number, any supplier
  2. Same supplier NTN + amount ± 1% + date ± 7 days
  3. Same amount ± 0.5% + same date, any supplier
"""

import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import select, and_, or_, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.invoice import Invoice
from app.models.purchase_order import PurchaseOrder

logger = logging.getLogger(__name__)

# Statuses that no longer count as a live copy. Deleted invoices are excluded
# separately (is_deleted).
_DEAD_STATUSES = ("exception",)

KEY_FIELD_LABELS = {
    "reference": "Reference",
    "po": "PO",
    "ntn": "NTN",
    "vendor": "Vendor",
    "company_code": "Company Code",
    "gr": "Goods receipt",
    "amount": "Amount",
}


# ── Key duplicate (blocking) ─────────────────────────────────────────────────

def _norm_ref(value: str | None) -> str:
    return (value or "").strip().lower()


def _norm_po(value: str | None) -> str:
    # SAP PO numbers are zero-padded to 10 digits; an extracted reference may not be.
    s = re.sub(r"\s", "", value or "").upper()
    return s.lstrip("0") or s


def _norm_ntn(value: str | None) -> str:
    # An NTN is 7 digits plus an optional check digit ("5433744-3"), and invoices
    # print it both ways, so compare the 7-digit base. Anything else (a 13-digit
    # CNIC) compares in full.
    digits = re.sub(r"\D", "", value or "")
    if 0 < len(digits) <= 8:
        return digits.zfill(7)[:7]
    return digits


def _norm_vendor(value: str | None) -> str:
    s = re.sub(r"\s", "", value or "")
    return s.lstrip("0") or s


def _norm_company(value: str | None) -> str:
    return (value or "").strip().upper()


def invoice_key(invoice: Invoice, po: PurchaseOrder | None) -> dict:
    """The duplicate key of an invoice. The PO, vendor and company code come from
    the matched PO, falling back to the PO reference printed on the invoice."""
    return {
        "reference": _norm_ref(invoice.invoice_number),
        "po": _norm_po(po.po_number if po else invoice.po_reference),
        "ntn": _norm_ntn(invoice.supplier_ntn),
        "vendor": _norm_vendor(invoice.sap_vendor_number or (po.sap_vendor_number if po else None)),
        "company_code": _norm_company(invoice.sap_company_code or (po.company_code if po else None)),
    }


def compare_keys(mine: dict, theirs: dict) -> list[str] | None:
    """Fields both keys matched on, or None when they are not the same invoice.

    Reference must be present and equal. Then either the vendor is the same (SAP
    vendor number or NTN, carried by both) — whatever the PO (client 2026-11-27:
    same vendor + same invoice number) — or, when the vendor is not known on both
    sides, the PO is the same. NTN, vendor and company code must be equal
    wherever both invoices carry them: a value missing on one side is skipped
    rather than letting a duplicate through.
    """
    if not mine["reference"] or mine["reference"] != theirs["reference"]:
        return None
    both = [f for f in ("ntn", "vendor", "company_code") if mine[f] and theirs[f]]
    if any(mine[f] != theirs[f] for f in both):
        return None
    same_vendor = any(f in both for f in ("vendor", "ntn"))
    same_po = bool(mine["po"]) and mine["po"] == theirs["po"]
    if not (same_vendor or same_po):
        return None
    return ["reference"] + (["po"] if same_po else []) + both


def gr_documents(keys) -> set[str]:
    """The goods receipt documents ("year/number") of GR keys "year/number/item"."""
    return {"/".join(k.split("/")[:2]) for k in (keys or []) if k}


async def _invoice_grs(invoice: Invoice) -> set[str]:
    """The goods receipts an invoice bills: the ticked ones, else those of its SAP
    document. Empty = not known."""
    import asyncio
    import json as _json
    from app.config import settings
    try:
        found = gr_documents(_json.loads(invoice.parking_gr_refs) if invoice.parking_gr_refs else [])
    except (TypeError, ValueError, AttributeError):
        found = set()
    if not found and invoice.sap_document_number and settings.SAP_ENABLED:
        from app.services.sap_entry import document_grs
        try:
            found = gr_documents(await asyncio.to_thread(
                document_grs, invoice.sap_document_number, invoice.sap_fiscal_year or ""))
        except Exception as exc:
            logger.warning("Goods receipts of SAP document %s not read: %s", invoice.sap_document_number, exc)
    return found


async def find_key_duplicates(db: AsyncSession, invoice: Invoice) -> list[dict]:
    """Earlier live invoices that block this one."""
    return (await find_key_matches(db, invoice))[0]


async def find_key_matches(db: AsyncSession, invoice: Invoice) -> tuple[list[dict], list[dict]]:
    """(blocking, warnings): earlier live invoices that share this invoice's duplicate
    key; a warning = the same number and vendor, but other goods receipts.

    Only EARLIER invoices count, so the first copy received stays the original and
    is never blocked by a later re-send; the re-send is the duplicate.
    """
    by_gr = await find_gr_amount_duplicates(db, invoice)
    ref = _norm_ref(invoice.invoice_number)
    if not ref or invoice.id is None:
        return by_gr, []

    candidates = (await db.execute(
        select(Invoice).where(
            func.lower(func.trim(Invoice.invoice_number)) == ref,
            Invoice.id < invoice.id,
            Invoice.is_deleted == 0,
            Invoice.status.notin_(_DEAD_STATUSES),
        ).order_by(Invoice.id)
    )).scalars().all()
    if not candidates:
        return by_gr, []

    po_ids = {i.matched_po_id for i in (invoice, *candidates) if i.matched_po_id}
    pos = {}
    if po_ids:
        pos = {p.id: p for p in (await db.execute(
            select(PurchaseOrder).where(PurchaseOrder.id.in_(po_ids))
        )).scalars().all()}

    mine = invoice_key(invoice, pos.get(invoice.matched_po_id))
    duplicates, warnings = [], []
    my_grs = await _invoice_grs(invoice)
    for other in candidates:
        po = pos.get(other.matched_po_id)
        matched = compare_keys(mine, invoice_key(other, po))
        if matched is None:
            continue
        d = _to_match_dict(other, "duplicate")
        d["po_number"] = po.po_number if po else other.po_reference
        d["matched_on"] = [KEY_FIELD_LABELS[f] for f in matched]
        their_grs = await _invoice_grs(other) if my_grs else set()
        if my_grs and their_grs and not my_grs & their_grs:
            d["match_type"] = "different_gr"
            d["their_grs"] = sorted(k.split("/")[1] for k in their_grs)
            warnings.append(d)
            continue
        d["gr_unknown"] = "this" if not my_grs else ("earlier" if not their_grs else None)
        duplicates.append(d)
    seen = {d["id"] for d in duplicates}
    duplicates += [d for d in by_gr if d["id"] not in seen]
    blocked = {d["id"] for d in duplicates}
    return duplicates, [d for d in warnings if d["id"] not in blocked]


async def find_gr_amount_duplicates(db: AsyncSession, invoice: Invoice, gr_keys: list[str] | None = None) -> list[dict]:
    """Client 2026-11-27, point 2(b): an EARLIER live invoice that bills one of the
    same goods receipts for the same amount (±1). The GRs are the ticked ones (or
    `gr_keys`, the ones a park is about to use). A freight-only invoice shares its
    goods invoice's GRs by nature, so it is never compared with a goods invoice."""
    import json as _json
    from app.config import settings
    if invoice.id is None or not settings.DUPLICATE_GR_AMOUNT_CHECK:
        return []
    try:
        mine = set(gr_keys if gr_keys is not None else (_json.loads(invoice.parking_gr_refs) if invoice.parking_gr_refs else []))
    except (TypeError, ValueError):
        mine = set()
    total = float(invoice.total_amount or 0)
    if not mine or not total:
        return []
    freight = invoice.sap_layout == "delivery"
    rows = (await db.execute(
        select(Invoice).where(
            Invoice.id < invoice.id, Invoice.is_deleted == 0, Invoice.status.notin_(_DEAD_STATUSES),
            Invoice.parking_gr_refs.is_not(None))
    )).scalars().all()
    out = []
    for other in rows:
        if (other.sap_layout == "delivery") != freight:
            continue
        try:
            theirs = set(_json.loads(other.parking_gr_refs))
        except (TypeError, ValueError):
            continue
        shared = sorted(mine & theirs)
        if shared and abs(float(other.total_amount or 0) - total) <= 1:
            d = _to_match_dict(other, "duplicate")
            d["po_number"] = other.po_reference
            d["matched_on"] = [KEY_FIELD_LABELS["gr"], KEY_FIELD_LABELS["amount"]]
            d["shared_grs"] = [k.split("/")[1] for k in shared]
            out.append(d)
    return out


def duplicate_block_message(duplicates: list[dict]) -> str:
    first = duplicates[0]
    more = f" (and {len(duplicates) - 1} more)" if len(duplicates) > 1 else ""
    if first.get("shared_grs"):
        return (
            f"Duplicate invoice: invoice #{first['id']} ('{first['invoice_number']}', {first['status']}) already "
            f"bills goods receipt {', '.join(first['shared_grs'])} for the same amount{more}. "
            "Delete this copy, untick those goods receipts, or mark the earlier invoice as exception, before continuing."
        )
    against = (f"against PO {first['po_number']}" if "PO" in first["matched_on"]
               else "from the same vendor")
    return (
        f"Duplicate invoice: reference '{first['invoice_number']}' {against} "
        f"already exists as invoice #{first['id']} "
        f"({first['status']}){more}. Matched on {', '.join(first['matched_on'])}. "
        "Delete this copy, or mark the earlier invoice as exception, before continuing."
        + (" If it bills other goods receipts than the earlier one, tick them in Goods Receipts and it can go on."
           if first.get("gr_unknown") == "this" else "")
    )


# ── Advisory warnings + the key check, for the invoice banner ────────────────

async def check_duplicates(
    db: AsyncSession,
    invoice_number: str | None = None,
    supplier_ntn: str | None = None,
    supplier_name: str | None = None,
    total_amount: float | None = None,
    invoice_date: str | None = None,
    exclude_id: int | None = None,
    invoice: Invoice | None = None,
) -> dict:
    """
    Check for potential duplicate invoices. Pass `invoice` (a saved invoice) to
    also run the blocking key check.

    Returns:
        {
            "has_duplicates": bool,
            "is_duplicate": bool,         # blocked: key match with an earlier invoice
            "duplicate_matches": [...],   # earlier invoices with the same key
            "different_gr_matches": [...],  # same number and vendor, other goods receipts: a warning
            "exact_matches": [...],       # same invoice number, any supplier
            "probable_matches": [...],    # same supplier + amount ± 1% + date ± 7 days
            "possible_matches": [...],    # same amount + date (any supplier)
        }
    """
    duplicates, different_gr = await find_key_matches(db, invoice) if invoice is not None else ([], [])
    exact = []
    probable = []
    possible = []

    base_filter = []
    if exclude_id:
        base_filter.append(Invoice.id != exclude_id)
    # Never match against soft-deleted invoices — a deleted copy must not flag a
    # live invoice as a duplicate.
    base_filter.append(Invoice.is_deleted == 0)
    # Exclude cancelled/exception statuses from duplicate check
    base_filter.append(Invoice.status.notin_(["exception"]))

    # ── Strategy 1: Exact match on invoice number ────────────────────────
    # A shared invoice number is a duplicate-billing red flag EVEN when the
    # supplier differs (e.g. two vendors submitting the same invoice) — so we
    # match on the number alone rather than narrowing by NTN. This surfaces as
    # a "danger" banner instead of a soft "possible" one.
    if invoice_number and invoice_number.strip():
        exact_q = select(Invoice).where(
            and_(
                func.lower(Invoice.invoice_number) == invoice_number.strip().lower(),
                *base_filter,
            )
        )
        result = await db.execute(exact_q.limit(10))
        dup_ids = {m["id"] for m in duplicates + different_gr}
        exact = [
            _to_match_dict(inv, "exact")
            for inv in result.scalars().all()
            if inv.id not in dup_ids
        ]

    # ── Strategy 2: Probable — same supplier + similar amount + close dates ─
    if supplier_ntn and supplier_ntn.strip() and total_amount is not None:
        tolerance = total_amount * 0.01  # 1% tolerance
        low = total_amount - tolerance
        high = total_amount + tolerance

        probable_q = select(Invoice).where(
            and_(
                func.lower(Invoice.supplier_ntn) == supplier_ntn.strip().lower(),
                Invoice.total_amount.between(low, high),
                *base_filter,
            )
        )
        # Filter by date range if available
        if invoice_date:
            try:
                # Parse common date formats
                parsed = _parse_date(invoice_date)
                if parsed:
                    date_low = (parsed - timedelta(days=7)).strftime("%Y-%m-%d")
                    date_high = (parsed + timedelta(days=7)).strftime("%Y-%m-%d")
                    probable_q = probable_q.where(
                        Invoice.invoice_date.between(date_low, date_high)
                    )
            except Exception:
                pass

        result = await db.execute(probable_q.limit(10))
        probable_raw = result.scalars().all()
        # Exclude any already listed above
        exact_ids = {m["id"] for m in exact} | {m["id"] for m in duplicates + different_gr}
        probable = [
            _to_match_dict(inv, "probable")
            for inv in probable_raw
            if inv.id not in exact_ids
        ]

    # ── Strategy 3: Possible — same amount + same date (any supplier) ─────
    if total_amount is not None and invoice_date:
        tolerance = total_amount * 0.005  # 0.5% tolerance
        low = total_amount - tolerance
        high = total_amount + tolerance

        possible_q = select(Invoice).where(
            and_(
                Invoice.total_amount.between(low, high),
                Invoice.invoice_date == invoice_date,
                *base_filter,
            )
        )
        result = await db.execute(possible_q.limit(10))
        seen_ids = (
            {m["id"] for m in exact} | {m["id"] for m in probable} | {m["id"] for m in duplicates + different_gr}
        )
        possible = [
            _to_match_dict(inv, "possible")
            for inv in result.scalars().all()
            if inv.id not in seen_ids
        ]

    has_duplicates = bool(duplicates or different_gr or exact or probable or possible)
    return {
        "has_duplicates": has_duplicates,
        "is_duplicate": bool(duplicates),
        "duplicate_matches": duplicates,
        "different_gr_matches": different_gr,
        "exact_matches": exact,
        "probable_matches": probable,
        "possible_matches": possible,
        "total_matches": len(duplicates) + len(different_gr) + len(exact) + len(probable) + len(possible),
    }


def _to_match_dict(inv: Invoice, match_type: str) -> dict:
    return {
        "id": inv.id,
        "invoice_number": inv.invoice_number,
        "supplier_name": inv.supplier_name,
        "supplier_ntn": inv.supplier_ntn,
        "total_amount": inv.total_amount,
        "currency": inv.currency,
        "invoice_date": inv.invoice_date,
        "status": inv.status,
        "match_type": match_type,
        "created_at": inv.created_at.isoformat() if inv.created_at else None,
    }


def _parse_date(date_str: str) -> datetime | None:
    """Try common date formats."""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d %b %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(date_str.strip(), fmt)
        except ValueError:
            continue
    return None
