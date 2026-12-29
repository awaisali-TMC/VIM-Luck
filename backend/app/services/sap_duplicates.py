"""Duplicates in SAP itself (client email 2026-11-27, point 2): an invoice SAP already
holds, parked or posted, by any route (VIM, MIR7, MIRO).

(a) same vendor + same reference: RBKP `LIFNR` + `XBLNR`;
(b) same goods receipt + same amount: RSEG rows referencing the GR
    (`LFBNR`/`LFGJA`/`LFPOS`) whose document (RBKP `RMWWR`) has the same gross.
Reversed documents (`STBLG` filled) do not count. Read with RFC_READ_TABLE; the
caller decides what an unreadable table means (VIM goes on and says so).
Field names are SAP standard but **not yet verified on AUP**.
"""
import logging

logger = logging.getLogger(__name__)


def _read(sap, table, where: list[str], fields: list[str], rows: str = "200") -> list[dict]:
    from app.services.sap_po_service import _parse_delimited_rows
    res = sap.call(
        "RFC_READ_TABLE", QUERY_TABLE=table, DELIMITER="|", ROWCOUNT=rows,
        input_tables={"OPTIONS": [{"TEXT": w} for w in where],
                      "FIELDS": [{"FIELDNAME": f} for f in fields]},
        tables=["DATA", "FIELDS"],
        table_fields={"DATA": ["WA"], "FIELDS": ["FIELDNAME", "OFFSET", "LENGTH"]},
    )
    return [{k: (v or "").strip() for k, v in r.items()}
            for r in _parse_delimited_rows(res.get("DATA", []), res.get("FIELDS", []))]


def _num(v) -> float:
    try:
        v = (v or "").replace(",", "").strip()
        return -float(v[:-1]) if v.endswith("-") else float(v or 0)
    except ValueError:
        return 0.0


STATUS = {"A": "parked", "B": "parked", "C": "parked", "D": "parked", "5": "posted", "": "posted"}


def find_in_sap(vendor: str, reference: str, company_code: str, gr_keys: list[str], gross: float,
                own_doc: str = "") -> list[dict]:
    """SAP invoice documents this invoice would duplicate:
    [{document, year, status, why}] (why = "same vendor and reference" / "same goods receipt and amount")."""
    from app.services.sap_invoice_post import _get_connector
    vendor = (vendor or "").strip()
    vendor = vendor.zfill(10) if vendor.isdigit() else vendor
    ref = (reference or "").strip().upper().replace("'", "")[:16]
    own = (own_doc or "").strip().lstrip("0")
    found: dict[tuple, dict] = {}
    head = ["BELNR", "GJAHR", "RBSTAT", "STBLG", "RMWWR"]
    sap = _get_connector()
    sap.connect()
    try:
        def keep(r, why):
            if r.get("STBLG") or r["BELNR"].lstrip("0") == own:
                return
            found.setdefault((r["BELNR"], r["GJAHR"]), {
                "document": r["BELNR"], "year": r["GJAHR"], "status": STATUS.get(r.get("RBSTAT", ""), "parked"),
                "why": why})

        if vendor and ref:
            where = [f"LIFNR = '{vendor}' ", f"AND XBLNR = '{ref}' "]
            if company_code:
                where.append(f"AND BUKRS = '{company_code}' ")
            for r in _read(sap, "RBKP", where, head):
                keep(r, "same vendor and reference")
        docs: set[tuple] = set()
        for k in gr_keys or []:
            year, doc, item = (k.split("/") + ["", "", ""])[:3]
            for r in _read(sap, "RSEG", [f"LFBNR = '{doc}' ", f"AND LFGJA = '{year}' ", f"AND LFPOS = '{item}' "],
                           ["BELNR", "GJAHR"]):
                docs.add((r["BELNR"], r["GJAHR"]))
        for doc, year in docs:
            for r in _read(sap, "RBKP", [f"BELNR = '{doc}' ", f"AND GJAHR = '{year}' "], head):
                if gross and abs(_num(r.get("RMWWR")) - gross) <= 1:
                    keep(r, "same goods receipt and amount")
    finally:
        sap.disconnect()
    out = list(found.values())
    logger.info("SAP duplicates of %s/%s (GRs %s, %s): %s", vendor, ref, gr_keys, gross, out)
    return out


def sap_block_message(docs: list[dict]) -> str:
    shown = "; ".join(f"{d['document']}/{d['year']} ({d['status']}, {d['why']})" for d in docs[:5])
    return (f"Duplicate invoice: SAP already has invoice document {shown}. It is not parked again. "
            "Check the document in MIR4; if it is wrong, reverse or delete it in SAP first.")
