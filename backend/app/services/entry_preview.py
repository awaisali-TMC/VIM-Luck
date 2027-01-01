"""Preview of the invoice's accounting entry before parking (client email 2026-11-27,
point 4), built by VIM from exactly what the park would send.

It is NOT SAP's simulation: SAP decides the real GL accounts (GR/IR clearing,
price differences) when it posts. VIM shows the vendor line, one line per item
with its GL account (services/gl_accounts.py: the GR/IR account of the receipt, else
the PO's account assignment) and cost center (EKKN), the tax per tax code and the withholding tax it expects.
A true simulation needs an SAP call that leaves no document and starts no
workflow: still to be confirmed by Lucky's ABAP team.
"""
import logging

logger = logging.getLogger(__name__)


def account_assignments(po_items: list[tuple[str, int]]) -> dict[tuple[str, int], dict]:
    """{(po, item): {gl_account, cost_center, order, asset}} from EKKN; {} when SAP
    has none or the table can't be read (the preview then says so)."""
    from app.services.sap_invoice_post import _get_connector
    from app.services.sap_po_service import _parse_delimited_rows
    out: dict = {}
    pos = sorted({p for p, _i in po_items})
    if not pos:
        return out
    sap = _get_connector()
    sap.connect()
    try:
        for po in pos:
            res = sap.call(
                "RFC_READ_TABLE", QUERY_TABLE="EKKN", DELIMITER="|", ROWCOUNT="200",
                input_tables={"OPTIONS": [{"TEXT": f"EBELN = '{str(po).zfill(10)}' "}],
                              "FIELDS": [{"FIELDNAME": f} for f in ("EBELP", "SAKTO", "KOSTL", "AUFNR", "ANLN1")]},
                tables=["DATA", "FIELDS"],
                table_fields={"DATA": ["WA"], "FIELDS": ["FIELDNAME", "OFFSET", "LENGTH"]},
            )
            for r in _parse_delimited_rows(res.get("DATA", []), res.get("FIELDS", [])):
                try:
                    item = int((r.get("EBELP") or "0").strip() or 0)
                except ValueError:
                    continue
                out.setdefault((po, item), {
                    "gl_account": (r.get("SAKTO") or "").strip().lstrip("0"),
                    "cost_center": (r.get("KOSTL") or "").strip().lstrip("0"),
                    "order": (r.get("AUFNR") or "").strip().lstrip("0"),
                    "asset": (r.get("ANLN1") or "").strip().lstrip("0"),
                })
    finally:
        sap.disconnect()
    return out


def build(*, vendor_number: str, vendor_name: str, company_code: str, currency: str, reference: str,
          document_date: str, posting_date: str, items: list[dict], default_po: str, tax_by_code: dict,
          tax_amount: float, gross: float, calc_tax: bool, wht: list[dict], assignments: dict | None,
          assignment_note: str | None,
          wht_note: str | None = None, gl: dict | None = None) -> dict:
    gl = gl or {}
    names = gl.get("names") or {}

    def account(number: str | None) -> dict:
        return {"gl_account": number or "", "gl_name": names.get(number or "", "")}

    lines = [{"side": "credit", "account": f"Vendor {vendor_number.lstrip('0')}", "text": vendor_name,
              **account(gl.get("vendor")), "amount": round(gross, 2)}]
    for li in items:
        po = li.get("po_number") or default_po
        key = (po, int(li.get("po_item") or 0))
        acc = (assignments or {}).get(key) or {}
        ref = li.get("sheet_no") or li.get("ref_doc")
        text = f"PO {po} item {li.get('po_item')}" + (f" · {'SES' if li.get('sheet_no') else 'GR'} {ref}" if ref else "")
        if li.get("cond_type"):
            text += f" · {li['cond_type']} (planned delivery cost)"
        # A valued receipt: the invoice clears its GR/IR account, also on a PO with a
        # cost center. Without one the PO's own account is debited.
        freight = bool(li.get("cond_type"))
        clearing = (gl.get("items") or {}).get((*key, freight))
        own = None if clearing or freight else acc.get("gl_account")
        lines.append({
            "side": "debit",
            "account": "Freight clearing" if freight else "PO account" if own else "GR/IR clearing",
            **account(clearing or own),
            "cost_center": acc.get("cost_center") or acc.get("order") or acc.get("asset") or "",
            "text": text, "quantity": li.get("quantity") if not li.get("sheet_no") else None,
            "unit": li.get("po_unit") if not li.get("sheet_no") else None,
            "tax_code": li.get("tax_code"), "amount": round(float(li.get("amount") or 0), 2),
        })
    taxes = ({k: v for k, v in tax_by_code.items() if v} if tax_by_code else {})
    if calc_tax:
        lines.append({"side": "debit", "account": "Input tax (SAP calculates)", "text": "Calculate Tax is on",
                      **account(next(iter(gl["tax"].values())) if len(gl.get("tax") or {}) == 1 else None),
                      "amount": round(tax_amount, 2)})
    else:
        for code, amount in sorted(taxes.items()):
            lines.append({"side": "debit", "account": f"Input tax {code}", "text": "",
                          **account((gl.get("tax") or {}).get(code)), "amount": round(amount, 2)})
    debit = round(sum(x["amount"] for x in lines if x["side"] == "debit"), 2)
    credit = round(sum(x["amount"] for x in lines if x["side"] == "credit"), 2)
    wht_total = round(sum(w.get("estimate") or 0 for w in wht), 2)
    return {
        "vendor": {"number": vendor_number, "name": vendor_name}, "company_code": company_code,
        "currency": currency, "reference": reference, "document_date": document_date, "posting_date": posting_date,
        "lines": lines, "debit": debit, "credit": credit, "balanced": abs(debit - credit) <= 0.01,
        "withholding_tax_note": wht_note, "withholding_tax": wht, "withholding_tax_total": wht_total,
        "vendor_net_of_wht": round(gross - wht_total, 2) if wht else None,
        "assignment_note": assignment_note, "gl_problems": gl.get("problems") or [],
        "note": ("Built by VIM from what is sent to SAP. The GL accounts are the ones SAP used on the "
                 "goods receipt and has set for the vendor and the tax code; SAP adds a price difference line when it posts. Withholding tax is VIM's estimate."),
    }
