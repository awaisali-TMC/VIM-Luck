"""Duplicate invoice check — the blocking key: Reference, PO, NTN, Vendor, Company Code.

An invoice is a duplicate of an EARLIER live invoice with the same key, and is
refused at submit-for-approval, at every SAP park mode (including the
submit-time dry run) and on forward status changes. See
services/duplicate_detection.py.

Offline: fake SAP (fixture PO 4500009001 — company code 1100, vendor
0002000101), no Gemini, no network. Uses its own throwaway SQLite database,
recreated on every run, so the synced PO always carries its company code.

    py -3 backend/test_duplicate_check.py
"""

import os
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(__file__))

# Must be set before app.config is imported (the engine is built at import time).
SCRATCH = os.path.join(tempfile.gettempdir(), "duplicate_check_test.db")
if os.path.exists(SCRATCH):
    os.remove(SCRATCH)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{SCRATCH}"
os.environ["DEBUG"] = "true"
os.environ["SAP_MODE"] = "fake"
os.environ["GEMINI_API_KEY"] = ""

from app.config import settings  # noqa: E402

settings.DEBUG = True
settings.SAP_MODE = "fake"
settings.SAP_ENABLED = True
settings.SAP_FAKE_DB_PATH = ""

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.models.internal_user import InternalUser  # noqa: E402
from app.security import get_current_principal, get_current_internal_user, Principal  # noqa: E402
from app.services.duplicate_detection import compare_keys, _norm_ntn  # noqa: E402

PO = "4500009001"
OTHER_PO = "4500009005"
NTN = "0912345-6"
LINE = {"description": "Split AC Unit 1.5 Ton Inverter", "quantity": 20, "unit": "ST",
        "unit_price": 185000, "amount": 3700000}

_failures = []


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if (extra is not None and not cond) else ""))
    if not cond:
        _failures.append(label)


# ── 1. Pure rule ─────────────────────────────────────────────────────────────

def _key(**kw):
    base = {"reference": "inv-1", "po": "4500009001", "ntn": "0912345",
            "vendor": "2000101", "company_code": "1100"}
    base.update(kw)
    return base


def test_rule_unit():
    print("\nUNIT: compare_keys / NTN normalisation")
    expect("all five equal -> duplicate",
           compare_keys(_key(), _key()) == ["reference", "po", "ntn", "vendor", "company_code"])
    expect("different reference -> not a duplicate", compare_keys(_key(), _key(reference="inv-2")) is None)
    # Client 2026-11-27: same vendor + same invoice number is a duplicate, whatever the PO.
    expect("different PO, same vendor -> duplicate",
           compare_keys(_key(), _key(po="4500009002")) == ["reference", "ntn", "vendor", "company_code"])
    expect("different PO, vendor unknown on both -> not a duplicate",
           compare_keys(_key(ntn="", vendor=""), _key(po="4500009002", ntn="", vendor="")) is None)
    expect("different NTN -> not a duplicate", compare_keys(_key(), _key(ntn="1111111")) is None)
    expect("different vendor -> not a duplicate", compare_keys(_key(), _key(vendor="2000102")) is None)
    expect("different company code -> not a duplicate", compare_keys(_key(), _key(company_code="1200")) is None)
    expect("NTN missing on one side -> compared on the rest",
           compare_keys(_key(), _key(ntn="")) == ["reference", "po", "vendor", "company_code"])
    expect("no PO, same vendor -> duplicate",
           compare_keys(_key(po=""), _key(po="")) == ["reference", "ntn", "vendor", "company_code"])
    expect("no PO and no vendor known -> cannot be judged",
           compare_keys(_key(po="", ntn="", vendor=""), _key(po="", ntn="", vendor="")) is None)
    expect("NTN with and without check digit are the same NTN", _norm_ntn("5433744-3") == _norm_ntn("5433744"))
    expect("short NTN is zero-padded", _norm_ntn("912345") == _norm_ntn("0912345-6"))
    expect("13-digit CNIC compares in full",
           _norm_ntn("35202-1234567-1") != _norm_ntn("35202-1234567-9"))


# ── 2. Over HTTP, as the UI drives it ────────────────────────────────────────

