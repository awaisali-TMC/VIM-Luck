"""What SAP recorded for a parked or posted invoice (client email 2026-11-27, point 6):
the vendor account, the amounts and the tax / withholding tax, read back from SAP.

Parked document: RBKP (header) + RSEG (items). Posted: the FI document behind it
(BKPF where AWKEY = invoice document + year) with its lines (BSEG: vendor, GL
accounts, cost centers, tax) and the withholding tax (WITH_ITEM). Every part is
read on its own; a table `TMC_VIM` may not read is reported, not fatal.
Field names are SAP standard but **not yet verified on AUP**; reading BKPF/BSEG/
WITH_ITEM needs Basis to grant read access.
"""
import logging

logger = logging.getLogger(__name__)


def _read(sap, table, where: list[str], fields: list[str], rows: str = "500") -> list[dict]:
    from app.services.sap_po_service import _parse_delimited_rows
    res = sap.call(
        "RFC_READ_TABLE", QUERY_TABLE=table, DELIMITER="|", ROWCOUNT=rows,
        input_tables={"OPTIONS": [{"TEXT": w} for w in where], "FIELDS": [{"FIELDNAME": f} for f in fields]},
        tables=["DATA", "FIELDS"],
        table_fields={"DATA": ["WA"], "FIELDS": ["FIELDNAME", "OFFSET", "LENGTH"]},
    )
    return [{k: (v or "").strip() for k, v in r.items()}
            for r in _parse_delimited_rows(res.get("DATA", []), res.get("FIELDS", []))]


def _num(v) -> float:
    v = (v or "").replace(",", "").strip()
    try:
        return -float(v[:-1]) if v.endswith("-") else float(v or 0)
    except ValueError:
        return 0.0


def _why(exc: Exception) -> str:
    return " ".join(f"{type(exc).__name__}: {exc}".split())[:200]


def read_problem(label: str, table: str, exc: Exception) -> str:
    """A refused SAP table read in words a user understands. RFC_READ_TABLE
    raises NOT_AUTHORIZED (SAIS 099) when TMC_VIM lacks read access to it."""
    raw = str(exc)
    if "NOT_AUTHORIZED" in raw or "SAIS" in raw and "099" in raw:
        return (f"{label} could not be shown: VIM has no permission to read SAP table {table}. "
                f"Ask Basis to give user TMC_VIM read access to {table}.")
    return f"{label} could not be read from SAP (table {table}): {_why(exc)}"


def document_pos(document: str, year: str) -> list[str]:
    """The POs an invoice document really carries in SAP (RSEG). VIM's matched PO can differ
    when the invoice was re-matched after its park. Raises when SAP can't be read."""
    from app.services.sap_invoice_post import _get_connector
    sap = _get_connector()
    sap.connect()
    try:
        found = _read(sap, "RSEG", [f"BELNR = '{(document or '').strip().zfill(10)}' ",
                                    f"AND GJAHR = '{(year or '').strip()}' "], ["EBELN"])
    finally:
        sap.disconnect()
    return list(dict.fromkeys(r["EBELN"] for r in found if r["EBELN"]))


def document_grs(document: str, year: str) -> list[str]:
    """The goods receipts an invoice document bills in SAP, as "year/number/item". Raises when unreadable."""
    from app.services.sap_invoice_post import _get_connector
    sap = _get_connector()
    sap.connect()
    try:
        return gr_keys_of(sap, (document or "").strip().zfill(10), (year or "").strip())
    finally:
        sap.disconnect()


def gr_keys_of(sap, doc: str, year: str) -> list[str]:
    rows = _read(sap, "RSEG", [f"BELNR = '{doc}' ", f"AND GJAHR = '{year}' "], ["LFGJA", "LFBNR", "LFPOS"])
    return [f"{r['LFGJA']}/{r['LFBNR']}/{r['LFPOS']}" for r in rows if r["LFBNR"].strip("0")]


