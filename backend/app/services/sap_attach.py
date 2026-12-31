"""The invoice's scan in SAP, on the invoice (MIR4) and its PO (ME23N) — client email 2026-11-27, point 5.

SAP's standard attachment list (Generic Object Services), all by remote-enabled function modules
(checked on AUP 2026-12-31), so no ABAP is needed:
    SO_FOLDER_ROOT_ID_GET          the folder the file goes in
    SO_DOCUMENT_INSERT_API1        stores the file once (in SAP's database)
    BINARY_RELATION_CREATE_COMMIT  links it to BUS2081 (document + year) and BUS2012 (each PO)
Off until SAP_ATTACH_SCAN=true. It runs after the park is committed and never undoes it: a failure is
kept on the invoice (invoices.sap_scan) with a retry. sap_scan remembers the stored file and what it is
linked to, so a retry or a second park adds only the missing links, never a second copy.
Field names are SAP standard but not yet run on AUP; PyRFC refuses an unknown one.
"""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)

LINE = 255                        # SOLIX-LINE, RAW 255
INVOICE, PO = "BUS2081", "BUS2012"


def load(invoice) -> dict | None:
    try:
        state = json.loads(invoice.sap_scan) if invoice.sap_scan else None
    except (TypeError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def targets(document: str, year: str, po_numbers: list[str]) -> list[dict]:
    out = [{"type": INVOICE, "key": f"{document.strip().zfill(10)}{year.strip()}", "label": f"Invoice {document}/{year}"}]
    return out + [{"type": PO, "key": p.strip().zfill(10), "label": f"PO {p}"} for p in dict.fromkeys(po_numbers) if p]


def _store_file(sap, content: bytes, filename: str, title: str) -> str:
    """Store the file; returns the key a link needs (folder 17 + document 17)."""
    folder = sap.call("SO_FOLDER_ROOT_ID_GET", REGION="B",
                      output_structures={"FOLDER_ID": ["OBJTP", "OBJYR", "OBJNO"]})["FOLDER_ID"]
    folder_id = "".join(folder[f] for f in ("OBJTP", "OBJYR", "OBJNO"))
    ext = Path(filename).suffix.lstrip(".").upper()
    res = sap.call(
        "SO_DOCUMENT_INSERT_API1", FOLDER_ID=folder_id,
        DOCUMENT_TYPE={"JPEG": "JPG", "TIFF": "TIF"}.get(ext, ext)[:3] or "PDF",
        input_structures={"DOCUMENT_DATA": {"OBJ_NAME": "VIM_SCAN", "OBJ_DESCR": title[:50], "OBJ_LANGU": "E",
                                            "DOC_SIZE": str(len(content))}},
        input_tables={"OBJECT_HEADER": [{"LINE": f"&SO_FILENAME={filename}"[:255]}, {"LINE": "&SO_FORMAT=BIN"}],
                      "CONTENTS_HEX": [{"LINE": content[i:i + LINE]} for i in range(0, len(content), LINE)]},
        output_structures={"DOCUMENT_INFO": ["DOC_ID"]},
    )
    doc_id = res["DOCUMENT_INFO"]["DOC_ID"][:34].strip()
    if not doc_id:
        raise RuntimeError("SAP stored no document (SO_DOCUMENT_INSERT_API1 returned no DOC_ID)")
    return doc_id


def attach(content: bytes, filename: str, title: str, wanted: list[dict], state: dict | None = None) -> dict:
    """Store the file (once) and link it to every wanted object that has no link yet. Never raises."""
    from app.services.sap_po_service import _get_connector
    state = dict(state or {})
    done = {(t["type"], t["key"]) for t in state.get("links", [])}
    links, problems = list(state.get("links", [])), []
    try:
        sap = _get_connector()
        sap.connect()
        try:
            if not state.get("doc_id"):
                state["doc_id"] = _store_file(sap, content, filename, title)
                sap.call("BAPI_TRANSACTION_COMMIT", WAIT="X")
            for t in wanted:
                if (t["type"], t["key"]) in done:
                    continue
                try:
                    sap.call("BINARY_RELATION_CREATE_COMMIT", RELATIONTYPE="ATTA",
                             input_structures={"OBJ_ROLEA": {"OBJKEY": t["key"], "OBJTYPE": t["type"]},
                                               "OBJ_ROLEB": {"OBJKEY": state["doc_id"], "OBJTYPE": "MESSAGE"}})
                    links.append(t)
                except Exception as exc:
                    logger.exception("Scan not linked to %s", t["label"])
                    problems.append(f"{t['label']}: {_reason(exc)}")
        finally:
            sap.disconnect()
    except Exception as exc:
        logger.exception("Scan %s not stored in SAP", filename)
        problems.append(_reason(exc))
    state.update(links=links, problems=problems, at=datetime.now(timezone.utc).isoformat())
    return state


def _reason(exc: Exception) -> str:
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    if "RFC_NO_AUTHORITY" in text or "NOT_AUTHORIZED" in text or "no RFC authorization" in text:
        return "SAP does not allow the VIM user to do this yet. Basis must allow (S_RFC) SO_FOLDER_ROOT_ID_GET, " \
               "SO_DOCUMENT_INSERT_API1 and BINARY_RELATION_CREATE_COMMIT."
    return text[:300]


def attach_invoice_scan(stored_filepath: str, original_filename: str, invoice_number: str,
                        document: str, year: str, po_numbers: list[str], state: dict | None) -> dict:
    """attach() for one invoice's stored file; a missing or too large file is a problem, not an error."""
    from app.services.file_storage import resolve_stored_file
    state = dict(state or {})
    wanted = targets(document, year, po_numbers)
    path, content = resolve_stored_file(stored_filepath), b""
    problem = None
    if not state.get("doc_id"):
        if path is None:
            problem = "VIM has no scan of this invoice to send."
        elif path.stat().st_size > settings.SAP_ATTACH_MAX_MB * 1024 * 1024:
            problem = f"The scan is larger than {settings.SAP_ATTACH_MAX_MB} MB, so it was not sent to SAP."
        else:
            content = path.read_bytes()
            if not content:
                problem = "The scan file is empty."
    if problem:
        return {**state, "links": state.get("links", []), "problems": [problem],
                "at": datetime.now(timezone.utc).isoformat()}
    # SAP opens the file by its extension: take it from the stored file, not from the uploaded name.
    name = Path((original_filename or "invoice").replace("\\", "/")).stem[:80] + (path.suffix.lower() if path else "")
    return attach(content, name, f"Invoice {invoice_number} (VIM)", wanted, state)
