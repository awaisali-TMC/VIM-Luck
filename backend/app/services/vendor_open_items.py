"""The vendor's open items (MIR4's "OI" button, FBL1N): posted and not yet paid, from BSIK.

Amounts are in the company code's currency; what Lucky owes is positive, a debit
(credit note, payment on account) negative. Special G/L items (advances, UMSKZ) are
listed but totalled apart, as FBL1N does. Parked invoices are not in BSIK.
Standard field names, not verified on AUP.
"""
from datetime import date, timedelta

MAX_ROWS = 1000
_FIELDS = ["BELNR", "GJAHR", "BUZEI", "BLART", "BUDAT", "BLDAT", "XBLNR", "SHKZG", "DMBTR", "WAERS", "WRBTR",
           "ZFBDT", "ZBD1T", "ZBD2T", "ZBD3T", "REBZG", "UMSKZ", "BSTAT"]


def _date(raw: str) -> date | None:
    raw = (raw or "").strip()
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8])) if len(raw) == 8 else None
    except ValueError:
        return None


def _days(row: dict) -> int:
    """Net days: the last payment term filled in. They come back as '45' or '45.'."""
    for f in ("ZBD3T", "ZBD2T", "ZBD1T"):
        try:
            if n := int(float(row[f] or 0)):
                return n
        except ValueError:
            continue
    return 0


def build(rows: list[dict], today: date) -> dict:
    from app.services.sap_entry import _num
    items = []
    for r in rows:
        if r["BSTAT"] in ("S", "V", "W", "Z"):       # noted or parked: not a posted debt
            continue
        owed = r["SHKZG"] == "H"
        base = _date(r["ZFBDT"])
        # A debit not tied to an invoice (REBZG) is due at once, whatever its terms.
        due = base + timedelta(days=_days(r) if owed or r["REBZG"] else 0) if base else None
        sign = 1 if owed else -1
        items.append({
            "document": r["BELNR"], "year": r["GJAHR"], "line": r["BUZEI"], "type": r["BLART"], "reference": r["XBLNR"],
            "posting_date": d.isoformat() if (d := _date(r["BUDAT"])) else None,
            "document_date": d.isoformat() if (d := _date(r["BLDAT"])) else None,
            "due_date": due.isoformat() if due else None,
            "overdue_days": max((today - due).days, 0) if due and owed else 0,
            "amount": round(sign * _num(r["DMBTR"]), 2), "currency": r["WAERS"],
            "amount_doc": round(sign * _num(r["WRBTR"]), 2), "special": r["UMSKZ"],
        })
    items.sort(key=lambda x: (x["due_date"] or "9999", x["document"], x["line"]))
    normal = [x for x in items if not x["special"]]
    return {
        "items": items, "total": round(sum(x["amount"] for x in normal), 2),
        "overdue": round(sum(x["amount"] for x in normal if x["overdue_days"]), 2),
        "special_total": round(sum(x["amount"] for x in items if x["special"]), 2),
    }


def read(vendor_number: str, company_code: str) -> dict:
    from app.services.sap_entry import _read
    from app.services.sap_invoice_post import _get_connector
    vendor = (vendor_number or "").strip()
    vendor = vendor.zfill(10) if vendor.isdigit() else vendor
    sap = _get_connector()
    sap.connect()
    try:
        rows = _read(sap, "BSIK", [f"LIFNR = '{vendor}' ", f"AND BUKRS = '{company_code.strip()}' "], _FIELDS,
                     rows=str(MAX_ROWS + 1))
    finally:
        sap.disconnect()
    return {**build(rows[:MAX_ROWS], date.today()), "truncated": len(rows) > MAX_ROWS}
