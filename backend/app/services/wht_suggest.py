"""Which of the vendor's WHT codes fit this invoice — a suggestion, never applied by itself.

Client email 2026-11-27, point 3. A vendor's BP carries codes for goods AND services, filer AND
non-filer; only some fit one invoice. Until Lucky sends its own list, what a code is for is read from
its NAME (lucky_wht_codes). Rules agreed with the user:
- service = material group 999 or item category D (EKPO-PSTYP 9) on the billed PO items, else goods;
- filer = active for Income Tax on the ATL, not active = non-filer, which has the higher (double) rate; no answer
  from FBR = not decided here. A goods vendor not active for Sales Tax is not parked at all (sales_tax_check).
- goods: a company 5%, an individual or AOP 5.5% (both from the client, 2027-01-01). Which one the vendor is comes
  from FBR's taxpayer profile, or from its tax ID being a CNIC.
A code whose name does not settle it is "unsure" and left to the user, and so are two fitting codes of
the same kind with different names.
- an income tax code at a rate Section 153 no longer has (VI 4.5%, now 5.5%) does not fit when the vendor
  also has a code of that kind at the current rate; alone it is left to the user, never dropped.
- the standard sales tax code (V1, 20% of sales tax) is left to the user: the vendor is active and has V1, yet
  SAP's own document 5100001441 withholds only FB. Until FI says when V1 applies.
"""
import re
from datetime import date

SERVICE_MATERIAL_GROUP = "999"
YES, NO, UNSURE = "yes", "no", "unsure"


# Section 153 rates, tax year 2026-27: the ICMA rate card the user supplied on 2026-12-31 (not confirmed by
# Lucky's FI; Lucky's own codes FA/FB/FC/FD, FR/FS/FT/FU, GB/GC, GD/GE carry exactly these). Off the ATL = double.
# Replace every July: outside the tax year no code is called old.
RATES_FROM, RATES_TO = date(2026, 7, 1), date(2027, 6, 30)
RATES_153 = {"goods": {"company": 5.0, "individual": 5.5}, "contract": {"company": 7.5, "individual": 8.0},
             "specified services": {"specified": 7.0, "IT": 4.0}, "other services": {"any": 14.0}}


def is_service_item(material_group: str, item_category: str) -> bool:
    return ((material_group or "").strip().lstrip("0") == SERVICE_MATERIAL_GROUP
            or (item_category or "").strip().upper() in ("9", "D"))


def filer_status(income_tax: str | None) -> str | None:
    """"filer" / "nonfiler", or None = not decided."""
    return {"active": "filer", "inactive": "nonfiler", "not_found": "nonfiler"}.get((income_tax or "").strip().lower())


def vendor_party(category: str | None, tax_id: str | None = None) -> str | None:
    """"company" / "individual" (an AOP too: Lucky's codes say "AOP/ind."), or None = not known.
    category = FBR's taxpayer profile ("Pakistani Male", "Company", ...)."""
    if len(re.sub(r"\D", "", tax_id or "")) == 13:
        return "individual"                    # a CNIC
    c = (category or "").upper()
    if re.search(r"\bAOP\b|ASSOCIATION|PARTNERSHIP|\bFIRM\b|\b(?:FE)?MALE\b|INDIVIDUAL", c):
        return "individual"
    return "company" if re.search(r"\bCOMPAN|\bCORPORAT|\bLIMITED\b", c) else None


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


def rate_family(name: str, t: dict) -> str | None:
    """Which RATES_153 row an income tax code belongs to; None = the card is not applied to it."""
    n = (name or "").upper()
    if t["tax"] != "income" or re.search(r"-\s*PZ|PEZU|ADVANCE|NON-?RESID|DEALE?R|DISTR|MANUAL|EXEMPT", n):
        return None
    if "CONTRACT" in n:
        return "contract"
    if "SPECIFIED" in n:
        return "specified services"
    if t["general"]:
        return {"goods": "goods", "service": "other services"}.get(t["supply"])
    return None


