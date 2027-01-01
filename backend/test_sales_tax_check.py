"""Goods from a supplier not active for Sales Tax are not parked; goods carry 18%. Offline: fake SAP, FBR stubbed.

    py -3 backend/test_sales_tax_check.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

SCRATCH = os.path.join(tempfile.gettempdir(), "sales_tax_check_test.db")
if os.path.exists(SCRATCH):
    os.remove(SCRATCH)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{SCRATCH}"
os.environ["GEMINI_API_KEY"] = ""

from app.config import settings  # noqa: E402

settings.DEBUG = True
settings.SAP_MODE = "fake"
settings.SAP_ENABLED = True
settings.SAP_FAKE_DB_PATH = ""
settings.SAP_WORKFLOW_ENABLED = False
settings.WHT_CHOICE_REQUIRED = False

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.models.internal_user import InternalUser  # noqa: E402
from app.security import get_current_internal_user, get_current_principal, Principal  # noqa: E402
from app.services import fbr_verification as fbr  # noqa: E402

_failures = []
_po_ids = {}
ST = {"status": "active", "source": "live_api"}


async def _stub(identifier, live, it_result=None, sales_only=False):
    return {"income_tax": {"status": "active"}, "sales_tax": dict(ST), "profile": None}


fbr.fbr_status_detail = _stub


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if extra is not None and not cond else ""))
    if not cond:
        _failures.append(label)


def matched(client, po, desc, qty, price, tax, n):
    net = qty * price
    r = client.post("/api/invoices/save", json={
        "original_filename": "s.pdf", "stored_filepath": "demo/s", "mime_type": "application/pdf",
        "invoice_number": f"ST-{n}", "invoice_date": "2026-12-20", "currency": "PKR", "document_type": "invoice",
        "status": "validated", "source_type": "upload", "po_reference": po, "supplier_ntn": "0912345-6",
        "subtotal_amount": net, "tax_amount": tax, "total_amount": net + tax,
        "line_items": [{"description": desc, "quantity": qty, "unit_price": price, "amount": net}]})
    inv = r.json()["id"]
    if po not in _po_ids:
        _po_ids[po] = client.post(f"/api/sap/pos/{po}/sync").json().get("po_id")
    m = client.post(f"/api/po-matching/invoices/{inv}/match", json={"po_id": _po_ids[po]})
    expect(f"invoice {n} matched to {po}", m.status_code == 200, m.text[:200])
    return inv


def post(client, inv, mode):
    return client.post(f"/api/sap/invoices/{inv}/post", json={"mode": mode, "tax_code": "2I", "layout": "goods"})


if __name__ == "__main__":
    main.app.dependency_overrides[get_current_principal] = lambda: Principal(kind="internal", id=1, role="admin")
    main.app.dependency_overrides[get_current_internal_user] = lambda: InternalUser(
        id=1, email="a@b.c", display_name="A", role="admin", is_active=True)
    with TestClient(main.app) as client:
        goods = matched(client, "4500009001", "Air conditioner", 20, 185000, 666000, 1)
        check = lambda i: client.get(f"/api/sap/invoices/{i}/sales-tax-check").json()  # noqa: E731

        c = check(goods)
        expect("active, goods, 18%: nothing to say", c == {"status": "active", "blocked": False, "message": None,
                                                           "supply_kind": "goods", "tax_warning": None}, c)
        for status in ("inactive", "not_found"):
            ST.update(status=status, source="live_api")
            c = check(goods)
            expect(f"{status} at FBR: blocked", c["blocked"] and "Sales Tax" in c["message"], c)
            for mode in ("preview", "park", "validate"):
                r = post(client, goods, mode)
                expect(f"{status}: {mode} refused with the reason (got {r.status_code})",
                       r.status_code == 422 and "Sales Tax" in r.text, r.text[:200])
        expect("nothing was parked", not client.get(f"/api/invoices/{goods}").json().get("sap_document_number"))
        ST.update(status="not_found", source="local_db")
        expect("only missing from the local list: not blocked", not check(goods)["blocked"])
        ST.update(status="unknown", source="live_api")
        expect("FBR did not answer: not blocked", not check(goods)["blocked"])

        ST.update(status="inactive", source="live_api")
        service = matched(client, "4700009001", "Service", 1, 1000, 150, 2)
        c = check(service)
        expect("a service supplier is not held to it", c["supply_kind"] == "service" and not c["blocked"]
               and c["tax_warning"] is None, c)

        ST.update(status="active")
        odd = matched(client, "4500009001", "Air conditioner", 20, 185000, 370000, 3)
        expect("goods at 10%: a warning, not a block", "10.00%" in (check(odd)["tax_warning"] or "")
               and not check(odd)["blocked"], check(odd))
        r = post(client, goods, "park")
        expect(f"active: parks (got {r.status_code})", r.status_code == 200, r.text[:300])

    print("RESULT: " + ("ALL SALES TAX CHECK TESTS PASSED" if not _failures else f"{len(_failures)} FAILED: {_failures}"))
    sys.exit(1 if _failures else 0)
