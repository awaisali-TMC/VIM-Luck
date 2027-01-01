"""Vendor Information card: the vendor's SAP master on the invoice page. Offline, fake SAP, own DB.

    py -3 backend/test_vendor_info.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
SCRATCH = os.path.join(tempfile.gettempdir(), "vendor_info_test.db")
if os.path.exists(SCRATCH):
    os.remove(SCRATCH)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{SCRATCH}"
os.environ["GEMINI_API_KEY"] = ""

from app.config import settings  # noqa: E402

settings.DEBUG = True
settings.SAP_MODE = "fake"
settings.SAP_ENABLED = True
settings.SAP_FAKE_DB_PATH = ""

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.models.internal_user import InternalUser  # noqa: E402
from app.security import get_current_internal_user, get_current_principal, Principal  # noqa: E402
from app.services import sap_entry  # noqa: E402
from app.services.vendor_info import due_date  # noqa: E402

_failures = []


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if extra is not None and not cond else ""))
    if not cond:
        _failures.append(label)


def invoice(client, n, ntn, name):
    return client.post("/api/invoices/save", json={
        "original_filename": "s.pdf", "stored_filepath": "demo/s", "mime_type": "application/pdf",
        "invoice_number": f"VI-{n}", "invoice_date": "2026-12-20", "currency": "PKR", "document_type": "invoice",
        "status": "validated", "source_type": "upload", "supplier_ntn": ntn, "supplier_name": name, "total_amount": 100,
        "line_items": [{"description": "Split AC", "quantity": 1, "unit_price": 100, "amount": 100}]}).json()["id"]


if __name__ == "__main__":
    main.app.dependency_overrides[get_current_principal] = lambda: Principal(kind="internal", id=1, role="admin")
    main.app.dependency_overrides[get_current_internal_user] = lambda: InternalUser(
        id=1, email="a@b.c", display_name="A", role="admin", is_active=1)
    with TestClient(main.app) as client:
        url = "/api/sap/invoices/{}/vendor-info".format
        a = invoice(client, 1, "0912345-6", "Haier")
        d = client.get(url(a)).json()
        expect("no PO yet: found by the NTN", d["found_as"] == "same NTN / CNIC" and d["vendor"]["number"] == "2000101", d)
        po = client.post("/api/sap/pos/4500009001/sync").json()["po_id"]
        client.post(f"/api/po-matching/invoices/{a}/match", json={"po_id": po})
        r = client.get(url(a))
        d = r.json()
        v = d["vendor"]
        expect("matched: the PO's vendor, active", d["found_as"] == "vendor on the matched PO" and v["state"] == "active"
               and v["account_group"] == "ZLOC" and v["created"] == "2019-07-15", d)
        expect("contact", v["phone"] and v["mobile"] and v["email"] == "accounts@vendor.example" and "Lahore" in v["address"], v)
        expect("bank with name, IBAN and holder", v["banks"] == [{
            "name": "Demo Bank Limited", "holder": "Haier Pakistan (Pvt) Ltd", "account": "0000123456789",
            "iban": "PK00DEMO0000000123456789"}], v["banks"])
        expect("terms, reconciliation account, WHT types", v["terms"]["net_days"] == 30
               and v["reconciliation_account"] == "2100010" and "VG" in "".join(v["wht_types"]), v)
        expect("due date from the invoice date", d["due"] == {"date": "2027-01-19", "days": 30, "from": "invoice date"}, d["due"])
        expect("nothing unread", v["problems"] == [], v["problems"])

        real = sap_entry._read

        def refuse(sap, table, *args, **kw):
            if table in ("LFBK", "ADR6"):
                raise RuntimeError("NOT_AUTHORIZED")
            return real(sap, table, *args, **kw)
        sap_entry._read = refuse
        try:
            v = client.get(url(a)).json()["vendor"]
            expect("refused tables: named, the rest still shown", v["banks"] == [] and v["phone"]
                   and "LFBK" in v["problems"][0] and "ADR6" in v["problems"][0], v)
        finally:
            sap_entry._read = real
        print("OPEN ITEMS")
        r = client.get(f"/api/sap/invoices/{a}/vendor-open-items")
        o = r.json()
        by = {x["document"]: x for x in o.get("items", [])}
        expect("bills, credit note and advance; a noted item is left out",
               sorted(by) == ["1500000009", "1700000003", "5100000011", "5100000012"], r.text[:300])
        expect("owed is positive, a debit negative", by["5100000011"]["amount"] == 850000 and by["1700000003"]["amount"] == -50000)
        expect("due date: base date + net days (the last term filled in)", by["5100000011"]["due_date"] == "2026-02-07"
               and by["5100000012"]["due_date"] == "2099-02-15", by)
        expect("a credit note is due at once and never overdue", by["1700000003"]["due_date"] == "2026-02-20"
               and by["1700000003"]["overdue_days"] == 0)
        expect("totals: advance apart, overdue only past due bills", o["total"] == 2000000 and o["overdue"] == 850000
               and o["special_total"] == -300000 and o["truncated"] is False, o)

        def no_bsik(sap, table, *args, **kw):
            if table == "BSIK":
                raise RuntimeError("NOT_AUTHORIZED")
            return real(sap, table, *args, **kw)
        sap_entry._read = no_bsik
        try:
            r = client.get(f"/api/sap/invoices/{a}/vendor-open-items")
            expect("no access: names the table to ask for", r.status_code == 502 and "BSIK" in r.json()["detail"]
                   and "TMC_VIM" in r.json()["detail"], r.text)
        finally:
            sap_entry._read = real
        b = invoice(client, 2, "9999999-9", "Nobody Knows This Vendor")
        expect("unknown vendor: said in words", client.get(url(b)).json()["vendor"] is None
               and "No vendor in SAP" in client.get(url(b)).json()["message"])
        expect("...and no open items either", client.get(f"/api/sap/invoices/{b}/vendor-open-items").status_code == 409)
        blocked = invoice(client, 3, "7788990-3", "Sindh Chemical Traders")
        expect("a blocked vendor says so", client.get(url(blocked)).json()["vendor"]["state"] == "blocked")
        expect("the baseline date wins over the invoice date", due_date(45, "2026-11-28", "2026-11-01")["date"] == "2027-01-12")
        expect("no terms, no due date", due_date(None, "2026-11-28", None) is None)
    print(f"RESULT: {len(_failures)} FAILED -> {_failures}" if _failures else "RESULT: ALL VENDOR INFO TESTS PASSED")
    sys.exit(1 if _failures else 0)
