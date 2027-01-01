"""The GL accounts behind the Simulate card (client 2026-11-27, point 4).

SAP picks them itself when it posts, so they are read from where SAP has already
decided them:
  vendor   LFB1-AKONT, the vendor's reconciliation account
  goods    the GR's own accounting document (BKPF AWTYP 'MKPF', AWKEY = receipt +
           year): its BSEG line with KTOSL 'WRX' for the PO item is the GR/IR account
           the invoice clears. Freight: the 'FR*' line. A 103 has no accounting
           document, its 105 has.
  tax      T030K (KTOSL 'VST') per tax code
  names    SKAT, English
Every part is best effort: what can't be read is left empty, with a reason.
T030K, T001 and SKAT are not verified on AUP.
"""
import logging

logger = logging.getLogger(__name__)

MAX_RECEIPTS = 12


def _strip(v) -> str:
    return (v or "").strip().lstrip("0")


def read(*, vendor_number: str, company_code: str, items: list[tuple[str, int, bool]], tax_codes: list[str]) -> dict:
    """items = [(po, po_item, is_freight)]. Returns {"vendor", "items": {(po, item, is_freight): gl},
    "tax": {code: gl}, "names": {gl: text}, "problems": [..]}."""
    from app.services.sap_entry import _read, read_problem
    from app.services.sap_invoice_post import _get_connector
    out: dict = {"vendor": "", "items": {}, "tax": {}, "names": {}, "problems": []}
    wanted = set(items)
    sap = _get_connector()
    sap.connect()
    try:
        try:
            r = _read(sap, "LFB1", [f"LIFNR = '{(vendor_number or '').strip().zfill(10)}' ",
                                    f"AND BUKRS = '{company_code}' "], ["AKONT"])
            out["vendor"] = _strip(r[0]["AKONT"]) if r else ""
        except Exception as exc:
            out["problems"].append(read_problem("The vendor's GL account", "LFB1", exc))

        for po in sorted({p for p, _i, _f in wanted}):
            try:
                _receipt_accounts(sap, _read, po, company_code, wanted, out["items"])
            except Exception as exc:
                out["problems"].append(read_problem(f"The GR/IR account of PO {po}", "EKBE / BKPF / BSEG", exc))

        chart = ""
        try:
            r = _read(sap, "T001", [f"BUKRS = '{company_code}' "], ["KTOPL"])
            chart = r[0]["KTOPL"] if r else ""
        except Exception as exc:
            logger.info("T001 not read: %s", exc)
        for code in sorted({c for c in tax_codes if c}):
            try:
                where = ["KTOSL = 'VST' ", f"AND MWSKZ = '{code}' "] + ([f"AND KTOPL = '{chart}' "] if chart else [])
                found = {_strip(r["KONTS"]) for r in _read(sap, "T030K", where, ["KONTS"])} - {""}
                if len(found) == 1:          # several charts of accounts: not ours to guess
                    out["tax"][code] = found.pop()
            except Exception as exc:
                out["problems"].append(read_problem("The input tax GL account", "T030K", exc))
                break
        for gl in {out["vendor"], *out["items"].values(), *out["tax"].values()} - {""}:
            try:
                where = ["SPRAS = 'E' ", f"AND SAKNR = '{gl.zfill(10)}' "] + ([f"AND KTOPL = '{chart}' "] if chart else [])
                r = _read(sap, "SKAT", where, ["TXT50"])
                if r and r[0]["TXT50"]:
                    out["names"][gl] = r[0]["TXT50"]
            except Exception as exc:        # only a name: the number is what matters
                logger.info("SKAT not read: %s", exc)
                break
    finally:
        sap.disconnect()
    return out


def _receipt_accounts(sap, _read, po: str, company_code: str, wanted: set, found: dict) -> None:
    """Fill found[(po, item, is_freight)] from the accounting documents of the PO's receipts."""
    need = {k for k in wanted if k[0] == po}
    rows = _read(sap, "EKBE", [f"EBELN = '{po.zfill(10)}' ", "AND VGABE = '1' "], ["EBELP", "GJAHR", "BELNR", "BWART"])
    numbers = {int(r["EBELP"] or 0) for r in rows}
    need = {k for k in need if k[1] in numbers}
    receipts: dict = {}
    for r in rows:
        if r["BWART"] in ("101", "105"):
            receipts.setdefault((r["GJAHR"], r["BELNR"]), set()).add(int(r["EBELP"] or 0))
    for (year, doc), on_doc in sorted(receipts.items(), reverse=True)[:MAX_RECEIPTS]:
        need -= set(found)
        if not need:
            return
        if not any(k[1] in on_doc for k in need):
            continue
        for h in _read(sap, "BKPF", ["AWTYP = 'MKPF' ", f"AND AWKEY = '{doc}{year}' ",
                                     f"AND BUKRS = '{company_code}' "], ["BELNR", "GJAHR"]):
            for ln in _read(sap, "BSEG", [f"BUKRS = '{company_code}' ", f"AND BELNR = '{h['BELNR']}' ",
                                          f"AND GJAHR = '{h['GJAHR']}' "], ["KTOSL", "HKONT", "EBELN", "EBELP"]):
                freight = ln["KTOSL"].startswith("FR")
                if (ln["KTOSL"] == "WRX" or freight) and _strip(ln["EBELN"]) == _strip(po) and _strip(ln["HKONT"]):
                    found.setdefault((po, int(ln["EBELP"] or 0), freight), _strip(ln["HKONT"]))
