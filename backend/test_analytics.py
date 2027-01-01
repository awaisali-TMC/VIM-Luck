"""Dashboards leave deleted invoices out, offline, own throwaway DB.

    py -3 backend/test_analytics.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

SCRATCH = os.path.join(tempfile.gettempdir(), "analytics_test.db")
if os.path.exists(SCRATCH):
    os.remove(SCRATCH)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{SCRATCH}"
os.environ["GEMINI_API_KEY"] = ""

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main  # noqa: E402
from app.security import get_current_principal, Principal  # noqa: E402

_failures = []


def expect(label, cond, extra=None):
    print(f"  [{'PASS' if cond else '**FAIL**'}] {label}" + (f"  ({extra})" if extra is not None and not cond else ""))
    if not cond:
        _failures.append(label)


def new_invoice(client, n, source):
    r = client.post("/api/invoices/save", json={
        "original_filename": f"a{n}.pdf", "stored_filepath": f"demo/a{n}", "mime_type": "application/pdf",
        "invoice_number": f"AN-{n}", "invoice_date": "2026-11-20", "currency": "PKR", "supplier_name": "V",
        "document_type": "invoice", "status": "validated", "source_type": source,
        "subtotal_amount": 100, "tax_amount": 10, "total_amount": 110, "line_items": [],
    })
    return r.json()["id"]


if __name__ == "__main__":
    main.app.dependency_overrides[get_current_principal] = lambda: Principal(kind="internal", id=1, role="admin")
    with TestClient(main.app) as client:
        get = lambda path: client.get(f"/api/analytics/{path}").json()  # noqa: E731
        new_invoice(client, 1, "upload")
        new_invoice(client, 2, "web_upload")
        gone = new_invoice(client, 3, "upload")
        expect("3 before the delete", get("overview")["total_invoices"] == 3)
        client.delete(f"/api/invoices/{gone}")

        ov = get("overview")
        expect("overview: 2, PKR 220", ov["total_invoices"] == 2 and ov["total_amount"] == 220, ov)
        expect("by status", sum(s["count"] for s in get("by-status")["statuses"]) == 2)
        expect("by supplier", sum(s["invoice_count"] if "invoice_count" in s else s["count"]
                                  for s in get("by-supplier")["suppliers"]) == 2, get("by-supplier"))
        expect("volume trend", sum(d["count"] for d in get("volume-trend")["data"]) == 2)
        expect("tax summary", get("tax-summary")["invoice_count"] == 2)
        expect("FBR", get("fbr-compliance")["total_invoices"] == 2)
        expect("aging", get("aging")["total_open"] == 2)
        src = get("source-breakdown")["sources"]
        expect("upload and web_upload are one channel", [(s["source"], s["count"]) for s in src] == [("upload", 2)], src)

    print("RESULT: " + ("ALL ANALYTICS TESTS PASSED" if not _failures else f"{len(_failures)} FAILED: {_failures}"))
    sys.exit(1 if _failures else 0)
