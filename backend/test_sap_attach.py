"""The scan in SAP's attachment list after a park (client email 2026-11-27, point 5):
stored once, linked to the invoice and its PO, a failure never undoes the park and a
retry adds only what is missing. Offline, fake SAP, own DB and upload dir.

    py -3 backend/test_sap_attach.py
"""
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
WORK = tempfile.mkdtemp(prefix="sap_attach_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{os.path.join(WORK, 't.db')}"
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
settings.SAP_HIERARCHY_CHECK_ENABLED = False
settings.UPLOAD_DIR = os.path.join(WORK, "up")

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.models.internal_user import InternalUser  # noqa: E402
from app.security import get_current_principal, get_current_internal_user, Principal  # noqa: E402
from app.services import sap_connector_fake as fake  # noqa: E402

SCAN = b"%PDF-1.4\n" + bytes(range(256)) * 5        # not a multiple of 255
_failures, _calls, _refuse, _po, _last = [], [], set(), {}, []
_real = fake.SAPConnectorFake.call


def _spy(self, name, **kw):
    _calls.append((name, kw))
    if name in _refuse or (name, (kw.get("input_structures") or {}).get("OBJ_ROLEA", {}).get("OBJTYPE")) in _refuse:
        raise RuntimeError(f"RFC_NO_AUTHORITY: no RFC authorization for function module {name}")
    return _real(self, name, **kw)


fake.SAPConnectorFake.call = _spy


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if (extra is not None and not cond) else ""))
    if not cond:
        _failures.append(label)


def parked(client, qty, with_file=True):
    stored = "none"
    if with_file:
        stored = f"{uuid.uuid4().hex}.pdf"
        Path(settings.UPLOAD_DIR).mkdir(exist_ok=True)
        (Path(settings.UPLOAD_DIR) / stored).write_bytes(SCAN)
    r = client.post("/api/invoices/save", json={
        "original_filename": "Invoice 77.PDF", "stored_filepath": stored, "mime_type": "application/pdf",
        "invoice_number": f"AT-{uuid.uuid4().hex[:8].upper()}", "invoice_date": "2026-03-12", "currency": "PKR",
        "document_type": "invoice", "status": "validated", "source_type": "upload", "po_reference": "4500009001",
        "subtotal_amount": 185000 * qty, "total_amount": 185000 * qty, "tax_amount": 0,
        "line_items": [{"description": "Split AC Unit 1.5 Ton Inverter", "quantity": qty, "unit_price": 185000, "amount": 185000 * qty}]})
    i = r.json()["id"]
    _po.setdefault("id", client.post("/api/sap/pos/4500009001/sync").json().get("po_id"))
    client.post(f"/api/po-matching/invoices/{i}/match", json={"po_id": _po["id"]})
    if _last:                                   # the PO's goods receipts are free again
        old = _last.pop()
        client.post(f"/api/sap/invoices/{old}/unpark")
        client.delete(f"/api/invoices/{old}")
    _calls.clear()
    p = client.post(f"/api/sap/invoices/{i}/post", json={"mode": "park", "tax_code": "I1", "layout": "goods", "posting_date": "20260312"})
    _last.append(i)
    return i, p


def rows(sql):
    try:
        return [tuple(r) for r in fake._store().execute(sql).fetchall()]
    except Exception:
        return []


def scan(client, i):
    return client.get(f"/api/invoices/{i}").json().get("sap_scan") or {}


