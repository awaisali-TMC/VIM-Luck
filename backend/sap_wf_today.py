"""Today's SAP approval workflows (ZMIR7_WF_LOG) and whether each one's document exists. Read-only.

"Check in SAP" (mode "simulate") posts with BKTXT = VALIDATE and rolls back; ABAP must skip
the workflow event for it. If it did not, the log has a row whose document is not in RBKP
(the rollback took it away). Run after pressing Check in SAP:

    python3 backend/sap_wf_today.py              # today
    python3 backend/sap_wf_today.py 20261231     # since that date

Run with any python3 on the LAN box: it restarts itself with backend/.venv and the SAP SDK path.
Nothing is written to SAP.
"""
import os
import sys
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _own_environment():
    """Linux: use backend/.venv and put the NW RFC SDK on LD_LIBRARY_PATH, as start-lan.sh does."""
    if os.name != "posix" or os.environ.get("SAP_WF_TODAY_ENV"):
        return
    env = {**os.environ, "SAP_WF_TODAY_ENV": "1"}
    sdk = HERE / "nwrfcsdk-linux"
    if sdk.is_dir():
        env["SAPNWRFC_HOME"] = str(sdk)
        env["LD_LIBRARY_PATH"] = ":".join(p for p in (str(sdk / "lib"), env.get("LD_LIBRARY_PATH")) if p)
    venv = HERE / ".venv" / "bin" / "python"
    python = str(venv) if venv.exists() else sys.executable
    os.execve(python, [python, str(HERE / "sap_wf_today.py"), *sys.argv[1:]], env)


def read_table(sap, table, where, fields):
    from app.services.sap_po_service import _parse_delimited_rows
    res = sap.call(
        "RFC_READ_TABLE", QUERY_TABLE=table, DELIMITER="|", ROWCOUNT="500",
        input_tables={"OPTIONS": [{"TEXT": w} for w in where], "FIELDS": [{"FIELDNAME": f} for f in fields]},
        tables=["DATA", "FIELDS"],
        table_fields={"DATA": ["WA"], "FIELDS": ["FIELDNAME", "OFFSET", "LENGTH"]},
    )
    return [{k: str(v or "").strip() for k, v in r.items()}
            for r in _parse_delimited_rows(res.get("DATA", []), res.get("FIELDS", []))]


def report(sap, since: str) -> list[dict]:
    """Rows logged since a date (YYYYMMDD), newest first; "reference" is None when RBKP has no such document."""
    from app.config import settings
    from app.services.sap_workflow import WF_LOG_TABLE
    rows = read_table(sap, settings.SAP_WF_LOG_TABLE or WF_LOG_TABLE, [f"ERDAT >= '{since}'"],
                      ["OBJKEY", "ITEM", "WF_STATUS", "BELNR", "ERDAT", "ERZET"])
    seen: dict = {}
    for r in rows:
        key = r["OBJKEY"]
        doc, year = key[4:14], key[14:18]          # company code(4) + document(10) + year(4)
        if key not in seen:
            head = read_table(sap, "RBKP", [f"BELNR = '{doc}' ", f"AND GJAHR = '{year}' "], ["XBLNR", "RBSTAT"])
            seen[key] = head[0]["XBLNR"] if head else None
        r["document"], r["reference"] = f"{doc}/{year}", seen[key]
    return sorted(rows, key=lambda r: (r["ERDAT"], r["ERZET"], r["ITEM"]), reverse=True)


def main():
    since = sys.argv[1].replace("-", "") if len(sys.argv) > 1 else date.today().strftime("%Y%m%d")
    try:
        datetime.strptime(since, "%Y%m%d")
    except ValueError:
        sys.exit("Date must be YYYYMMDD, for example 20261231")
    sys.path.insert(0, str(HERE))
    from app.services.sap_connector import SAPConnector
    sap = SAPConnector()
    sap.connect()
    try:
        rows = report(sap, since)
    finally:
        sap.disconnect()
    print(f"\nSAP workflows logged since {since}:\n")
    if not rows:
        print("  none\n\nRESULT: OK - no workflow was started.")
        return
    print(f"  {'DATE':<9} {'TIME':<7} {'STATUS':<7} {'DOCUMENT':<16} INVOICE")
    for r in rows:
        print(f"  {r['ERDAT']:<9} {r['ERZET']:<7} {r['WF_STATUS']:<7} {r['document']:<16} "
              f"{'NOT IN SAP  <---' if r['reference'] is None else r['reference']}")
    ghosts = {r["document"] for r in rows if r["reference"] is None}
    if ghosts:
        print(f"\nRESULT: CHECK - {len(ghosts)} workflow(s) without an invoice document: {', '.join(sorted(ghosts))}."
              "\nIf the time is when Check in SAP was pressed, set SAP_SIMULATE_ENABLED=false and tell ABAP.")
    else:
        print("\nRESULT: OK - every workflow belongs to a real invoice document.")


if __name__ == "__main__":
    _own_environment()
    main()
