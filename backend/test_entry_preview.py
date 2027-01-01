"""Entry preview before parking (client email 2026-11-27, point 4): mode "preview" of
POST /api/sap/invoices/{id}/post runs the park's checks and returns the entry VIM
would send, without calling SAP's invoice BAPIs. Offline, fake SAP, own DB.

    py -3 backend/test_entry_preview.py
"""
import os
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(__file__))
SCRATCH = os.path.join(tempfile.gettempdir(), "entry_preview_test.db")
if os.path.exists(SCRATCH):
    os.remove(SCRATCH)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{SCRATCH}"
os.environ["DEBUG"] = "true"
os.environ["SAP_MODE"] = "fake"
os.environ["GEMINI_API_KEY"] = ""

from app.config import settings  # noqa: E402

settings.DEBUG = True
settings.SAP_MODE = "fake"
settings.WHT_CHOICE_REQUIRED = False      # has its own test (test_sap_workflow.py)
settings.SAP_ENABLED = True
settings.SAP_FAKE_DB_PATH = ""
settings.SAP_WORKFLOW_ENABLED = False

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.models.internal_user import InternalUser  # noqa: E402
from app.security import get_current_principal, get_current_internal_user, Principal  # noqa: E402
from app.services import sap_connector_fake as fake  # noqa: E402

_failures = []
_po_ids = {}
_calls = []
_real = fake.SAPConnectorFake.call


def _spy(self, name, **kw):
    _calls.append(name)
    return _real(self, name, **kw)


fake.SAPConnectorFake.call = _spy


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if (extra is not None and not cond) else ""))
    if not cond:
        _failures.append(label)


def invoice(client, po, lines, tax=0, ntn="0912345-6"):
    net = sum(li["amount"] for li in lines)
    r = client.post("/api/invoices/save", json={
        "original_filename": "p.pdf", "stored_filepath": "demo/p", "mime_type": "application/pdf",
        "invoice_number": f"PV-{uuid.uuid4().hex[:8].upper()}", "invoice_date": "2026-03-12", "currency": "PKR",
        "document_type": "invoice", "status": "validated", "source_type": "upload", "po_reference": po,
        "supplier_ntn": ntn, "subtotal_amount": net, "tax_amount": tax, "total_amount": net + tax,
        "line_items": lines})
    i = r.json()["id"]
    if po not in _po_ids:
        _po_ids[po] = client.post(f"/api/sap/pos/{po}/sync").json().get("po_id")
    po_id = _po_ids[po]
    client.post(f"/api/po-matching/invoices/{i}/match", json={"po_id": po_id})
    return i


def preview(client, i):
    _calls.clear()
    return client.post(f"/api/sap/invoices/{i}/post", json={"mode": "preview", "tax_code": "2I", "layout": "goods",
                                                           "posting_date": "20260312"})