def _po_id(client, po_number):
    r = client.post(f"/api/sap/pos/{po_number}/sync")
    expect(f"sync PO {po_number} from fake SAP -> 200 (got {r.status_code})", r.status_code == 200, r.text[:160])
    body = r.json() or {}
    return body.get("po_id") or body.get("id") or (body.get("po") or {}).get("id")


def _save(client, invoice_number, ntn=NTN, po_reference=PO, status="validated"):
    payload = {
        "original_filename": "dup.pdf", "stored_filepath": "dup", "mime_type": "application/pdf",
        "invoice_number": invoice_number, "invoice_date": "2026-03-12", "currency": "PKR",
        "supplier_name": "Haier Pakistan (Pvt) Ltd", "supplier_ntn": ntn,
        "document_type": "invoice", "status": status, "source_type": "upload",
        "po_reference": po_reference,
        "subtotal_amount": 3700000, "tax_amount": 0, "total_amount": 3700000,
        "line_items": [dict(LINE)],
    }
    r = client.post("/api/invoices/save", json=payload)
    expect(f"save {invoice_number!r} -> 200 (got {r.status_code})", r.status_code == 200, r.text[:160])
    return r.json()["id"]


def _match(client, inv_id, po_id):
    r = client.post(f"/api/po-matching/invoices/{inv_id}/match", json={"po_id": po_id})
    expect(f"match invoice {inv_id} -> 200 (got {r.status_code})", r.status_code == 200, r.text[:160])


def _dups(client, inv_id):
    return client.get(f"/api/invoices/{inv_id}/duplicates").json()


def _is_dup_block(r):
    return r.status_code == 409 and "Duplicate invoice" in r.text


