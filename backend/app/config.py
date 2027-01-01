import json
from pathlib import Path

from pydantic_settings import BaseSettings

# Absolute path to backend/.env (config.py lives at backend/app/config.py), so the
# file is loaded no matter what working directory the process is started from.
# A relative "env_file" is resolved against the CWD: launched outside backend/, the
# app would silently ignore .env and fall back to the defaults below — e.g. talking
# to the wrong SAP system instead of the one configured here.
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    # Debug / development toggles. Keep DEBUG=False in production — it gates
    # dev-only conveniences that leak secrets (e.g. returning OTP codes in API
    # responses). Override via env DEBUG=true for local development.
    DEBUG: bool = False

    # Session token lifetime (hours). A token older than this is rejected and
    # the user must log in again. Set 0 to disable expiry. Tokens issued before
    # this feature existed (NULL token_issued_at) are not force-expired.
    TOKEN_TTL_HOURS: int = 720  # 30 days

    # Database
    DATABASE_URL: str = "sqlite+aiosqlite:///./invoices.db"

    # Google Cloud — DEPRECATED / INERT. The Document AI extraction path and the
    # GCP deploy pipeline were removed; no code reads these any more. They remain
    # only so existing .env files that still list them keep loading (pydantic-
    # settings forbids unknown keys). Remove these fields and the matching .env
    # lines together, once every deployment's .env has dropped them.
    GCP_PROJECT_ID: str = ""
    GCP_LOCATION: str = "us"
    DOCAI_PROCESSOR_ID: str = ""
    GOOGLE_APPLICATION_CREDENTIALS: str = "./service-account-key.json"
    GCP_CREDENTIALS_JSON: str = ""

    # Gemini AI
    GEMINI_API_KEY: str = ""
    # ONE switch for every Gemini call site (extraction, segmentation, PO extract, tax,
    # line items, product matching, ADK agent). Override per instance with the
    # GEMINI_MODEL env var on the Cloud Run service — no rebuild needed. Google retires
    # model ids for new API projects (gemini-2.5-flash -> 404 on 2026-08-31).
    GEMINI_MODEL: str = "gemini-3.5-flash"

    # File Storage
    UPLOAD_DIR: str = "./uploads"
    MAX_FILE_SIZE_MB: int = 20
    # Whether uploaded INVOICE files are persisted to disk. True on a real server
    # (files land in UPLOAD_DIR/<uploader>/, see services/file_storage.py). Set
    # False on Cloud Run so uploads are extracted but NOT saved to the Storage
    # bucket — there is no file to view/download for cloud-uploaded invoices.
    SAVE_UPLOADS: bool = True

    # Gmail IMAP (for email invoice inbox)
    GMAIL_ADDRESS: str = ""
    GMAIL_APP_PASSWORD: str = ""
    GMAIL_IMAP_HOST: str = "imap.gmail.com"
    GMAIL_IMAP_PORT: int = 993
    GMAIL_FETCH_FOLDER: str = "INBOX"
    GMAIL_MAX_FETCH: int = 50

    # FBR Active Taxpayer List — IRIS 2.0 integration
    FBR_ATL_DB_PATH: str = "D:/Anas-sb-Project/FBR-Scrapping/fbr_atl_project/atl.db"
    FBR_API_URL: str = "https://api.fbr.gov.pk/iris2ovs/v1/getdata"
    FBR_IRIS_JS_INDEX: str = "https://iris.fbr.gov.pk/public/ATL"
    FBR_LIVE_LOOKUP_ENABLED: bool = False
    # CA bundle (PEM) for FBR's HTTPS. Empty = REQUESTS_CA_BUNDLE, else
    # SSL_CERT_FILE (set on the LAN box for its TLS-inspecting proxy), else certifi.
    FBR_CA_BUNDLE: str = ""
    FBR_REQUEST_TIMEOUT: int = 30
    FBR_MAX_RETRIES: int = 3
    FBR_RETRY_DELAY: int = 2          # seconds between retries
    FBR_TOKEN_CACHE_TTL: int = 3600   # seconds to cache extracted JWT (1 hour)
    FBR_BATCH_DELAY: float = 0.5      # seconds between batch API calls
    FBR_USER_ID: str = ""
    FBR_PASSWORD: str = ""
    # FBR Protocol IDs (service codes for different ATL lists)
    FBR_PROTOCOL_INCOME_TAX: str = "1004"
    FBR_PROTOCOL_SALES_TAX: str = "1005"
    FBR_PROTOCOL_AJK: str = "3001"

    # SAP RFC Connection
    # SAP_ENABLED gates all live SAP RFC calls. Set False on instances that have
    # no SAP landscape yet (e.g. the Martin Dow demo): parking VALIDATION is
    # then assumed to pass, parking/posting is SIMULATED (a placeholder document
    # number is stamped), and the SAP-backed dropdowns fall back to static
    # defaults — so the approval flow works end-to-end without a real SAP.
    SAP_ENABLED: bool = True
    # SAP_MODE picks the connector implementation, and is NOT the same switch as
    # SAP_ENABLED above:
    #   "live"  the real RFC connector (ctypes on Windows, PyRFC on Linux)
    #   "fake"  an in-process connector backed by fixture data — for local demos
    #           and offline tests. Requires DEBUG=True; the module refuses to
    #           import otherwise, so it can never load in production.
    # A demo needs SAP_ENABLED=true AND SAP_MODE=fake: enabled so the routers take
    # the real code path and actually reach the connector, fake so the connector
    # is the fixture one. SAP_ENABLED=false bypasses the connector entirely and
    # gives you the old placeholder simulation instead.
    SAP_MODE: str = "live"
    # Where the fake connector keeps its fixture database.
    #   ""        in memory — rebuilt on every process start, so demos repeat
    #             identically and nothing leaks between runs (the default)
    #   <path>    a SQLite file you can open in any DB browser while the app
    #             runs, to see for yourself what was parked. Seeded on first
    #             use; afterwards it persists across restarts. Delete the file
    #             to reset. Only consulted when SAP_MODE=fake.
    SAP_FAKE_DB_PATH: str = ""
    SAP_NWRFC_SDK_PATH: str = "C:\\nwrfcsdk"
    SAP_ASHOST: str = "10.50.210.212"
    SAP_SYSNR: str = "00"
    SAP_CLIENT: str = "400"
    SAP_USER: str = ""
    SAP_PASSWD: str = ""
    SAP_SYSID: str = "523"
    SAP_SAPROUTER: str = "/H/103.111.160.96"
    # Key used to encrypt per-user SAP passwords at rest (internal_users.
    # sap_password_enc). A urlsafe-base64 Fernet key, or any string (it is then
    # hashed into one). If empty, a fixed derived key is used with a warning —
    # set a real value in production. Changing it makes stored SAP passwords
    # undecryptable (users must re-enter them). See services/sap_credentials.py.
    SAP_CRED_KEY: str = ""

    # ── SAP parking workflow (Lucky Cement, MIR7 → WS90000096) ──────────────
    # When on, parking also raises the workflow event in the SAME SAP LUW, and
    # commits only if the event was accepted — so an invoice is never left
    # parked without its workflow (Naila, 2026-11-16: "if workflow initiation
    # fails the invoice is not allowed to be parked"). SAP then approves and
    # posts the invoice itself; VIM reads the outcome from ZMIR7_WF_LOG.
    # Off by default: every other instance parks exactly as before.
    SAP_WORKFLOW_ENABLED: bool = False
    # SAP_WAPI_CREATE_EVENT arguments. The BOR object is ZMIR7_PARK (linked to
    # WS90000096 in SWE2). The EVENT name is still to come from the ABAP team,
    # so it has no default: parking refuses to run with the workflow on and no
    # event set, rather than guessing a name that SAP would silently ignore.
    SAP_WF_OBJECT_TYPE: str = "ZMIR7_PARK"
    SAP_WF_EVENT: str = ""
    # Who raises ZMIR7_PARK's event. False (default): SAP raises it itself
    # inside the park — Lucky's ABAP team confirmed (2026-11-20) that the event
    # is created within ZMIR7_PARK, so VIM raising it too started the workflow
    # TWICE for one document. VIM then only parks, stores the OBJKEY and reads
    # the outcome from ZMIR7_WF_LOG. True: VIM raises it with
    # SAP_WAPI_CREATE_EVENT in the park's LUW (needs SAP_WF_EVENT).
    SAP_WF_RAISE_EVENT: bool = False
    # The submit-time SAP dry run (validate = park + rollback) is skipped while
    # SAP raises the event itself: that event survived the rollback and started
    # a workflow for a document that was never kept (2026-11-20). Set true once
    # the ABAP side skips the event for a dry run (see below), to bring the SAP
    # dry run back.
    SAP_WF_DRY_RUN_SAFE: bool = False
    # Client 2026-11-27, point 2(b): an earlier invoice billing the same goods receipt for the
    # same amount is a duplicate; and SAP's own invoice documents (RBKP/RSEG) are checked too.
    DUPLICATE_GR_AMOUNT_CHECK: bool = True
    # SAP does not withhold unless the codes are sent (seen on AUP 2026-12-31), so an
    # invoice whose vendor has WHT types is not parked until the user has chosen them.
    WHT_CHOICE_REQUIRED: bool = True
    # Client 2027-01-01: goods from a supplier that is not active for Sales Tax (FBR) are not parked.
    SALES_TAX_ACTIVE_REQUIRED: bool = True
    SAP_DUPLICATE_CHECK: bool = True
    # HEADER_TXT (BKTXT) sent by the dry run (validate = park + rollback). Lucky's
    # ABAP team (2026-11-20): when BKTXT says this, ZMIR7_PARK raises no workflow
    # event; a real park sends "<8-digit PERNR> <text>" instead.
    SAP_DRY_RUN_HEADER_TEXT: str = "VALIDATE"
    # "Check in SAP" (client 2026-11-27, point 4): BAPI_INCOMINGINVOICE_CREATE1 with
    # BKTXT = SAP_DRY_RUN_HEADER_TEXT, then ROLLBACK, so SAP runs every posting check
    # (balance, tax, tolerances, WHT) and nothing is saved. SAP's workflow is NOT rolled
    # back, so this stays off until Lucky's ABAP team has its VALIDATE check live for
    # CREATE1 too (they agreed 2026-12-29 to skip the event when BKTXT = VALIDATE).
    SAP_SIMULATE_ENABLED: bool = False
    # Client point 5: after a park, put the invoice's scan in SAP's attachment list of the
    # invoice (MIR4) and its POs (ME23N), services/sap_attach.py. The file is stored in
    # SAP's database, so Basis must agree first and allow the three function modules.
    SAP_ATTACH_SCAN: bool = False
    SAP_ATTACH_MAX_MB: int = 10
    # The DB tables VIM reads the workflow outcome from (RFC_READ_TABLE). On
    # AUP "ZMIR7_WF_LOG" turned out to be a STRUCTURE (TABLE_WITHOUT_DATA,
    # 2026-11-20), so the real transparent table names come from the ABAP team
    # (find them with backend/sap_dd03l.py --find ZMIR7).
    SAP_WF_LOG_TABLE: str = "ZMIR7_WF_LOG"
    SAP_WF_ERROR_TABLE: str = "ZMIR7_ERROR_LOG"
    # Workflow container values VIM supplies (MIR7_Parking_Workflow.md §2.2).
    # SCENARIO_CHAR is the WF scenario the Approval Matrix keys on; Lucky Cement's
    # SAP team confirmed it is "3" (2026-11-17). The workflow derives the Group
    # Key itself from the invoice — VIM does not send it — but it needs the right
    # scenario, or the approver resolves to 00000000 (nobody).
    SAP_WF_SCENARIO: str = "3"
    SAP_WF_LEVEL: str = "01"
    SAP_WF_TOTAL_APPROVALS: str = "01"
    # Background status refresh for invoices waiting in the SAP workflow, in
    # seconds. 0 turns it off (the per-invoice "Refresh" still works).
    SAP_WF_POLL_SECONDS: int = 300

    # ── SAP employee login + approval-hierarchy check (Lucky Cement) ─────────
    # Before uploading, the user signs in with their SAP employee ID (PERNR) and
    # password; Lucky's login service checks them (services/sap_employee.py) and
    # they are stored as the user's sap_username / sap_password_enc, which the
    # workflow event then sends as USERI / PWDI. Off by default.
    SAP_EMPLOYEE_LOGIN_ENABLED: bool = False
    # ICF service: POST {"userId": "<8-digit PERNR>", "paswrd": "<password>"}.
    # Append ?sap-client=NNN here if the service needs it.
    SAP_LOGIN_API_URL: str = "https://upgapp2023.lucky-cement.net/sap/bc/ztmc_login"
    # The service also needs HTTP Basic auth. Empty = use SAP_USER / SAP_PASSWD.
    SAP_LOGIN_API_USER: str = ""
    SAP_LOGIN_API_PASSWORD: str = ""
    # CA bundle (PEM path) for the service's TLS certificate. Empty = the default
    # trust store, which also honours SSL_CERT_FILE (set on the LAN box).
    SAP_LOGIN_API_CA_BUNDLE: str = ""
    SAP_LOGIN_API_TIMEOUT_SECONDS: float = 15.0
    # SAP authorization log (services/sap_auth_log.py): every login-service and
    # RFC auth failure, with a hint for Basis. Relative to the backend's working
    # directory; empty = console only. Rotates at 5 MB, keeps 5 files.
    SAP_AUTH_LOG_FILE: str = "logs/sap_auth.log"
    # ZINI_VERIFY(IV_PERNR, IV_WAERS, IV_AMOUNT) -> EV_FLAG: does an approval
    # hierarchy exist for this employee and amount? When on, it is shown on the
    # review screen and parking (and the submit dry run) refuses on a failed check.
    SAP_HIERARCHY_CHECK_ENABLED: bool = False
    SAP_HIERARCHY_RFC: str = "ZINI_VERIFY"
    # EV_FLAG values that mean "hierarchy found", comma-separated. Confirmed by
    # Lucky's ABAP team (2026-11-19): 'X' = true, space = false.
    SAP_HIERARCHY_OK_FLAGS: str = "X"
    # Lucky's ABAP team reads the parking employee from the invoice header text
    # (HEADER_TXT -> RBKP-BKTXT, CHAR 25): characters 1-8 = the 8-digit PERNR,
    # then a space, then the header text cut to 16 characters (agreed
    # 2026-11-19). Only applied when the user's SAP id is a numeric PERNR.
    SAP_HEADER_TEXT_PERNR: bool = True

    # CORS — explicit allowlist (no wildcard). Override via env CORS_ORIGINS
    # (JSON list) to add/replace origins per environment.
    CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:8081",
    ]

    # Initial admin bootstrap (only used when internal_users table is empty).
    # Leave INITIAL_ADMIN_PASSWORD unset in real deployments to force a random,
    # logged-once password instead of a weak default.
    INITIAL_ADMIN_EMAIL: str = "admin@tmcltd.com"
    INITIAL_ADMIN_PASSWORD: str = ""

    # The fixed supplier demo OTP is NOT an env setting: it lives in the app DB
    # (app_settings.supplier_demo_otp) and admins set it under Admin → Suppliers.
    # See routers/app_settings.py.


    model_config = {"env_file": str(_ENV_FILE), "env_file_encoding": "utf-8"}


settings = Settings()