def run(client):
    print("\nGOODS INVOICE, 18% TAX")
    i = invoice(client, "4500009001", [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 20, "unit": "ST",
                                        "unit_price": 185000, "amount": 3700000}], tax=666000)
    client.put(f"/api/invoices/{i}", json={"sap_tax_code": "2I"})
    r = preview(client, i)
    e = r.json().get("preview") or {}
    expect(f"preview -> 200 (got {r.status_code})", r.status_code == 200, r.text[:200])
    expect("SAP's invoice BAPIs are not called", not any(n.startswith("BAPI_INCOMINGINVOICE") for n in _calls), _calls)
    lines = [(x["side"], x["account"], x["amount"]) for x in e.get("lines", [])]
    expect("vendor credited with the gross; a line per GR on GR/IR; input tax 2I", lines == [
        ("credit", "Vendor 2000101", 4366000.0), ("debit", "GR/IR clearing", 2220000.0),
        ("debit", "GR/IR clearing", 1480000.0), ("debit", "Input tax 2I", 666000.0)], lines)
    expect("GL accounts: vendor, GR/IR from the receipt's own entry, input tax, with names",
           [(x["gl_account"], x["gl_name"]) for x in e["lines"]] == [
               ("2100010", "Trade Creditors - Local"), ("1911000", "GR/IR Clearing"), ("1911000", "GR/IR Clearing"),
               ("1540100", "Input Sales Tax")] and e["gl_problems"] == [], (e["lines"], e.get("gl_problems")))
    import app.services.sap_entry as se
    real = se._read

    def refused(sap, table, *a, **k):
        if table == "T030K":
            raise RuntimeError("NOT_AUTHORIZED")
        return real(sap, table, *a, **k)
    se._read = refused
    try:
        x = preview(client, i).json()["preview"]
        expect("T030K refused: the tax account is empty and says so, the rest stays",
               x["lines"][-1]["gl_account"] == "" and x["lines"][1]["gl_account"] == "1911000"
               and any("T030K" in p for p in x["gl_problems"]), x)
    finally:
        se._read = real
    expect("balanced", e.get("balanced") is True and e.get("debit") == e.get("credit") == 4366000.0, e)
    expect("each line names its PO and GR", "GR 5000009001" in e["lines"][1]["text"], e["lines"][1])
    expect("stock items: says there is no account assignment", "GR/IR" in (e.get("assignment_note") or ""), e)
    expect("WHT not chosen: said so, nothing deducted", e["withholding_tax"] == []
           and "Not chosen" in (e.get("withholding_tax_note") or "") and e["vendor_net_of_wht"] is None, e)
    all_types = {"items": [{"wht_type": t, "wht_code": t} for t in ("VG", "VN", "K1")]}
    client.put(f"/api/invoices/{i}/wht", json=all_types)
    e = preview(client, i).json()["preview"]
    expect("the WHT estimate of the chosen types", sorted(w["wht_type"] for w in e["withholding_tax"]) == ["K1", "VG", "VN"]
           and e["vendor_net_of_wht"] == round(4366000 - e["withholding_tax_total"], 2), e["withholding_tax"])
    est = {w["wht_type"]: w["estimate"] for w in e["withholding_tax"]}
    expect("WHT on the gross (VG 4%) and on the invoice's sales tax (K1 80%)",
           est["VG"] == 174640.0 and est["K1"] == 532800.0, est)

    # Calculate Tax: the invoice prints less tax than its code's 18%.
    c = invoice(client, "4500009001", [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 20, "unit": "ST",
                                        "unit_price": 185000, "amount": 3700000}], tax=300000)
    client.put(f"/api/invoices/{c}", json={"sap_tax_code": "2I", "sap_calc_tax": True})
    client.put(f"/api/invoices/{c}/wht", json=all_types)
    est = {w["wht_type"]: w["estimate"] for w in (preview(client, c).json().get("preview") or {}).get("withholding_tax", [])}
    expect("Calculate Tax: sales-tax WHT is on SAP's 666,000, not the printed 300,000", est.get("K1") == 532800.0, est)
    card = client.get(f"/api/sap/invoices/{c}/wht").json()
    expect("...and the WHT card says the same", card["sales_tax"] == 666000.0
           and {w["wht_type"]: w["estimate"] for w in card["vendor_wht"]}["K1"] == 532800.0, card)
    client.delete(f"/api/invoices/{c}")

    d = client.get(f"/api/invoices/{i}").json()
    expect("nothing changed on the invoice", d["status"] == "validated" and not d.get("sap_document_number"), d["status"])

    print("\nSERVICE INVOICE: GL ACCOUNT AND COST CENTER FROM THE PO")
    s = invoice(client, "4700009001", [{"description": "Annual Office Cleaning Contract", "quantity": 1, "unit": "AU",
                                        "unit_price": 360000, "amount": 360000}], ntn="1234567-8")
    client.put(f"/api/invoices/{s}", json={"sap_tax_code": "I1"})
    r = preview(client, s)
    e = r.json().get("preview") or {}
    svc = (e.get("lines") or [{}, {}])[1]
    expect("GL 4100100, cost center 110100, the entry sheet", svc.get("gl_account") == "4100100"
           and svc.get("cost_center") == "110100" and "SES 1000009001" in svc.get("text", ""), svc)

    print("\nTHE PARK'S CHECKS STILL APPLY")
    dup = invoice(client, "4500009001", [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 20, "unit": "ST",
                                          "unit_price": 185000, "amount": 3700000}], tax=666000)
    client.put(f"/api/invoices/{dup}", json={"invoice_number": client.get(f"/api/invoices/{i}").json()["invoice_number"]})
    r = preview(client, dup)
    expect(f"a duplicate gets no preview, it gets the reason (got {r.status_code})", r.status_code == 409, r.text[:150])
    bad = invoice(client, "4500009001", [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 20, "unit": "ST",
                                          "unit_price": 185000, "amount": 3700000}], ntn="7777777-7")
    r = preview(client, bad)
    expect(f"an NTN mismatch: the reason (got {r.status_code})", r.status_code == 422 and "NTN" in r.text, r.text[:150])
    expect("...but a preview does not move the invoice to Exception",
           client.get(f"/api/invoices/{bad}").json()["status"] == "validated")


