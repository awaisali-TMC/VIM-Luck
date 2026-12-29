"""Which POs an invoice is matched to (client 2026-11-27 #7: one invoice, several POs).

`invoices.matched_po_id` stays the first ("primary") PO, so everything that knows
only one PO keeps working; `invoices.extra_po_ids` (JSON list) holds the others.
"""
import json


def extra_po_ids(invoice) -> list[int]:
    try:
        ids = json.loads(invoice.extra_po_ids) if invoice.extra_po_ids else []
    except (TypeError, ValueError):
        return []
    out = []
    for i in ids if isinstance(ids, list) else []:
        try:
            i = int(i)
        except (TypeError, ValueError):
            continue
        if i != invoice.matched_po_id and i not in out:
            out.append(i)
    return out


def invoice_po_ids(invoice) -> list[int]:
    """The primary PO first, then the others; [] when not matched."""
    if not invoice.matched_po_id:
        return []
    return [invoice.matched_po_id, *extra_po_ids(invoice)]


def set_extra_po_ids(invoice, ids: list[int]) -> None:
    ids = [i for i in dict.fromkeys(ids) if i and i != invoice.matched_po_id]
    invoice.extra_po_ids = json.dumps(ids) if ids else None
