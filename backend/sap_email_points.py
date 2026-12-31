"""Answers for the client's points 1 and 5 that SAP itself can give. Read-only.

    python3 backend/sap_email_points.py 53001052 53000457      # vendor numbers to look at

Point 1: in which field Lucky keeps a vendor's NTN (LFA1 STCD1..5 / STCEG, or the business
partner's DFKKBPTAXNUM, which VIM does not read yet), for the given vendors and as a count
over a sample of vendors (values are not printed for the sample).
Point 5: whether a scan can be attached from outside: which function modules are remote-enabled
(TFDIR-FMODE = R) and whether document types are linked to BUS2081 (invoice) / BUS2012 (PO).
Each table is read on its own; one that TMC_VIM may not read is reported and skipped.
Run it like sap_wf_today.py: any python3 on the LAN box. Nothing is written to SAP.
"""
import sys
from pathlib import Path

from sap_wf_today import _own_environment, read_table

FUNCTIONS = {
    "ARCHIVOBJECT_CREATE_TABLE": "stores a file in the content server",
    "ARCHIV_CONNECTION_INSERT": "links the stored file to the document",
    "BDS_BUSINESSDOCUMENT_CREA_TAB": "BDS: store and link in one call",
    "BAPI_DOCUMENT_CREATE2": "DMS document",
    "SO_FOLDER_ROOT_ID_GET": "attachment list (GOS): the folder",
    "SO_DOCUMENT_INSERT_API1": "attachment list (GOS): the file",
    "BINARY_RELATION_CREATE_COMMIT": "attachment list (GOS): the link",
}


def attempt(sap, table, where, fields):
    """Rows, or None when the table can't be read (said on screen)."""
    try:
        return read_table(sap, table, where, fields)
    except Exception as exc:  # noqa: BLE001
        text = " ".join(str(exc).split())
        print(f"  {table}: NOT READABLE - {text[:140]}")
        return None


def columns(sap, table, wanted):
    """The wanted fields this system's table has (an unknown field makes the read fail)."""
    rows = attempt(sap, "DD03L", [f"TABNAME = '{table}' ", "AND AS4LOCAL = 'A'"], ["FIELDNAME"])
    have = {r["FIELDNAME"] for r in rows or []}
    return [f for f in wanted if f in have]


def digit_fields(sap, table, where):
    """{field: value} of every text column holding 7 digits or more (an NTN has 7-8, a CNIC 13)."""
    cols = attempt(sap, "DD03L", [f"TABNAME = '{table}' ", "AND AS4LOCAL = 'A'"], ["FIELDNAME", "DATATYPE", "LENG"]) or []
    names, chunks, width = [], [], 0
    for c in cols:
        size = int(c["LENG"] or 0)
        if c["DATATYPE"] not in ("CHAR", "NUMC") or size < 7 or not c["FIELDNAME"][:1].isalpha():
            continue
        if names and width + size > 400:         # RFC_READ_TABLE returns 512 characters per row
            chunks.append(names)
            names, width = [], 0
        names.append(c["FIELDNAME"])
        width += size + 1
    out = {}
    for fields in chunks + ([names] if names else []):
        for r in attempt(sap, table, where, fields) or []:
            out.update({f: v for f, v in r.items() if sum(ch.isdigit() for ch in v) >= 7})
    return out


def business_partner(sap, vendor):
    """The BP number of a vendor (CVI_VEND_LINK -> BUT000); it can differ from the vendor number."""
    link = attempt(sap, "CVI_VEND_LINK", [f"VENDOR = '{vendor}'"], ["PARTNER_GUID"])
    guid = link[0]["PARTNER_GUID"] if link else ""
    rows = attempt(sap, "BUT000", [f"PARTNER_GUID = '{guid}'"], ["PARTNER"]) if guid else None
    return rows[0]["PARTNER"] if rows else ""


