"""Client rule (2027-01-01): an invoice whose supplier is not active for Sales Tax is not parked.

For goods / supply. A service (and freight) supplier is registered for the provincial sales tax, not FBR's,
so it is not held to this. Only FBR's own answer blocks: "inactive", or no record when FBR was really asked.
No answer, no NTN, or only a local list without the vendor = "unknown", which never blocks.
"""
import logging

from app.config import settings

logger = logging.getLogger(__name__)

GOODS_TAX_RATE = 18.0          # client, same day: goods / supply = 18% (tax code 2I)


async def check(db, invoice, want_kind: bool = False) -> dict:
    """{status: active|inactive|not_found|unknown, blocked, message, supply_kind, tax_warning}.

    supply_kind is read from SAP only when it matters (the vendor is not active) or is asked for."""
    from app.services.fbr_verification import fbr_status_detail
    out = {"status": "unknown", "blocked": False, "message": None, "supply_kind": None, "tax_warning": None}
    ntn = (invoice.supplier_ntn or "").strip()
    source = None
    if ntn and settings.SALES_TAX_ACTIVE_REQUIRED:
        try:
            st = (await fbr_status_detail(ntn, live=settings.FBR_LIVE_LOOKUP_ENABLED, sales_only=True))["sales_tax"]
            out["status"], source = st["status"], st.get("source")
        except Exception:
            logger.warning("Sales tax status not read for invoice %s", invoice.id, exc_info=True)
    not_active = out["status"] == "inactive" or (out["status"] == "not_found" and source == "live_api")
    if not_active or want_kind:
        out["supply_kind"] = await _kind(db, invoice)
    if not_active and out["supply_kind"] != "service":
        out["blocked"] = True
        how = "is inactive for Sales Tax" if out["status"] == "inactive" else "is not on FBR's active list for Sales Tax"
        out["message"] = (f"The supplier (NTN {ntn}) {how}. An invoice from a supplier that is not active for Sales "
                          "Tax cannot be parked. Check that the NTN on the invoice is right.")
    tax = float(invoice.tax_amount or invoice.gst_amount or 0)
    net = float(invoice.subtotal_amount or 0) or float(invoice.total_amount or 0) - tax
    if out["supply_kind"] == "goods" and net > 0 and abs(tax / net * 100 - GOODS_TAX_RATE) > 0.1:
        out["tax_warning"] = (f"Goods carry {GOODS_TAX_RATE:g}% sales tax; this invoice shows {tax / net * 100:.2f}%. "
                              "Check the amounts and the tax code.")
    return out


async def _kind(db, invoice) -> str | None:
    if invoice.sap_layout == "delivery":
        return "service"
    if not invoice.matched_po_id or not settings.SAP_ENABLED:
        return None
    from app.routers.sap import _ensure_dll, _invoice_supply_kind
    try:
        _ensure_dll()
        return await _invoice_supply_kind(db, invoice)
    except Exception:
        logger.warning("Goods / service not read for invoice %s", invoice.id, exc_info=True)
        return None