def old_rate(name: str, t: dict, rate: float | None, today: date | None = None) -> str | None:
    """Why the code's rate is not a current Section 153 rate, or None (current, or not known)."""
    family = rate_family(name, t)
    if not family or not rate or not RATES_FROM <= (today or date.today()) <= RATES_TO:
        return None
    rates = RATES_153[family]
    rates = [rates[t["party"]]] if t["party"] in rates else list(rates.values())
    factors = {"filer": (1,), "nonfiler": (2,)}.get(t["filer"], (1, 2))
    now = sorted({r * f for r in rates for f in factors})
    if any(abs(rate - r) < 0.001 for r in now):
        return None
    return f"old rate {rate:g}%, Section 153 now has {' or '.join(f'{r:g}%' for r in now)}"


def _judge(t: dict, kind: str | None, income_tax, sales_tax, party: str | None) -> tuple[str, str]:
    label = {"goods": "goods", "service": "services"}
    if kind and t["supply"] and t["supply"] != kind:
        return NO, f"for {label[t['supply']]}, this invoice is {label[kind]}"
    if party and t["party"] and t["party"] != party:
        return NO, ("for companies, the vendor is an individual / AOP" if party == "individual" else
                    "for individuals / AOPs, the vendor is a company")
    filer = filer_status(income_tax)
    if t["tax"] == "income" and t["filer"] and filer and t["filer"] != filer:
        return NO, "for non-filers, the vendor is a filer" if filer == "filer" else "for filers, the vendor is not a filer"
    if t["tax"] == "sales" and t["general"]:
        if (sales_tax or "").lower() == "active":
            return (NO, "for unregistered vendors, this one is active for sales tax") if t["unregistered"] else \
                (UNSURE, "not always deducted for a vendor active for sales tax; ask FI")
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
    who = f"{party}, " if party and t["party"] else ""
    return YES, f"{label[kind]}, {who}{'filer' if filer == 'filer' else 'not active for income tax: higher rate'}"


def suggest(rows: list[dict], kind: str | None, income_tax: str | None = None, sales_tax: str | None = None,
            party: str | None = None, today: date | None = None) -> dict:
    """{wht_type: {fits: yes|no|unsure, why, pick_one: [types]}} for the vendor's subject WHT rows."""
    traits = {r["wht_type"]: code_traits(r.get("name") or "") for r in rows}
    out = {}
    for wtype, t in traits.items():
        fits, why = _judge(t, kind, income_tax, sales_tax, party)
        out[wtype] = {"fits": fits, "why": why, "pick_one": []}
    old = {r["wht_type"]: old_rate(r.get("name") or "", traits[r["wht_type"]], r.get("rate"), today) for r in rows}
    family = {r["wht_type"]: rate_family(r.get("name") or "", traits[r["wht_type"]]) for r in rows}
    possible = [w for w in out if out[w]["fits"] != NO]
    for w in possible:
        if old[w]:
            current = [o for o in possible if family[o] == family[w] and not old[o]]
            out[w] = ({"fits": NO, "why": old[w], "pick_one": []} if current else
                      {"fits": UNSURE, "why": old[w] + "; the vendor has no code at that rate, ask FI", "pick_one": []})
    for tax in ("income", "sales"):
        same = [w for w, t in traits.items() if t["tax"] == tax and out[w]["fits"] == YES]
        if len(same) > 1:                      # one tax is withheld once
            for w in same:
                out[w] = {"fits": UNSURE, "why": "only one of " + ", ".join(same) + " applies", "pick_one": same}
    return out


def missing_code(rows: list[dict], fits: dict, kind: str | None, income_tax: str | None, party: str | None,
                 today: date | None = None) -> str | None:
    """Goods, and the vendor's BP has no income tax code for it (a filer code only, and it is no longer active):
    saying "none applies" would then be wrong. None = there is one, or the case is not known."""
    filer = filer_status(income_tax)
    if kind != "goods" or not filer or not rows:
        return None
    if any(fits[r["wht_type"]]["fits"] != NO and code_traits(r.get("name") or "")["tax"] == "income"
           and code_traits(r.get("name") or "")["supply"] == "goods" for r in rows):
        return None
    who = {"company": "a company", "individual": "an individual / AOP"}.get(party, "the vendor")
    rate = ""
    if RATES_FROM <= (today or date.today()) <= RATES_TO and party:
        rate = f" ({RATES_153['goods'][party] * (1 if filer == 'filer' else 2):g}%)"
    state = "active" if filer == "filer" else "not active"
    return (f"Goods from {who}, {state} for income tax: the vendor's BP in SAP has no withholding tax code for "
            f"this{rate}. Ask FI to add it before parking.")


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