def test_api(client):
    po_id = _po_id(client, PO)
    other_po_id = _po_id(client, OTHER_PO)
    ref = f"DUP-{uuid.uuid4().hex[:6].upper()}"

    print("\nAPI: the original and a re-send")
    a = _save(client, ref)
    _match(client, a, po_id)
    # same reference in another case with stray spaces, NTN without its check digit
    b = _save(client, f"  {ref.lower()} ", ntn="0912345")
    _match(client, b, po_id)

    d = _dups(client, b)
    expect("re-send is flagged as a duplicate", d.get("is_duplicate") is True, d)
    first = (d.get("duplicate_matches") or [{}])[0]
    expect("it points at the original", first.get("id") == a, first)
    expect("matched on all five fields (company code from the synced PO)",
           first.get("matched_on") == ["Reference", "PO", "NTN", "Vendor", "Company Code"], first.get("matched_on"))
    expect("the original is not listed again as a softer warning",
           a not in [m["id"] for m in d.get("exact_matches", []) + d.get("probable_matches", [])
                     + d.get("possible_matches", [])])

    print("\nAPI: the re-send is blocked everywhere")
    r = client.post(f"/api/approvals/invoice/{b}/initiate")
    expect(f"submit for approval -> 409 duplicate (got {r.status_code})", _is_dup_block(r), r.text[:200])
    r = client.post(f"/api/sap/invoices/{b}/post", json={"mode": "validate"})
    expect(f"SAP dry run -> 409 duplicate (got {r.status_code})", _is_dup_block(r), r.text[:200])
    r = client.post(f"/api/sap/invoices/{b}/post", json={"mode": "park"})
    expect(f"SAP park -> 409 duplicate (got {r.status_code})", _is_dup_block(r), r.text[:200])
    r = client.patch(f"/api/invoices/{b}/status", json={"status": "posted"})
    expect(f"status -> posted -> 409 duplicate (got {r.status_code})", _is_dup_block(r), r.text[:200])
    still = client.get(f"/api/invoices/{b}").json()
    expect("the refused invoice is unchanged", still["status"] == "validated" and not still.get("sap_document_number"),
           (still["status"], still.get("sap_document_number")))

    print("\nAPI: the Validate button")
    v = _save(client, ref, status="pending_processing")     # not matched: printed PO only
    r = client.patch(f"/api/invoices/{v}/status", json={"status": "validated"})
    expect(f"duplicate, not matched yet: Validate -> 409 (got {r.status_code})", _is_dup_block(r), r.text[:200])
    expect("... and it stays unvalidated",
           client.get(f"/api/invoices/{v}").json()["status"] == "pending_processing")
    r = client.patch(f"/api/invoices/{v}/status", json={"status": "exception"})
    expect(f"... it can still be flagged as exception (got {r.status_code})", r.status_code == 200, r.text[:160])
    r = client.patch(f"/api/invoices/{v}/status", json={"status": "validated"})
    expect(f"... but not validated from there either (got {r.status_code})", _is_dup_block(r), r.text[:200])
    n = _save(client, ref, po_reference=None, status="pending_processing")
    r = client.patch(f"/api/invoices/{n}/status", json={"status": "validated"})
    expect(f"no PO known, same vendor (NTN) + number: Validate -> 409 (got {r.status_code})",
           _is_dup_block(r), r.text[:200])
    ok = _save(client, f"{ref}-OK", status="pending_processing")
    r = client.patch(f"/api/invoices/{ok}/status", json={"status": "validated"})
    expect(f"not a duplicate: Validate -> 200 (got {r.status_code})", r.status_code == 200, r.text[:200])

    print("\nAPI: the original is never blocked by a later copy")
    expect("original is not a duplicate", _dups(client, a).get("is_duplicate") is False)
    r = client.post(f"/api/sap/invoices/{a}/post", json={"mode": "validate"})
    expect(f"original's SAP dry run is not refused as a duplicate (got {r.status_code})",
           not _is_dup_block(r), r.text[:200])

    print("\nAPI: what is NOT a duplicate")
    c = _save(client, ref, ntn="1111111-1")
    _match(client, c, po_id)
    expect("different NTN -> not a duplicate", _dups(client, c).get("is_duplicate") is False)
    e = _save(client, f"{ref}-X")
    _match(client, e, po_id)
    expect("different reference -> not a duplicate", _dups(client, e).get("is_duplicate") is False)
    g = _save(client, ref, po_reference=OTHER_PO)
    _match(client, g, other_po_id)
    expect("different PO, same vendor + number -> duplicate (client rule)",
           _dups(client, g).get("is_duplicate") is True)
    r = client.post(f"/api/approvals/invoice/{c}/initiate")
    expect(f"non-duplicate submit is not refused as a duplicate (got {r.status_code})",
           not _is_dup_block(r), r.text[:200])

    print("\nAPI: missing data does not let a duplicate through")
    n = _save(client, ref, ntn=None)
    _match(client, n, po_id)
    d = _dups(client, n)
    expect("no NTN -> still a duplicate", d.get("is_duplicate") is True, d)
    expect("... compared on the other four",
           (d.get("duplicate_matches") or [{}])[0].get("matched_on") == ["Reference", "PO", "Vendor", "Company Code"],
           (d.get("duplicate_matches") or [{}])[0].get("matched_on"))
    u = _save(client, ref, po_reference=f"00{PO}")  # never matched; PO only printed on the invoice
    d = _dups(client, u)
    expect("unmatched invoice is caught through its printed PO reference", d.get("is_duplicate") is True, d)

    print("\nAPI: retiring the original releases the copy")
    r = client.patch(f"/api/invoices/{a}/status", json={"status": "exception"})
    expect(f"original -> exception (got {r.status_code})", r.status_code == 200, r.text[:160])
    expect("re-send is no longer a duplicate", _dups(client, b).get("is_duplicate") is False)


