"""SRB (Sindh) status: recorded once per vendor, shown on all its invoices. Offline, own DB.

    py -3 backend/test_srb_status.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
SCRATCH = os.path.join(tempfile.gettempdir(), "srb_status_test.db")
if os.path.exists(SCRATCH):
    os.remove(SCRATCH)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{SCRATCH}"
os.environ["GEMINI_API_KEY"] = ""

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.database import async_session  # noqa: E402
from app.models.internal_user import InternalUser  # noqa: E402
from app.models.srb_status import SrbStatus  # noqa: E402
from app.security import get_current_internal_user, get_current_principal, Principal  # noqa: E402

_failures = []
ROLE = {"role": "ap_operator"}


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if extra is not None and not cond else ""))
    if not cond:
        _failures.append(label)


def invoice(client, n, ntn):
    return client.post("/api/invoices/save", json={
        "original_filename": "s.pdf", "stored_filepath": "demo/s", "mime_type": "application/pdf",
        "invoice_number": f"SRB-{n}", "invoice_date": "2026-12-20", "currency": "PKR", "document_type": "invoice",
        "status": "draft", "source_type": "upload", "supplier_ntn": ntn, "total_amount": n,
        "line_items": []}).json()["id"]


async def _age(tax_id, days):
    async with async_session() as db:
        (await db.get(SrbStatus, tax_id)).checked_at = datetime.now(timezone.utc) - timedelta(days=days)
        await db.commit()


if __name__ == "__main__":
    main.app.dependency_overrides[get_current_principal] = lambda: Principal(kind="internal", id=1, role="admin")
    main.app.dependency_overrides[get_current_internal_user] = lambda: InternalUser(
        id=1, email="a@b.c", display_name="Test User", role=ROLE["role"], is_active=1)
    with TestClient(main.app) as client:
        a, b = invoice(client, 1, "7654321-0"), invoice(client, 2, "7654321")
        other, cnic, none = invoice(client, 3, "1111111-1"), invoice(client, 4, "42101-1234567-1"), invoice(client, 5, None)
        url = "/api/srb/invoices/{}".format
        g = client.get(url(a)).json()
        expect("nothing recorded yet", g["status"] is None and g["tax_id"] == "7654321" and g["id_type"] == "NTN", g)
        r = client.put(url(a), json={"status": "active"})
        expect("saved with who and when", r.status_code == 200 and r.json()["status"] == "active"
               and r.json()["checked_by"] == "Test User" and r.json()["checked_at"] and not r.json()["stale"], r.text)
        expect("the vendor's other invoice shows it, with or without the check digit", client.get(url(b)).json()["status"] == "active")
        expect("another vendor does not", client.get(url(other)).json()["status"] is None)
        client.put(url(b), json={"status": "inactive"})
        expect("a new check replaces it", client.get(url(a)).json()["status"] == "inactive")
        asyncio.run(_age("7654321", 31))
        expect("older than 30 days: check again", client.get(url(a)).json()["stale"] is True)
        g = client.put(url(cnic), json={"status": "not_registered"}).json()
        expect("a CNIC is kept in full", g["tax_id"] == "4210112345671" and g["id_type"] == "CNIC", g)
        expect("no NTN: nothing to check", client.get(url(none)).json()["tax_id"] == ""
               and client.put(url(none), json={"status": "active"}).status_code == 422)
        expect("an unknown status is refused", client.put(url(a), json={"status": "maybe"}).status_code == 422)
        expect("unknown invoice -> 404", client.get(url(9999)).status_code == 404)
        ROLE["role"] = "auditor"
        expect("an auditor may look, not change", client.get(url(a)).status_code == 200
               and client.put(url(a), json={"status": "active"}).status_code == 403)
    print(f"RESULT: {len(_failures)} FAILED -> {_failures}" if _failures else "RESULT: ALL SRB STATUS TESTS PASSED")
    sys.exit(1 if _failures else 0)