def read_entry(document: str, year: str, company_code: str) -> dict:
    from app.services.sap_invoice_post import _get_connector
    doc = (document or "").strip().zfill(10)
    year = (year or "").strip()
    out: dict = {"document": doc, "year": year, "header": None, "items": [], "fi": None, "problems": []}
    sap = _get_connector()
    sap.connect()
    try:
        try:
            h = _read(sap, "RBKP", [f"BELNR = '{doc}' ", f"AND GJAHR = '{year}' "],
                      ["RBSTAT", "LIFNR", "XBLNR", "RMWWR", "BUKRS", "STBLG"])
            if h:
                r = h[0]
                out["header"] = {"status": {"5": "posted"}.get(r["RBSTAT"], "parked"), "vendor": r["LIFNR"].lstrip("0"),
                                 "reference": r["XBLNR"], "gross": _num(r["RMWWR"]), "company_code": r["BUKRS"],
                                 "reversed_by": r["STBLG"] or None}
            else:
                out["problems"].append(f"SAP has no invoice document {doc}/{year} (RBKP): deleted or never saved.")
        except Exception as exc:
            out["problems"].append(read_problem("Invoice header", "RBKP", exc))
        try:
            out["items"] = [{"po_number": r["EBELN"], "po_item": r["EBELP"].lstrip("0"), "gr": r["LFBNR"],
                             "amount": _num(r["WRBTR"]), "quantity": _num(r["MENGE"])}
                            for r in _read(sap, "RSEG", [f"BELNR = '{doc}' ", f"AND GJAHR = '{year}' "],
                                           ["BUZEI", "EBELN", "EBELP", "LFBNR", "WRBTR", "MENGE"])]
        except Exception as exc:
            out["problems"].append(read_problem("Invoice items", "RSEG", exc))
        if (out["header"] or {}).get("status") != "posted":
            return out
        try:
            fi = _read(sap, "BKPF", [f"AWKEY = '{doc}{year}' ", f"AND BUKRS = '{company_code}' "],
                       ["BELNR", "GJAHR", "BLART", "BUDAT"])
        except Exception as exc:
            out["problems"].append(read_problem("Accounting document", "BKPF", exc))
            return out
        if not fi:
            out["problems"].append("SAP shows the invoice as posted, but its accounting document (BKPF) was not found.")
            return out
        f = fi[0]
        out["fi"] = {"document": f["BELNR"], "year": f["GJAHR"], "type": f["BLART"], "posting_date": f["BUDAT"],
                     "lines": [], "withholding_tax": []}
        key = [f"BUKRS = '{company_code}' ", f"AND BELNR = '{f['BELNR']}' ", f"AND GJAHR = '{f['GJAHR']}' "]
        try:
            for r in _read(sap, "BSEG", key, ["BUZEI", "KOART", "HKONT", "LIFNR", "KOSTL", "SHKZG", "DMBTR", "MWSKZ", "SGTXT"]):
                amount = _num(r["DMBTR"])
                out["fi"]["lines"].append({
                    "line": r["BUZEI"], "kind": {"K": "vendor", "S": "GL", "D": "customer", "A": "asset", "M": "material"}.get(r["KOART"], r["KOART"]),
                    "account": (r["LIFNR"] if r["KOART"] == "K" else r["HKONT"]).lstrip("0"), "cost_center": r["KOSTL"].lstrip("0"),
                    "debit": amount if r["SHKZG"] == "S" else 0.0, "credit": amount if r["SHKZG"] == "H" else 0.0,
                    "tax_code": r["MWSKZ"], "text": r["SGTXT"]})
        except Exception as exc:
            out["problems"].append(read_problem("Accounting lines", "BSEG", exc))
        try:
            out["fi"]["withholding_tax"] = [
                {"wht_type": r["WITHT"], "wht_code": r["WT_WITHCD"], "base": _num(r["WT_QSSHH"]), "amount": _num(r["WT_QBSHH"])}
                for r in _read(sap, "WITH_ITEM", key, ["WITHT", "WT_WITHCD", "WT_QSSHH", "WT_QBSHH"])]
        except Exception as exc:
            out["problems"].append(read_problem("Withholding tax", "WITH_ITEM", exc))
    finally:
        sap.disconnect()
    return out