def test_gr_and_sap(client):
    """Client 2026-11-27, point 2(b): same GR + same amount, in VIM and in SAP; and
    SAP's own documents for same vendor + reference."""
    import sqlite3
    import app.services.sap_duplicates as sd
    from app.services import sap_connector_fake as fake

    def sql(q, *a):
        with sqlite3.connect(SCRATCH) as c:
            c.execute(q, a)

    with sqlite3.connect(SCRATCH) as c:
        po_id = c.execute("SELECT id FROM purchase_orders WHERE po_number = ?", (PO,)).fetchone()[0]
    both = ["2026/5000009001/0001", "2026/5000009006/0001"]

    def ready(number, amount=3700000):
        i = _save(client, number)
        _match(client, i, po_id)
        if amount != 3700000:
            sql("UPDATE invoices SET total_amount = ? WHERE id = ?", amount, i)
        client.put(f"/api/invoices/{i}/parking-grs", json={"gr_keys": both})
        return i

    def park(i):
        return client.post(f"/api/sap/invoices/{i}/post",
                           json={"mode": "park", "tax_code": "I1", "layout": "goods", "posting_date": "20260312"})

    print("\nSAME GOODS RECEIPT + SAME AMOUNT (VIM)")
    sql("UPDATE invoices SET is_deleted = 1")            # the earlier sections' invoices
    first = ready(f"GRA-{uuid.uuid4().hex[:6].upper()}")
    r = park(first)
    expect(f"the first invoice parks (got {r.status_code})", r.status_code == 200, r.text[:200])
    second = ready(f"GRB-{uuid.uuid4().hex[:6].upper()}")
    d = _dups(client, second)
    expect("another number, same GRs, same amount -> a duplicate in the banner",
           d.get("is_duplicate") is True and d["duplicate_matches"][0]["matched_on"] == ["Goods receipt", "Amount"], d)
    r = park(second)
    expect(f"...and refused at park, the GRs named (got {r.status_code})",
           _is_dup_block(r) and "5000009001" in r.text and f"#{first}" in r.text, r.text[:250])
    other = ready(f"GRC-{uuid.uuid4().hex[:6].upper()}", amount=1000)
    expect("same GRs, another amount -> not a duplicate", _dups(client, other).get("is_duplicate") is False)
    sql("UPDATE invoices SET is_deleted = 1 WHERE id IN (?, ?)", second, other)

    print("\nSAME NUMBER, DIFFERENT GOODS RECEIPT (client 2026-12-31: a warning)")
    number = client.get(f"/api/invoices/{first}").json()["invoice_number"]
    resend = _save(client, number)
    _match(client, resend, po_id)
    client.put(f"/api/invoices/{resend}/parking-grs", json={"gr_keys": []})
    d = _dups(client, resend)
    expect("nothing ticked -> still blocked, and told to tick its receipts", d.get("is_duplicate") is True
           and d["duplicate_matches"][0]["gr_unknown"] == "this", d)
    sql("UPDATE invoices SET status = 'pending_processing', parking_gr_refs = ? WHERE id = ?", '["2026/5000009001/0001"]', resend)
    expect("one shared receipt -> blocked", _dups(client, resend).get("is_duplicate") is True
           and _is_dup_block(client.patch(f"/api/invoices/{resend}/status", json={"status": "validated"})))
    sql("UPDATE invoices SET parking_gr_refs = ? WHERE id = ?", '["2026/5000009999/0001"]', resend)
    d = _dups(client, resend)
    expect("other receipts -> not blocked, a warning naming the earlier one", d.get("is_duplicate") is False
           and [m["id"] for m in d["different_gr_matches"]] == [first]
           and "5000009001" in d["different_gr_matches"][0]["their_grs"] and not d["exact_matches"], d)
    s = client.get(f"/api/sap/invoices/{resend}/sap-duplicates").json()
    expect("the same for SAP's document", s["docs"] == [] and len(s["warnings"]) == 1, s)
    r = client.patch(f"/api/invoices/{resend}/status", json={"status": "validated"})
    expect(f"Validate goes through (got {r.status_code})", r.status_code == 200, r.text[:200])
    sql("UPDATE invoices SET parking_gr_refs = NULL WHERE id = ?", first)
    expect("the earlier one's receipts are read from its SAP document when VIM has none",
           _dups(client, resend).get("is_duplicate") is False)
    sql("UPDATE invoices SET parking_gr_refs = NULL, sap_document_number = NULL WHERE id = ?", first)
    expect("...and unknown receipts keep it blocked", _dups(client, resend).get("is_duplicate") is True)
    sql("UPDATE invoices SET is_deleted = 1 WHERE id = ?", resend)

    print("\nIN SAP ITSELF")
    number = client.get(f"/api/invoices/{first}").json()["invoice_number"]
    sql("UPDATE invoices SET is_deleted = 1 WHERE id = ?", first)     # VIM forgets it; SAP still has it
    copy = ready(number)
    expect("VIM no longer knows the first one", _dups(client, copy).get("is_duplicate") is False)
    s = client.get(f"/api/sap/invoices/{copy}/sap-duplicates").json()
    expect("the page flags it before the park", len(s["docs"]) == 1 and s["docs"][0]["status"] == "parked"
           and s["docs"][0]["why"] == "same vendor and reference", s)
    sql("UPDATE invoices SET status = 'pending_processing' WHERE id = ?", copy)
    r = client.patch(f"/api/invoices/{copy}/status", json={"status": "validated"})
    expect(f"Validate is refused, the SAP document named (got {r.status_code})",
           r.status_code == 409 and s["docs"][0]["document"] in r.text, r.text[:250])
    sql("UPDATE invoices SET status = 'validated' WHERE id = ?", copy)
    r = client.post(f"/api/approvals/invoice/{copy}/initiate")
    expect(f"...and so is approval (got {r.status_code})", r.status_code == 409 and "SAP already has" in r.text, r.text[:250])
    r = park(copy)
    expect(f"same vendor + reference already in SAP -> refused, the document named (got {r.status_code})",
           r.status_code == 409 and "same vendor and reference" in r.text and "parked" in r.text, r.text[:250])
    runs = client.get(f"/api/invoices/{copy}").json().get("sap_messages") or []
    expect("...and on the invoice's SAP Messages", runs and runs[0]["action"] == "duplicate", runs[:1])
    sql("UPDATE invoices SET is_deleted = 1 WHERE id = ?", copy)
    again = ready(f"GRD-{uuid.uuid4().hex[:6].upper()}")
    s = client.get(f"/api/sap/invoices/{again}/sap-duplicates").json()
    expect("same GRs and amount in SAP: flagged on the page too",
           [d["why"] for d in s["docs"]] == ["same goods receipt and amount"], s)
    r = park(again)
    expect(f"another number, same GRs and gross already in SAP -> refused (got {r.status_code})",
           r.status_code == 409 and "same goods receipt and amount" in r.text, r.text[:250])
    fake._store().execute("UPDATE RBKP SET RBSTAT = '2'")
    expect("a document deleted in SAP does not count",
           client.get(f"/api/sap/invoices/{again}/sap-duplicates").json()["docs"] == [])
    fake._store().execute("UPDATE RBKP SET RBSTAT = 'A', STBLG = '5105999999'")
    r = park(again)
    expect(f"once the SAP document is reversed -> parks (got {r.status_code})", r.status_code == 200, r.text[:250])
    client.post(f"/api/sap/invoices/{again}/unpark")
    sql("UPDATE invoices SET is_deleted = 1 WHERE id = ?", again)

    print("\nSAP NOT READABLE")
    real = sd.find_in_sap

    def refuse(*a, **k):
        raise RuntimeError("NOT_AUTHORIZED: RBKP")
    sd.find_in_sap = refuse
    try:
        last = ready(f"GRE-{uuid.uuid4().hex[:6].upper()}", amount=1)
        s = client.get(f"/api/sap/invoices/{last}/sap-duplicates").json()
        expect("the page says SAP could not be checked, nothing blocked", s["docs"] == [] and "RBKP" in (s["problem"] or ""), s)
        r = park(last)
        runs = client.get(f"/api/invoices/{last}").json().get("sap_messages") or []
        expect(f"the park goes on (got {r.status_code})", r.status_code == 200, r.text[:200])
        expect("...and says SAP could not be checked",
               any(x["action"] == "duplicate" and x["messages"][0]["type"] == "W" for x in runs), runs[:2])
    finally:
        sd.find_in_sap = real


if __name__ == "__main__":
    test_rule_unit()

    main.app.dependency_overrides[get_current_principal] = lambda: Principal(
        kind="internal", id=1, role="admin")
    main.app.dependency_overrides[get_current_internal_user] = lambda: InternalUser(
        id=1, email="admin@tmcltd.com", display_name="Test Admin",
        password_hash="x", role="admin", is_active=1)

    with TestClient(main.app) as client:
        test_api(client)
        test_gr_and_sap(client)

    print("\n" + "=" * 60)
    if _failures:
        print(f"RESULT: {len(_failures)} FAILED -> {_failures}")
        sys.exit(1)
    print("RESULT: ALL DUPLICATE CHECK TESTS PASSED")
    print("=" * 60)
