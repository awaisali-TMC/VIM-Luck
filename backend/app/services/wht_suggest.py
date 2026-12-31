"""Which of the vendor's WHT codes fit this invoice — a suggestion, never applied by itself.

Client email 2026-11-27, point 3. A vendor's BP carries codes for goods AND services, filer AND
non-filer; only some fit one invoice. Until Lucky sends its own list, what a code is for is read from
its NAME (lucky_wht_codes). Rules agreed with the user:
- service = material group 999 or item category D (EKPO-PSTYP 9) on the billed PO items, else goods;
- filer = active for both Income Tax and Sales Tax on the ATL; not active for both = non-filer;
  one of each, or no answer from FBR = not decided here.
A code whose name does not settle it is "unsure" and left to the user, and so are two fitting codes of
the same kind with different names (VI 4.5% / FB 5.5%): FI knows which one is current.
"""
import re

SERVICE_MATERIAL_GROUP = "999"
YES, NO, UNSURE = "yes", "no", "unsure"


def is_service_item(material_group: str, item_category: str) -> bool:
    return ((material_group or "").strip().lstrip("0") == SERVICE_MATERIAL_GROUP
            or (item_category or "").strip().upper() in ("9", "D"))


def filer_status(income_tax: str | None, sales_tax: str | None) -> str | None:
    """"filer" / "nonfiler", or None = not decided."""
    states = {{"active": True, "inactive": False, "not_found": False}.get((s or "").strip().lower())
              for s in (income_tax, sales_tax)}
    return {True: "filer", False: "nonfiler"}.get(states.pop()) if len(states) == 1 else None


def code_traits(name: str) -> dict:
    """{tax: income|sales, supply: goods|service|None, filer: filer|nonfiler|None, party, general}
    from a WHT code's name. general = an ordinary goods / other-services code, not a special one."""
    n = (name or "").upper()
    sales = bool(re.search(r"\bV?STWH\b", n))
    if re.search(r"SERV|CONTRACT|\bRENT|COMMISSION|ADVER|TRANSPORT|TERMINAL|\bSRB\b|\bK?PRA|\bKPK\b", n):
        supply = "service"
    else:
        supply = "goods" if re.search(r"\bGOODS\b", n) else None
    if re.search(r"NON?[\s.-]*FILER|N\.\s*FILER|NON[\s-]*ACTI?V|IN-?ACTIVE", n):
        filer = "nonfiler"
    else:
        filer = "filer" if re.search(r"FILER|ACTIVE TAXPAYER|\(F$", n) else None
    individual = bool(re.search(r"\bAOP|\bIND\b|OTHER\s*THAN\s*COMP|NON-?COMP", n))
    company = bool(re.search(r"\bCOMP(ANY|ANIES)?\b", re.sub(r"OTHER\s*THAN\s*COMP\w*|NON-?COMP\w*", "", n)))
    party = None if individual == company else ("individual" if individual else "company")
    if re.search(r"-\s*PZ|PEZU|ADVANCE|NON-?RESID|DEALE?R|DISTR|MANUAL|EXEMPT", n):
        general = False
    elif sales:
        general = supply == "goods" and bool(re.search(r"STANDARD RATE|UNREG", n))
    else:
        general = supply == "goods" or (supply == "service" and bool(re.search(r"OTHE?R?\s*SERV", n)))
    return {"tax": "sales" if sales else "income", "supply": supply, "filer": filer, "party": party,
            "general": general, "unregistered": "UNREG" in n}


def _judge(t: dict, kind: str | None, income_tax, sales_tax, individual: bool) -> tuple[str, str]:
    label = {"goods": "goods", "service": "services"}
    if kind and t["supply"] and t["supply"] != kind:
        return NO, f"for {label[t['supply']]}, this invoice is {label[kind]}"
    if individual and t["party"] == "company":
        return NO, "for companies, the vendor is an individual (CNIC)"
    filer = filer_status(income_tax, sales_tax)
    if t["tax"] == "income" and t["filer"] and filer and t["filer"] != filer:
        return NO, "for non-filers, the vendor is a filer" if filer == "filer" else "for filers, the vendor is not a filer"
    if t["tax"] == "sales" and t["general"]:
        if (sales_tax or "").lower() == "active":
            return (NO, "for unregistered vendors, this one is active for sales tax") if t["unregistered"] else \
                (YES, "goods, vendor active for sales tax") if kind else (UNSURE, "goods or service is not known")
        if (sales_tax or "").lower() == "not_found" and kind:
            return (YES, "goods, vendor not registered for sales tax") if t["unregistered"] else \
                (NO, "for registered vendors, this one is not registered for sales tax")
        return UNSURE, "the vendor's sales tax status does not settle it"
    if not t["general"] or not t["supply"]:
        return UNSURE, "special code: its name does not say when it applies"
    if not kind:
        return UNSURE, "goods or service is not known"
    if t["tax"] == "income" and not t["filer"]:
        return UNSURE, "its name does not say filer or non-filer"
    if t["tax"] == "income" and not filer:
        return UNSURE, "the vendor is not clearly a filer or a non-filer"
    return YES, f"{label[kind]}, {'filer' if filer == 'filer' else 'non-filer'}"


def suggest(rows: list[dict], kind: str | None, income_tax: str | None = None, sales_tax: str | None = None,
            individual: bool = False) -> dict:
    """{wht_type: {fits: yes|no|unsure, why, pick_one: [types]}} for the vendor's subject WHT rows."""
    traits = {r["wht_type"]: code_traits(r.get("name") or "") for r in rows}
    out = {}
    for wtype, t in traits.items():
        fits, why = _judge(t, kind, income_tax, sales_tax, individual)
        out[wtype] = {"fits": fits, "why": why, "pick_one": []}
    for tax in ("income", "sales"):
        same = [w for w, t in traits.items() if t["tax"] == tax and out[w]["fits"] == YES]
        if len(same) > 1:                      # one tax is withheld once
            for w in same:
                out[w] = {"fits": UNSURE, "why": "only one of " + ", ".join(same) + " applies", "pick_one": same}
    return out


def read_item_kinds(po_number: str) -> dict[int, str]:
    """{PO item: "goods"|"service"} from EKPO (MATKL, PSTYP)."""
    from app.services.sap_po_service import _get_connector, _parse_delimited_rows
    sap = _get_connector()
    sap.connect()
    try:
        res = sap.call(
            "RFC_READ_TABLE", QUERY_TABLE="EKPO", DELIMITER="|", ROWCOUNT="500",
            input_tables={"OPTIONS": [{"TEXT": f"EBELN = '{(po_number or '').strip()}' "}],
                          "FIELDS": [{"FIELDNAME": f} for f in ("EBELP", "MATKL", "PSTYP")]},
            tables=["DATA", "FIELDS"],
            table_fields={"DATA": ["WA"], "FIELDS": ["FIELDNAME", "OFFSET", "LENGTH"]},
        )
        return {int(r["EBELP"]): "service" if is_service_item(r.get("MATKL"), r.get("PSTYP")) else "goods"
                for r in _parse_delimited_rows(res.get("DATA", []), res.get("FIELDS", [])) if (r.get("EBELP") or "").strip().isdigit()}
    finally:
        sap.disconnect()