def run(client):
    settings.SAP_DUPLICATE_CHECK = False
    settings.DUPLICATE_GR_AMOUNT_CHECK = False
    print("\nOFF (the default)")
    settings.SAP_ATTACH_SCAN = False
    i, p = parked(client, 12)
    expect(f"parks, nothing sent about the scan (got {p.status_code})", p.status_code == 200
           and not any(n.startswith("SO_") for n, _ in _calls), p.text[:200])
    expect("the page knows it is off", scan(client, i).get("enabled") is False)
    expect("the button's call is refused", client.post(f"/api/sap/invoices/{i}/attach-scan").status_code == 409)

    print("\nATTACHED AFTER THE PARK")
    settings.SAP_ATTACH_SCAN = True
    i, p = parked(client, 12)
    doc = p.json().get("sap_document_number")
    names = [n for n, _ in _calls]
    expect("parked, and the file goes only after the commit", p.status_code == 200
           and names.index("BAPI_TRANSACTION_COMMIT") < names.index("SO_DOCUMENT_INSERT_API1"), names)
    f = rows("SELECT DOC_ID, TYPE, HEADER, CONTENT FROM FAKE_ATTACHMENT")
    expect("one file, byte for byte, as PDF with its name", len(f) == 1 and f[0][3] == SCAN and f[0][1] == "PDF"
           and "&SO_FILENAME=Invoice 77.pdf" in f[0][2], f and f[0][:3])
    kw = next(k for n, k in _calls if n == "SO_DOCUMENT_INSERT_API1")
    expect("rows of at most 255 bytes, size given", max(len(r["LINE"]) for r in kw["input_tables"]["CONTENTS_HEX"]) == 255
           and kw["input_structures"]["DOCUMENT_DATA"]["DOC_SIZE"] == str(len(SCAN)))
    links = rows("SELECT RELTYPE, TYPEID_A, INSTID_A, TYPEID_B, INSTID_B FROM SRGBTBREL")
    expect("linked to the invoice and the PO", links == [
        ("ATTA", "BUS2081", f"{doc}2026", "MESSAGE", f[0][0]), ("ATTA", "BUS2012", "4500009001", "MESSAGE", f[0][0])], links)
    s = scan(client, i)
    expect("shown on the invoice", [x["type"] for x in s["links"]] == ["BUS2081", "BUS2012"] and s["problems"] == [], s)
    client.post(f"/api/sap/invoices/{i}/attach-scan")
    expect("sending again adds nothing", len(rows("SELECT 1 FROM FAKE_ATTACHMENT")) == 1 and len(rows("SELECT 1 FROM SRGBTBREL")) == 2)

    print("\nUNPARKED AND PARKED AGAIN")
    client.post(f"/api/sap/invoices/{i}/unpark")
    p = client.post(f"/api/sap/invoices/{i}/post", json={"mode": "park", "tax_code": "I1", "layout": "goods", "posting_date": "20260312"})
    new = p.json().get("sap_document_number")
    expect("the new document gets a link; no second file, no second link on the PO", p.status_code == 200 and new != doc
           and len(rows("SELECT 1 FROM FAKE_ATTACHMENT")) == 1
           and len(rows("SELECT 1 FROM SRGBTBREL WHERE TYPEID_A = 'BUS2012'")) == 1
           and len(rows(f"SELECT 1 FROM SRGBTBREL WHERE INSTID_A = '{new}2026'")) == 1, p.text[:200])

    print("\nRE-MATCHED AFTER THE PARK (seen on AUP: SAP on one PO, VIM on another)")
    other = client.post("/api/sap/pos/4500009006/sync").json().get("po_id")
    r = client.post(f"/api/po-matching/invoices/{i}/match", json={"po_id": other})
    expect("another PO is refused, SAP's PO is named", r.status_code == 409 and "4500009001" in r.json()["detail"], r.text[:200])
    expect("the same PO can be matched again", client.post(f"/api/po-matching/invoices/{i}/match", json={"po_id": _po["id"]}).status_code == 200)

    async def rematch():                        # as it was before the check existed
        from app.database import async_session
        from app.models.invoice import Invoice
        async with async_session() as db:
            inv = await db.get(Invoice, i)
            state = json.loads(inv.sap_scan)
            state["links"] = [x for x in state["links"] if x["type"] == "BUS2081"] + [
                {"type": "BUS2012", "key": "4500009006", "label": "PO 4500009006"}]
            state.pop("pos")
            inv.sap_scan, inv.matched_po_id = json.dumps(state), other
            await db.commit()
    client.portal.call(rematch)
    r = client.post(f"/api/sap/invoices/{i}/attach-scan").json()
    s = scan(client, i)
    expect("the button uses SAP's PO, and the wrong link can be told apart", not r["problems"] and s["pos"] == ["4500009001"]
           and {x["key"] for x in s["links"] if x["type"] == "BUS2012"} == {"4500009001", "4500009006"}, s)
    r = client.post(f"/api/po-matching/invoices/{i}/match", json={"po_id": _po["id"]})
    expect("matching SAP's PO repairs the invoice", r.status_code == 200
           and client.get(f"/api/invoices/{i}").json()["matched_po_id"] == _po["id"], r.text[:200])

    print("\nSAP REFUSES")
    _refuse.add("SO_DOCUMENT_INSERT_API1")
    i, p = parked(client, 12)
    s = scan(client, i)
    expect("the park still succeeds", p.status_code == 200 and client.get(f"/api/invoices/{i}").json()["status"] == "parked", p.text[:200])
    expect("the reason names what Basis must allow", not s["links"] and "Basis" in s["problems"][0], s)
    _refuse.clear()
    _refuse.add(("BINARY_RELATION_CREATE_COMMIT", "BUS2012"))
    before = len(rows("SELECT 1 FROM FAKE_ATTACHMENT"))
    r = client.post(f"/api/sap/invoices/{i}/attach-scan").json()
    expect("only the PO link fails: said by name", [x["type"] for x in r["links"]] == ["BUS2081"] and "PO 4500009001" in r["problems"][0], r)
    _refuse.clear()
    r = client.post(f"/api/sap/invoices/{i}/attach-scan").json()
    expect("the retry adds the missing link to the same file", len(r["links"]) == 2 and not r["problems"]
           and len(rows("SELECT 1 FROM FAKE_ATTACHMENT")) == before + 1, r)

    print("\nNO FILE / TOO LARGE")
    i, p = parked(client, 12, with_file=False)
    expect("no scan in VIM: parked, and said", p.status_code == 200 and "no scan" in scan(client, i)["problems"][0], scan(client, i))
    settings.SAP_ATTACH_MAX_MB = 0
    i, p = parked(client, 12)
    expect("too large: parked, and said", p.status_code == 200 and "larger" in scan(client, i)["problems"][0], scan(client, i))


if __name__ == "__main__":
    main.app.dependency_overrides[get_current_principal] = lambda: Principal(kind="internal", id=1, role="admin")
    main.app.dependency_overrides[get_current_internal_user] = lambda: InternalUser(
        id=1, email="admin@tmcltd.com", display_name="Test Admin", password_hash="x", role="admin", is_active=1)
    with TestClient(main.app) as client:
        run(client)
    print("\n" + "=" * 60)
    if _failures:
        print(f"RESULT: {len(_failures)} FAILED -> {_failures}")
        sys.exit(1)
    print("RESULT: ALL SCAN ATTACHMENT TESTS PASSED")
    print("=" * 60)
