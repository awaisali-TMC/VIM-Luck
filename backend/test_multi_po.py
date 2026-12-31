"""One invoice, several POs (client email 2026-11-27, point 7).

The goods receipts ticked across the POs decide how much of each invoice line goes
on which PO; SAP gets one document, one ITEMDATA row per GR with its own PO_NUMBER.

Offline: fake SAP. PO 4500009001 item 10 (Split AC, GRs 5000009001 = 12 and
5000009006 = 8) and PO 4500009006 item 10 (same AC, same vendor, GR 5000009007 = 10).
Own throwaway SQLite database, recreated on every run.

    py -3 backend/test_multi_po.py
"""

import os
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(__file__))

SCRATCH = os.path.join(tempfile.gettempdir(), "multi_po_test.db")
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
settings.SAP_WF_POLL_SECONDS = 0

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.models.internal_user import InternalUser  # noqa: E402
from app.security import get_current_principal, get_current_internal_user, Principal  # noqa: E402
from app.services import sap_connector_fake as fake  # noqa: E402

A, B, OTHER_VENDOR = "4500009001", "4500009006", "4500009003"
GR_A12, GR_A8, GR_B10 = "2026/5000009001/0001", "2026/5000009006/0001", "2026/5000009007/0001"
PRICE = 185000
_failures = []
_calls = []
_real_call = fake.SAPConnectorFake.call


def _spy(self, function_name, **kwargs):
    _calls.append((function_name, kwargs))
    return _real_call(self, function_name, **kwargs)


fake.SAPConnectorFake.call = _spy


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if (extra is not None and not cond) else ""))
    if not cond:
        _failures.append(label)


_ids = {}


def po_id(client, number):
    if number not in _ids:
        r = client.post(f"/api/sap/pos/{number}/sync")
        _ids[number] = r.json().get("po_id") or r.json().get("id")
    return _ids[number]


def invoice(client, qty, layout=None):
    total = qty * PRICE
    r = client.post("/api/invoices/save", json={
        "original_filename": "m.pdf", "stored_filepath": "demo/m", "mime_type": "application/pdf",
        "invoice_number": f"MP-{uuid.uuid4().hex[:8].upper()}", "invoice_date": "2026-03-12",
        "currency": "PKR", "document_type": "invoice", "status": "validated", "source_type": "upload",
        "po_reference": A, "supplier_ntn": "0912345-6", "subtotal_amount": total, "tax_amount": 0,
        "total_amount": total,
        "line_items": [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": qty, "unit": "ST",
                        "unit_price": PRICE, "amount": total}],
    })
    i = r.json()["id"]
    client.post(f"/api/po-matching/invoices/{i}/match", json={"po_id": po_id(client, A)})
    if layout:
        client.put(f"/api/invoices/{i}", json={"sap_layout": layout})
    return i


def add(client, inv, number):
    return client.post(f"/api/po-matching/invoices/{inv}/extra-pos", json={"po_id": po_id(client, number)})


def park(client, inv):
    _calls.clear()
    return client.post(f"/api/sap/invoices/{inv}/post", json={"mode": "park", "tax_code": "I1", "layout": "goods",
                                                             "posting_date": "20260312"})


def items():
    kw = next(k for n, k in _calls if n == "BAPI_INCOMINGINVOICE_PARK")
    return sorted((r["PO_NUMBER"], r["PO_ITEM"], r.get("REF_DOC"), r["QUANTITY"], r["ITEM_AMOUNT"])
                  for r in kw["input_tables"]["ITEMDATA"])


def detail(client, i):
    return client.get(f"/api/invoices/{i}").json()