def run_simulate(client):
    print("\nCHECK IN SAP (posting BAPI with BKTXT = VALIDATE, rolled back)")
    i = invoice(client, "4500009001", [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 20, "unit": "ST",
                                        "unit_price": 185000, "amount": 3700000}], tax=666000)
    client.put(f"/api/invoices/{i}", json={"sap_tax_code": "2I"})

    def sim():
        _calls.clear()
        return client.post(f"/api/sap/invoices/{i}/post", json={"mode": "simulate", "tax_code": "2I", "layout": "goods",
                                                               "posting_date": "20260312"})
    settings.SAP_SIMULATE_ENABLED = False
    r = sim()
    expect(f"off until ABAP's VALIDATE check is live -> 409 (got {r.status_code})",
           r.status_code == 409 and "VALIDATE" in r.text and "BAPI_INCOMINGINVOICE_CREATE1" not in _calls, r.text[:150])
    expect("the preview says the check is not available", preview(client, i).json()["sap_check_available"] is False)
    settings.SAP_SIMULATE_ENABLED = True
    try:
        expect("...and that it is once switched on", preview(client, i).json()["sap_check_available"] is True)
        before = fake._store().execute("SELECT count(*) AS n FROM RBKP").fetchone()["n"]
        r = sim()
        expect(f"SAP's answer (got {r.status_code})", r.status_code == 200 and r.json()["ok"] is True, r.text[:200])
        expect("the posting BAPI ran, then was rolled back",
               "BAPI_INCOMINGINVOICE_CREATE1" in _calls and "BAPI_TRANSACTION_ROLLBACK" in _calls
               and "BAPI_TRANSACTION_COMMIT" not in _calls, _calls)
        expect("nothing is left in SAP", fake._store().execute("SELECT count(*) AS n FROM RBKP").fetchone()["n"] == before)
        d = client.get(f"/api/invoices/{i}").json()
        expect("the invoice is unchanged, SAP's answer is on its SAP Messages",
               d["status"] == "validated" and not d.get("sap_document_number")
               and (d.get("sap_messages") or [{}])[0].get("action") == "simulate", d.get("sap_messages"))
    finally:
        settings.SAP_SIMULATE_ENABLED = False