def point1(sap, vendors):
    print("\n=== POINT 1: where is the vendor's NTN? ===")
    tax = columns(sap, "LFA1", ["STCD1", "STCD2", "STCD3", "STCD4", "STCD5", "STCEG"])
    bp = columns(sap, "DFKKBPTAXNUM", ["PARTNER", "TAXTYPE", "TAXNUM"])
    if len(bp) < 3:
        print("  DFKKBPTAXNUM: its columns were not found, so BP tax numbers are not checked")
    for v in vendors:
        key = v.zfill(10) if v.isdigit() else v
        print(f"\n  Vendor {v}")
        for r in (attempt(sap, "LFA1", [f"LIFNR = '{key}'"], tax) or []) if tax else []:
            for f in tax:
                print(f"    LFA1-{f:<6} {r[f] or '(empty)'}")
        partner = business_partner(sap, key)
        print(f"    Business partner: {partner or 'not found, using the vendor number'}")
        rows = attempt(sap, "DFKKBPTAXNUM", [f"PARTNER = '{partner or key}'"], bp) if len(bp) == 3 else None
        if rows is not None:
            print("    BP tax numbers: " + (", ".join(f"{r['TAXTYPE']} = {r['TAXNUM']}" for r in rows) or "none"))
        rows = attempt(sap, "BUT0ID", [f"PARTNER = '{partner or key}'"], ["TYPE", "IDNUMBER"])
        if rows is not None:
            print("    BP identification numbers (BUT0ID): " + (", ".join(f"{r['TYPE']} = {r['IDNUMBER']}" for r in rows) or "none"))
        for table in ("LFA1", "LFB1"):
            found = {f: x for f, x in digit_fields(sap, table, [f"LIFNR = '{key}'"]).items() if f != "LIFNR"}
            print(f"    Other {table} fields with 7+ digits: " + (", ".join(f"{f} = {x}" for f, x in found.items()) or "none"))
    if len(bp) == 3:
        any_bp = attempt(sap, "DFKKBPTAXNUM", [], bp)
        if any_bp is not None:
            types = {}
            for r in any_bp:
                types[r["TAXTYPE"]] = types.get(r["TAXTYPE"], 0) + 1
            print(f"\n  DFKKBPTAXNUM as a whole (first 500 rows), rows per tax type: {types or 'the table is EMPTY'}")
    sample = attempt(sap, "LFA1", ["LAND1 = 'PK'"], tax) if tax else None
    if sample:
        print(f"\n  Sample of {len(sample)} Pakistani vendors, how many have the field filled:")
        for f in tax:
            filled = [r[f] for r in sample if r[f]]
            sizes = [len("".join(c for c in x if c.isdigit())) for x in filled]
            print(f"    LFA1-{f:<6} {len(filled):>4}   NTN-like (7-8 digits): {sum(s in (7, 8) for s in sizes):>4}"
                  f"   CNIC / STRN-like (13): {sum(s == 13 for s in sizes):>4}")


def point5(sap):
    print("\n=== POINT 5: can VIM attach the scan? ===\n")
    for name, what in FUNCTIONS.items():
        rows = attempt(sap, "TFDIR", [f"FUNCNAME = '{name}'"], ["FUNCNAME", "FMODE"])
        if rows is None:
            break
        state = "not on this system" if not rows else \
            "REMOTE-ENABLED" if rows[0]["FMODE"] == "R" else "not remote-enabled (needs an ABAP wrapper)"
        print(f"  {name:<30} {state:<44} {what}")
    for name in ("SO_FOLDER_ROOT_ID_GET", "SO_DOCUMENT_INSERT_API1", "BINARY_RELATION_CREATE_COMMIT"):
        rows = attempt(sap, "FUPARAREF", [f"FUNCNAME = '{name}' ", "AND R3STATE = 'A'"], ["PARAMETER", "PARAMTYPE", "STRUCTURE"])
        if rows:
            print(f"\n  {name}: " + ", ".join(f"{r['PARAMTYPE']}:{r['PARAMETER']}({r['STRUCTURE']})" for r in rows))
    # Without the column CONNECTION: it is a reserved word and SAP refuses the read.
    want = ["SAP_OBJECT", "AR_OBJECT", "ARCHIV_ID", "AR_STATUS"]
    cols = columns(sap, "TOAOM", want)
    for obj, what in (("BUS2081", "invoice, MIR4"), ("BUS2012", "PO, ME23N")):
        rows = attempt(sap, "TOAOM", [f"SAP_OBJECT = '{obj}'"], cols) if "SAP_OBJECT" in cols else None
        if rows is not None:
            print(f"\n  Document types linked to {obj} ({what}), OAC3:")
            for r in rows:
                print("    " + "  ".join(f"{k}={r[k] or '-'}" for k in cols if k != "SAP_OBJECT"))
            if not rows:
                print("    none - Basis has to set one up")


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from app.services.sap_connector import SAPConnector
    sap = SAPConnector()
    sap.connect()
    try:
        point1(sap, sys.argv[1:])
        point5(sap)
    finally:
        sap.disconnect()
    print("\nSend this whole screen back.")


if __name__ == "__main__":
    _own_environment()
    main()