def test_rules(client):
    print("\nADDING A PO")
    inv = invoice(client, 30)
    r = add(client, inv, B)
    expect(f"same vendor and company code -> added (got {r.status_code})",
           r.status_code == 200 and r.json()["extra_po_ids"] == [po_id(client, B)], r.text[:200])
    expect("...and the invoice's lines are matched to it too",
           any(lm["invoice_line_item_id"] for lm in r.json()["match"]["line_matches"]), r.json()["match"])
    expect("the invoice lists it", detail(client, inv)["extra_po_ids"] == [po_id(client, B)])
    r = add(client, inv, B)
    expect(f"twice -> refused (got {r.status_code})", r.status_code == 409, r.text[:150])
    r = add(client, inv, A)
    expect(f"the first PO again -> refused (got {r.status_code})", r.status_code == 409, r.text[:150])
    r = add(client, inv, OTHER_VENDOR)
    expect(f"another vendor's PO -> refused, both named (got {r.status_code})",
           r.status_code == 422 and A in r.text and OTHER_VENDOR in r.text, r.text[:200])
    c = client.get(f"/api/sap/invoices/{inv}/delivery-costs").json()
    expect("no freight on an invoice with several POs", c["costs"] == [] and "several POs" in c["message"], c)

    f = invoice(client, 1, layout="both")
    r = add(client, f, B)
    expect(f"an invoice set to park freight -> no second PO (got {r.status_code})", r.status_code == 422, r.text[:150])

    print("\nREMOVING A PO, OR CHANGING THE FIRST")
    r = client.delete(f"/api/po-matching/invoices/{inv}/extra-pos/{po_id(client, B)}")
    expect(f"removed (got {r.status_code})", r.status_code == 200 and r.json()["extra_po_ids"] == [], r.text[:150])
    m = client.get(f"/api/po-matching/invoices/{inv}/matches").json()
    expect("...with its match result", all(x["po_id"] != po_id(client, B) for x in m), [x["po_id"] for x in m])
    add(client, inv, B)
    client.post(f"/api/po-matching/invoices/{inv}/match", json={"po_id": po_id(client, "4500009004")})
    expect("another first PO drops the further ones", detail(client, inv)["extra_po_ids"] == [])
    client.delete(f"/api/invoices/{inv}")
    client.delete(f"/api/invoices/{f}")


def test_split(client):
    print("\nONE LINE OVER TWO POS: the goods receipts decide")
    inv = invoice(client, 30)
    add(client, inv, B)
    og = client.get(f"/api/sap/invoices/{inv}/open-grs").json()
    expect("the card lists the GRs of both POs", og["po_numbers"] == [A, B]
           and {g["gr_key"]: g["po_number"] for g in og["grs"] if g["po_item"] == 10}
           == {GR_A12: A, GR_A8: A, GR_B10: B}, og.get("po_numbers"))
    expect("30 billed = 12 + 8 + 10 -> all three ticked", sorted(og["suggested"]) == sorted([GR_A12, GR_A8, GR_B10]),
           og["suggested"])
    expect("the line can go on both POs",
           og["lines"] == [{"label": 'line 1 "Split AC Unit 1.5 Ton Inverter"', "quantity": 30, "amount": 5550000,
                            "on": [f"{A} item 10", f"{B} item 10"]}], og["lines"])
    p = park(client, inv)
    expect(f"parked without opening the card (got {p.status_code})", p.status_code == 200, p.text[:250])
    expect("one SAP document, a row per GR with its own PO, quantity and amount", p.status_code == 200 and items() == [
        ("4500009001", "00010", "5000009001", "12.0", "2220000.0"),
        ("4500009001", "00010", "5000009006", "8.0", "1480000.0"),
        ("4500009006", "00010", "5000009007", "10.0", "1850000.0")], items() if p.status_code == 200 else None)
    d = detail(client, inv)
    expect("the GRs used are kept on the invoice", sorted(d["parking_gr_refs"] or []) == sorted([GR_A12, GR_A8, GR_B10]))
    client.post(f"/api/sap/invoices/{inv}/unpark")
    client.delete(f"/api/invoices/{inv}")

    print("\nPART OF EACH PO")
    inv = invoice(client, 22)
    add(client, inv, B)
    og = client.get(f"/api/sap/invoices/{inv}/open-grs").json()
    expect("22 = 12 (PO 1) + 10 (PO 2): the only combination is ticked", sorted(og["suggested"]) == sorted([GR_A12, GR_B10]),
           og["suggested"])
    client.put(f"/api/invoices/{inv}/parking-grs", json={"gr_keys": [GR_A12, GR_B10]})
    og = client.get(f"/api/sap/invoices/{inv}/open-grs").json()
    expect("review before parking: what goes on each PO",
           og["allocation"] == [{"po_number": A, "quantity": 12, "amount": 2220000},
                                {"po_number": B, "quantity": 10, "amount": 1850000}], og["allocation"])
    p = park(client, inv)
    expect(f"parked (got {p.status_code})", p.status_code == 200 and items() == [
        ("4500009001", "00010", "5000009001", "12.0", "2220000.0"),
        ("4500009006", "00010", "5000009007", "10.0", "1850000.0")], p.text[:200])
    client.post(f"/api/sap/invoices/{inv}/unpark")
    client.delete(f"/api/invoices/{inv}")

    print("\nWHAT IS REFUSED")
    inv = invoice(client, 30)
    add(client, inv, B)
    client.put(f"/api/invoices/{inv}/parking-grs", json={"gr_keys": []})
    p = park(client, inv)
    expect(f"nothing ticked, the line can go on two POs -> refused, both named (got {p.status_code})",
           p.status_code == 422 and f"{A} item 10" in p.text and f"{B} item 10" in p.text
           and "BAPI_INCOMINGINVOICE_PARK" not in [n for n, _ in _calls], p.text[:250])
    client.put(f"/api/invoices/{inv}/parking-grs", json={"gr_keys": [GR_A12, GR_B10]})
    p = park(client, inv)
    expect(f"ticked GRs add up to 22, the line bills 30 -> refused (got {p.status_code})",
           p.status_code == 422 and "22" in p.text and "30" in p.text, p.text[:250])
    client.put(f"/api/invoices/{inv}/parking-grs", json={"gr_keys": [GR_A12, GR_A8, GR_B10, "2026/5000009001/0002"]})
    p = park(client, inv)
    expect(f"a ticked GR of a PO item no line bills -> refused (got {p.status_code})",
           p.status_code == 422 and "item 20" in p.text, p.text[:250])
    client.put(f"/api/invoices/{inv}", json={"sap_layout": "both"})
    p = park(client, inv)
    expect(f"freight layout with several POs -> refused (got {p.status_code})",
           p.status_code == 422 and "goods only" in p.text, p.text[:200])
    client.put(f"/api/invoices/{inv}", json={"sap_layout": "goods"})
    other = invoice(client, 8)
    client.put(f"/api/invoices/{other}/parking-grs", json={"gr_keys": [GR_A8]})
    import sqlite3
    with sqlite3.connect(settings.DATABASE_URL.split("///", 1)[-1]) as c:
        c.execute("UPDATE invoices SET parking_gr_refs = NULL WHERE id = ?", (inv,))
    og = client.get(f"/api/sap/invoices/{inv}/open-grs").json()
    expect("a GR another invoice ticked is left out: 12 + 10 is not 30 -> nothing ticked, and why",
           og["suggested"] == [] and "by hand" in (og["why_not"] or ""), (og["suggested"], og["why_not"]))
    client.delete(f"/api/invoices/{other}")

    print("\nONE PO PER LINE")
    two = client.post("/api/invoices/save", json={
        "original_filename": "m.pdf", "stored_filepath": "demo/m", "mime_type": "application/pdf",
        "invoice_number": f"MP-{uuid.uuid4().hex[:8].upper()}", "invoice_date": "2026-03-12",
        "currency": "PKR", "document_type": "invoice", "status": "validated", "source_type": "upload",
        "po_reference": "4500009004", "supplier_ntn": "0912345-6", "subtotal_amount": 4500000 + 1850000,
        "tax_amount": 0, "total_amount": 4500000 + 1850000,
        "line_items": [{"description": "Laptop Core i7 16GB 512GB SSD", "quantity": 18, "unit": "ST",
                        "unit_price": 250000, "amount": 4500000},
                       {"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 10, "unit": "ST",
                        "unit_price": PRICE, "amount": 1850000}],
    }).json()["id"]
    client.post(f"/api/po-matching/invoices/{two}/match", json={"po_id": po_id(client, "4500009004")})
    r = add(client, two, B)
    expect(f"laptops on one PO, ACs on another (got {r.status_code})", r.status_code == 200, r.text[:150])
    p = park(client, two)
    got = items() if p.status_code == 200 else p.text[:250]
    expect("each line on its own PO", got == [("4500009004", "00010", "5000009003", "18.0", "4500000.0"),
                                              ("4500009006", "00010", "5000009007", "10.0", "1850000.0")], got)


