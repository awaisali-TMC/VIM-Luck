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
        rows = attempt(sap, "DFKKBPTAXNUM", [f"PARTNER = '{key}'"], bp) if len(bp) == 3 else None
        if rows is not None:
            print("    BP tax numbers (if the partner has the vendor's number): "
                  + (", ".join(f"{r['TAXTYPE']} = {r['TAXNUM']}" for r in rows) or "none"))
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
    want = ["SAP_OBJECT", "AR_OBJECT", "ARCHIV_ID", "CONNECTION", "AR_STATUS"]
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