def run_sap_entry(client):
    print("\nPOINT 6: WHAT SAP RECORDED")
    i = invoice(client, "4500009001", [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 20, "unit": "ST",
                                        "unit_price": 185000, "amount": 3700000}], tax=666000)
    client.put(f"/api/invoices/{i}", json={"sap_tax_code": "2I"})
    r = client.get(f"/api/sap/invoices/{i}/sap-entry")
    expect(f"not in SAP yet -> 409 (got {r.status_code})", r.status_code == 409, r.text[:120])
    p = client.post(f"/api/sap/invoices/{i}/post", json={"mode": "park", "tax_code": "2I", "layout": "goods",
                                                         "posting_date": "20260312"})
    expect(f"parked (got {p.status_code})", p.status_code == 200, p.text[:200])
    e = client.get(f"/api/sap/invoices/{i}/sap-entry").json()
    h = e.get("header") or {}
    expect("parked: vendor, reference and gross as SAP holds them", h.get("status") == "parked"
           and h.get("vendor") == "2000101" and h.get("gross") == 4366000.0, e)
    expect("the items with their GRs", sorted((x["gr"], x["amount"]) for x in e["items"])
           == [("5000009001", 2220000.0), ("5000009006", 1480000.0)], e["items"])
    expect("no accounting entry while parked", e.get("fi") is None and not e["problems"], e)
    doc = client.get(f"/api/invoices/{i}").json()["sap_document_number"]
    conn = fake._store()
    conn.execute("UPDATE RBKP SET RBSTAT = '5' WHERE BELNR = ?", (doc,))
    conn.execute("INSERT INTO BKPF (BUKRS, BELNR, GJAHR, BLART, BUDAT, AWKEY) VALUES ('1100','5100000077','2026','RE','20260312',?)", (f"{doc}2026",))
    for line in (("001", "K", "", "0002000101", "", "H", "4366000", ""), ("002", "S", "0000191100", "", "", "S", "3700000", "2I"),
                 ("003", "S", "0000154100", "", "", "S", "666000", "2I")):
        conn.execute("INSERT INTO BSEG (BUKRS, BELNR, GJAHR, BUZEI, KOART, HKONT, LIFNR, KOSTL, SHKZG, DMBTR, MWSKZ, SGTXT) VALUES ('1100','5100000077','2026',?,?,?,?,?,?,?,?, '')", line)
    conn.execute("INSERT INTO WITH_ITEM VALUES ('1100','5100000077','2026','VG','VG','3700000','148000')")
    conn.commit()
    e = client.get(f"/api/sap/invoices/{i}/sap-entry").json()
    fi = e.get("fi") or {}
    expect("posted: the FI document, vendor credited, GL lines debited",
           fi.get("document") == "5100000077" and [(x["kind"], x["account"], x["debit"], x["credit"]) for x in fi["lines"]]
           == [("vendor", "2000101", 0.0, 4366000.0), ("GL", "191100", 3700000.0, 0.0), ("GL", "154100", 666000.0, 0.0)], fi)
    expect("...and the withholding tax", fi.get("withholding_tax") == [
        {"wht_type": "VG", "wht_code": "VG", "base": 3700000.0, "amount": 148000.0}], fi.get("withholding_tax"))
    import app.services.sap_entry as se
    real = se._read

    def no_bseg(sap, table, *a, **k):
        if table == "BSEG":
            raise RuntimeError("NOT_AUTHORIZED")
        return real(sap, table, *a, **k)
    se._read = no_bseg
    try:
        e = client.get(f"/api/sap/invoices/{i}/sap-entry").json()
        expect("a table SAP refuses is reported, the rest still shown",
               e["fi"]["withholding_tax"] and any("BSEG" in p for p in e["problems"]), e["problems"])
    finally:
        se._read = real


if __name__ == "__main__":
    main.app.dependency_overrides[get_current_principal] = lambda: Principal(kind="internal", id=1, role="admin")
    main.app.dependency_overrides[get_current_internal_user] = lambda: InternalUser(
        id=1, email="admin@tmcltd.com", display_name="Test Admin", password_hash="x", role="admin", is_active=1)
    with TestClient(main.app) as client:
        run(client)
        run_simulate(client)
        run_sap_entry(client)
    print("\n" + "=" * 60)
    if _failures:
        print(f"RESULT: {len(_failures)} FAILED -> {_failures}")
        sys.exit(1)
    print("RESULT: ALL ENTRY PREVIEW TESTS PASSED")
    print("=" * 60)