def test_unit():
    print("\nUNIT: one vendor, one company code, one currency")
    from types import SimpleNamespace as NS
    from app.services.multi_po import same_party_problem
    pos = [NS(id=1, po_number="A"), NS(id=2, po_number="B")]
    ok = {1: {"vendor_number": "0002000101", "company_code": "1100", "currency": "PKR"},
          2: {"vendor_number": "2000101", "company_code": "1100", "currency": "PKR"}}
    expect("same (leading zeros ignored)", same_party_problem(pos, ok) is None)
    bad = {**ok, 2: {**ok[2], "currency": "USD"}}
    expect("another currency -> named", "currency" in (same_party_problem(pos, bad) or ""))


if __name__ == "__main__":
    test_unit()
    main.app.dependency_overrides[get_current_principal] = lambda: Principal(kind="internal", id=1, role="admin")
    main.app.dependency_overrides[get_current_internal_user] = lambda: InternalUser(
        id=1, email="admin@tmcltd.com", display_name="Test Admin", password_hash="x", role="admin", is_active=1)
    with TestClient(main.app) as client:
        test_rules(client)
        test_split(client)
    print("\n" + "=" * 60)
    if _failures:
        print(f"RESULT: {len(_failures)} FAILED -> {_failures}")
        sys.exit(1)
    print("RESULT: ALL MULTI-PO TESTS PASSED")
    print("=" * 60)
