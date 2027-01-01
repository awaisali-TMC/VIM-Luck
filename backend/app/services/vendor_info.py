"""The vendor as SAP's master holds it, for the invoice page's Vendor Information card:
LFA1 (name, group, phone, address, tax numbers, blocks), ADR6 (e-mail), LFB1 (terms,
reconciliation account), LFBK / BNKA / TIBAN (bank), T052 (days of the terms), LFBW (WHT).

Each table is read on its own: one SAP refuses leaves its fields empty and is named in
`problems`. Standard field names; not verified on AUP beyond LFA1 STCD*, LFB1-AKONT and LFBW.
"""
import logging
from datetime import date, timedelta

logger = logging.getLogger(__name__)


def _iso(raw: str) -> str | None:
    raw = (raw or "").strip()
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}" if len(raw) == 8 and raw.strip("0") else None


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def due_date(net_days: int | None, baseline: str | None, invoice_date: str | None) -> dict | None:
    """Baseline date (what SAP counts from) when the invoice has one, else its own date."""
    if net_days is None:
        return None
    for value, label in ((baseline, "baseline date"), (invoice_date, "invoice date")):
        if day := _day(value):
            return {"date": (day + timedelta(days=net_days)).isoformat(), "days": net_days, "from": label}
    return None


def read(vendor_number: str, company_code: str, po_number: str = "") -> dict | None:
    """None when SAP has no such vendor. Raises when LFA1 itself can't be read."""
    from app.services.sap_entry import _read
    from app.services.sap_invoice_post import _get_connector
    vendor = (vendor_number or "").strip()
    vendor = vendor.zfill(10) if vendor.isdigit() else vendor
    company = (company_code or "").strip()
    refused: list[str] = []
    sap = _get_connector()
    sap.connect()

    def table(name, where, fields, shown):
        try:
            return _read(sap, name, where, fields)
        except Exception as exc:
            logger.warning("Vendor info: %s not read: %s", name, exc)
            refused.append(f"{shown} ({name})")
            return []

    try:
        rows = _read(sap, "LFA1", [f"LIFNR = '{vendor}' "],
                     ["NAME1", "KTOKK", "ERDAT", "TELF1", "TELF2", "STRAS", "ORT01", "PSTLZ", "LAND1", "ADRNR",
                      "STCD1", "STCD2", "STCD3", "SPERR", "LOEVM"])
        if not rows:
            return None
        v = rows[0]
        by_company = [f"LIFNR = '{vendor}' ", f"AND BUKRS = '{company}' "]
        mail = table("ADR6", [f"ADDRNUMBER = '{v['ADRNR']}' "], ["SMTP_ADDR"], "e-mail") if v["ADRNR"] else []
        own = (table("LFB1", by_company, ["ZTERM", "AKONT", "SPERR", "LOEVM"], "payment terms") if company else []) or [{}]
        own = own[0]
        order = table("EKKO", [f"EBELN = '{po_number.zfill(10)}' "], ["ZTERM"], "the PO's terms") if po_number else []
        from_po = bool(order and order[0]["ZTERM"])
        code = order[0]["ZTERM"] if from_po else own.get("ZTERM", "")
        terms = None
        if code:
            t = table("T052", [f"ZTERM = '{code}' "], ["ZTAG1", "ZTAG2", "ZTAG3", "ZFAEL", "ZMONA"], "days of the payment terms")
            days = None
            # A fixed day / added months, or several day limits, is SAP's to work out.
            if len(t) == 1 and not (t[0]["ZFAEL"].strip("0") or t[0]["ZMONA"].strip("0")):
                days = next((int(x) for x in (t[0]["ZTAG3"], t[0]["ZTAG2"], t[0]["ZTAG1"]) if x.strip("0").isdigit()), 0)
            terms = {"code": code, "net_days": days, "from_po": from_po}
        banks = []
        for b in table("LFBK", [f"LIFNR = '{vendor}' "], ["BANKS", "BANKL", "BANKN", "BKREF", "KOINH"], "bank"):
            at = [f"BANKS = '{b['BANKS']}' ", f"AND BANKL = '{b['BANKL']}' "]
            name = table("BNKA", at, ["BANKA"], "bank name")
            iban = table("TIBAN", [*at, f"AND BANKN = '{b['BANKN']}' "], ["IBAN"], "IBAN")
            banks.append({"name": name[0]["BANKA"] if name else b["BANKL"], "holder": b["KOINH"],
                          # Accounts over 18 characters continue in the reference field.
                          "account": b["BANKN"] + (b["BKREF"] if len(b["BANKN"]) == 18 else ""),
                          "iban": iban[0]["IBAN"] if iban else ""})
        wht = [w["WITHT"] + (f"/{w['WT_WITHCD']}" if w["WT_WITHCD"] not in ("", w["WITHT"]) else "")
               for w in (table("LFBW", by_company, ["WITHT", "WT_WITHCD", "WT_SUBJCT"], "WHT types") if company else [])
               if w["WT_SUBJCT"].upper() == "X"]
    finally:
        sap.disconnect()
    state = ("deleted" if v["LOEVM"] or own.get("LOEVM") else "blocked" if v["SPERR"] or own.get("SPERR") else "active")
    refused = list(dict.fromkeys(refused))
    return {
        "number": vendor.lstrip("0"), "name": v["NAME1"], "state": state, "account_group": v["KTOKK"],
        "created": _iso(v["ERDAT"]), "phone": v["TELF1"], "mobile": v["TELF2"],
        "email": mail[0]["SMTP_ADDR"] if mail else "",
        "address": ", ".join(x for x in (v["STRAS"], v["ORT01"], v["PSTLZ"], v["LAND1"]) if x),
        "ntn": v["STCD1"], "strn": v["STCD2"], "cnic": v["STCD3"],
        "banks": banks, "terms": terms, "reconciliation_account": own.get("AKONT", "").lstrip("0"), "wht_types": wht,
        "problems": ([f"Could not be read from SAP: {', '.join(refused)}. VIM's SAP user TMC_VIM needs read access "
                      f"to these tables."] if refused else []),
    }
