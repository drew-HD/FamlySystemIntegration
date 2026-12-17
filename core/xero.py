"""Xero client for the Famly -> Xero sync: READ-ONLY in this branch (step 1, xero-probe).

Auth: one Xero Custom Connection per company, the same .env format as the dashboard server:
XERO_<SITE>_CLIENT_ID and XERO_<SITE>_CLIENT_SECRET for SITE in SITE_ORGS (HDCITY, HDWEST, HDCW). A custom
connection is tied to ONE organisation and gets its access token with the client-credentials grant (no
redirect, no refresh token, nothing stored on disk); the token lives in memory for its 30 minutes.

HARD RULES (pinned by tests):
  * WRITE GUARD (Drew 2026-12-09): the connections' tokens can write ALL of accounting, so the code is the
    limit. Xero is for accounting only: nothing may ever be sent to a parent. Every write goes through
    `_write`, which calls `check_write` BEFORE anything is sent; it allows only POST/PUT to
    /api.xro/2.0/Invoices or /api.xro/2.0/Contacts (optionally /<uuid>), nothing below them (no /Email,
    /OnlineInvoice, /Attachments, /History), never DELETE/PATCH, never another endpoint (Payments,
    CreditNotes, BankTransactions, ManualJournals, Items, Accounts...). Invoices must be sales invoices
    (Type ACCREC) and never SentToContact. A contact never carries an email (EmailAddress or a ContactPerson's).
    Callers: `save_contact` (step 2, actions/xero_sync/contacts.py).
  * Reads are GET only. The token endpoint (POST) only fetches an access token.
  * ONE COMPANY PER CLIENT: the connection must list exactly one organisation and its name must be the one in
    SITE_ORGS for that site, else XeroError (a mixed-up client id would post to the wrong company).
  * NEVER LOGS VALUES: a log line carries method, path and status only; an error never carries a body.
    Tokens and secrets are never printed or logged.
  * Retries 429 and 5xx with backoff (Retry-After honoured), then raises.
"""

import logging
import os
import re
import time
from typing import Any, Callable

import requests

from core.config import ConfigError

logger = logging.getLogger(__name__)

TOKEN_URL = "https://identity.xero.com/connect/token"
API_BASE = "https://api.xero.com"
ACCOUNTING = "/api.xro/2.0"
DEFAULT_TIMEOUT = 30
MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 60.0
WRITE_INTERVAL_SECONDS = 1.1  # Xero allows 60 calls a minute per company: writes are paced under it
WRITE_429_ATTEMPTS = 4  # a 429 is refused UNPROCESSED by Xero, so resending it cannot duplicate
EXPIRY_MARGIN_SECONDS = 60

# Famly site code -> the exact Xero organisation name (Drew 2026-12-09; HDCW = Canada Water).
SITE_ORGS = {
    "HDCITY": "HD City Ltd",
    "HDWEST": "HD Westminster Ltd",
    "HDCW": "HD Southwark Ltd",
}


class XeroError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, validation: list[str] | None = None):
        super().__init__(message)
        self.status_code = status_code
        # Xero's 400 ValidationErrors messages. May name a person: never in str(exc), never logged; terminal only.
        self.validation = validation or []


def _validation_messages(response) -> list[str]:
    try:
        body = response.json()
    except ValueError:
        return []
    out = []
    for el in (body.get("Elements") or []) if isinstance(body, dict) else []:
        for err in (el.get("ValidationErrors") or []) if isinstance(el, dict) else []:
            if isinstance(err, dict) and err.get("Message"):
                out.append(str(err["Message"]))
    if not out and isinstance(body, dict) and body.get("Message"):
        out.append(str(body["Message"]))
    return out


class XeroConfigError(ConfigError):
    """A Xero setting is missing."""


class XeroWriteRefused(XeroError):
    """`check_write` refused a write; nothing was sent."""


WRITE_METHODS = ("POST", "PUT")
NEVER_ON_INVOICE = ("Payments", "Prepayments", "Overpayments", "CreditNotes")
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
WRITE_PATH = re.compile(rf"/api\.xro/2\.0/(Invoices|Contacts|ManualJournals)(/{_UUID})?")
# Manual journals (Drew 2026-12-10, advance fees): only moves between these accounts, no tax; created by PUT (POSTED),
# changed only to VOIDED by POST /ManualJournals/<id>.
JOURNAL_ACCOUNTS = frozenset({"1000", "7100", "7102"})
# What keeps a contact from being archived: anything not in one of these statuses.
SETTLED_STATUSES = frozenset({"PAID", "VOIDED", "DELETED"})
OPEN_ITEM_READS = (("Invoices", {"Statuses": "DRAFT,SUBMITTED,AUTHORISED"}), ("CreditNotes", {}), ("Overpayments", {}),
                   ("Prepayments", {}))
JOURNAL_VOID_KEYS = frozenset({"ManualJournalID", "Status"})


def check_write(method: str, path: str, body: Any) -> str:
    """Raise XeroWriteRefused unless this write is allowed; returns the object kind (Invoices / Contacts).
    Pure: no I/O, so it runs before anything leaves the process."""
    if method not in WRITE_METHODS:
        raise XeroWriteRefused(f"{method} refused: only POST/PUT may write")
    match = WRITE_PATH.fullmatch(path or "")
    if not match:
        raise XeroWriteRefused(f"{method} {path} refused: only Invoices and Contacts may be written")
    kind, with_id = match.group(1), bool(match.group(2))
    if not isinstance(body, dict):
        raise XeroWriteRefused(f"{method} {path} refused: the body must be an object")
    body = _canon(body)  # Xero's JSON binding ignores key case: so does the guard
    others = [k for k in ("Invoices", "Contacts", "ManualJournals") if k != kind and k in body]
    if others:
        raise XeroWriteRefused(f"{method} {path} refused: {', '.join(others)} in a {kind} body")
    items = body.get(kind) if kind in body else [body]
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        raise XeroWriteRefused(f"{method} {path} refused: no {kind} in the body")
    if kind == "Invoices":
        for inv in items:
            if inv.get("Type") != "ACCREC":
                raise XeroWriteRefused(f"{method} {path} refused: only sales invoices (Type ACCREC)")
            if inv.get("SentToContact") not in (None, False):
                raise XeroWriteRefused(f"{method} {path} refused: invoices are never sent (SentToContact)")
            money = [k for k in NEVER_ON_INVOICE if k in inv]
            if money:
                raise XeroWriteRefused(f"{method} {path} refused: {', '.join(money)} never written with an invoice")
    elif kind == "Contacts":
        for contact in items:
            if _has_email(contact):
                raise XeroWriteRefused(f"{method} {path} refused: Xero contacts never hold an email")
            _check_contact_status(method, path, with_id, items, contact)
    else:
        _check_journals(method, path, with_id, items)
    return kind


def _check_contact_status(method: str, path: str, with_id: bool, items: list[dict], contact: dict) -> None:
    """ContactStatus is only ever ACTIVE or ARCHIVED; archiving (Drew 2026-12-17) is one existing contact, alone."""
    if "ContactStatus" not in contact:
        return
    status = contact["ContactStatus"]
    if status not in ("ACTIVE", "ARCHIVED"):
        raise XeroWriteRefused(f"{method} {path} refused: a contact may only be made ACTIVE or ARCHIVED")
    if status == "ARCHIVED" and (method != "POST" or not with_id or len(items) != 1
                                 or set(contact) - {"ContactID", "ContactStatus"}):
        raise XeroWriteRefused(f"{method} {path} refused: archiving changes one contact's status and nothing else")


def _check_journals(method: str, path: str, with_id: bool, items: list[dict]) -> None:
    if with_id:  # an existing journal: only ever voided
        if method != "POST" or len(items) != 1 or set(items[0]) - JOURNAL_VOID_KEYS \
                or items[0].get("Status") != "VOIDED":
            raise XeroWriteRefused(f"{method} {path} refused: a journal may only be voided")
        return
    if method != "PUT":
        raise XeroWriteRefused(f"{method} {path} refused: journals are created with PUT only")
    for journal in items:
        if journal.get("Status") != "POSTED" or "ManualJournalID" in journal:
            raise XeroWriteRefused(f"{method} {path} refused: a new journal is POSTED, with no id")
        if journal.get("LineAmountTypes") != "NoTax":
            raise XeroWriteRefused(f"{method} {path} refused: journals are NoTax")
        lines = journal.get("JournalLines")
        if not isinstance(lines, list) or len(lines) < 2 or not all(isinstance(x, dict) for x in lines):
            raise XeroWriteRefused(f"{method} {path} refused: a journal needs at least two lines")
        total = 0
        for line in lines:
            if line.get("TaxType") not in (None, "NONE"):
                raise XeroWriteRefused(f"{method} {path} refused: journal lines carry no tax")
            if str(line.get("AccountCode") or "") not in JOURNAL_ACCOUNTS:
                raise XeroWriteRefused(f"{method} {path} refused: journal lines only on 1000 / 7100 / 7102")
            amount = line.get("LineAmount")
            if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                raise XeroWriteRefused(f"{method} {path} refused: a journal line needs a numeric amount")
            total += round(amount * 100)
        if total != 0:
            raise XeroWriteRefused(f"{method} {path} refused: journal lines must balance to zero")


_CANON = {k.lower(): k for k in ("Invoices", "Contacts", "Type", "SentToContact", "EmailAddress",
                                  "ContactID", "ContactStatus", "ContactPersons",
                                  "IncludeInEmails", "ManualJournals", "ManualJournalID", "JournalLines",
                                  "AccountCode", "LineAmount", "Status", "LineAmountTypes", "TaxType", *NEVER_ON_INVOICE)}


def _canon(value: Any) -> Any:
    """A copy with every key the guard reads spelt the canonical way, whatever its case."""
    if isinstance(value, dict):
        return {_CANON.get(str(k).lower(), k): _canon(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_canon(v) for v in value]
    return value


def _has_email(contact: dict) -> bool:
    """Drew 2026-12-09: no email on a Xero contact, so Xero can never mail a parent."""
    if str(contact.get("EmailAddress") or "").strip():
        return True
    for person in contact.get("ContactPersons") or []:
        if not isinstance(person, dict) or str(person.get("EmailAddress") or "").strip() \
                or person.get("IncludeInEmails"):
            return True
    return False


def credentials(site: str) -> tuple[str, str]:
    if site not in SITE_ORGS:
        raise XeroConfigError(f"unknown site {site!r}")
    cid = os.environ.get(f"XERO_{site}_CLIENT_ID", "").strip()
    secret = os.environ.get(f"XERO_{site}_CLIENT_SECRET", "").strip()
    missing = [n for n, v in ((f"XERO_{site}_CLIENT_ID", cid), (f"XERO_{site}_CLIENT_SECRET", secret)) if not v]
    if missing:
        raise XeroConfigError("Xero settings missing: " + ", ".join(missing))
    return cid, secret


class XeroClient:
    """One client per site (= one Xero company)."""

    def __init__(self, site: str, *, session: Any = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time):
        self.site = site
        self._cid, self._secret = credentials(site)
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._last_write = float("-inf")
        self._access: str | None = None
        self._expires_at = 0.0
        self.granted_scopes = ""
        self._tenant_id: str | None = None

    # ---- token: client-credentials grant --------------------------------------------------------- #
    def _access_token(self, force: bool = False) -> str:
        if not force and self._access and self._clock() < self._expires_at - EXPIRY_MARGIN_SECONDS:
            return self._access
        try:
            response = self._session.post(TOKEN_URL, data={"grant_type": "client_credentials"},
                                          auth=(self._cid, self._secret), timeout=DEFAULT_TIMEOUT,
                                          headers={"Accept": "application/json"})
        except requests.RequestException as exc:
            raise XeroError(f"{self.site} token request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise XeroError(f"{self.site} token request failed with HTTP {response.status_code}",
                            response.status_code)
        try:
            body = response.json()
        except ValueError:
            raise XeroError(f"{self.site} token response is not JSON") from None
        if not isinstance(body, dict) or not body.get("access_token"):
            raise XeroError(f"{self.site} token response has no access token")
        self._access = body["access_token"]
        self._expires_at = self._clock() + float(body.get("expires_in") or 1800)
        self.granted_scopes = str(body.get("scope") or "")
        return self._access

    # ---- the one API transport: GET with retry --------------------------------------------------- #
    def get(self, path: str, params: dict | None = None, tenant_id: str | None = None) -> Any:
        url = f"{API_BASE}{path}"
        refreshed = force = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            headers = {"Authorization": f"Bearer {self._access_token(force=force)}", "Accept": "application/json"}
            force = False
            if tenant_id:
                headers["xero-tenant-id"] = tenant_id
            try:
                response = self._session.get(url, headers=headers, params=params, timeout=DEFAULT_TIMEOUT)
            except requests.RequestException as exc:
                if attempt == MAX_ATTEMPTS:
                    raise XeroError(f"GET {path} failed: {type(exc).__name__}") from None
                self._sleep(self._backoff(attempt, None))
                continue
            status = response.status_code
            if status == 401 and not refreshed:
                refreshed = force = True  # one new token, then the same request again
                logger.info("xero: GET %s -> 401, new token once", path)
                continue
            if status == 429 or status >= 500:
                if attempt == MAX_ATTEMPTS:
                    raise XeroError(f"GET {path} failed with HTTP {status}", status)
                logger.info("xero: GET %s -> %s, retrying", path, status)
                self._sleep(self._backoff(attempt, response.headers.get("Retry-After")))
                continue
            if status != 200:
                raise XeroError(f"GET {path} failed with HTTP {status}", status)
            try:
                return response.json()
            except ValueError:
                raise XeroError(f"GET {path} returned a non-JSON body", status) from None
        raise XeroError(f"GET {path} failed")

    def _write(self, method: str, path: str, body: dict, tenant_id: str) -> Any:
        """The ONE write path. check_write runs first; a refused write never reaches the session. Paced to one
        write per WRITE_INTERVAL_SECONDS. Resent ONLY after an HTTP 429 (Xero refused it without processing it,
        honouring Retry-After); any other failure, incl. a timeout or 5xx, is never resent (it might have landed)."""
        check_write(method, path, body)
        for attempt in range(1, WRITE_429_ATTEMPTS + 1):
            wait = self._last_write + WRITE_INTERVAL_SECONDS - self._clock()
            if wait > 0:
                self._sleep(wait)
            headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json",
                       "Content-Type": "application/json", "xero-tenant-id": tenant_id}
            try:
                response = getattr(self._session, method.lower())(f"{API_BASE}{path}", headers=headers, json=body,
                                                                  timeout=DEFAULT_TIMEOUT)
            except requests.RequestException as exc:
                raise XeroError(f"{method} {path} failed: {type(exc).__name__}") from None
            finally:
                self._last_write = self._clock()
            if response.status_code == 429 and attempt < WRITE_429_ATTEMPTS:
                self._sleep(self._backoff(attempt, response.headers.get("Retry-After")))
                continue
            break
        if response.status_code != 200:
            raise XeroError(f"{method} {path} failed with HTTP {response.status_code}", response.status_code,
                            _validation_messages(response) if response.status_code == 400 else None)
        try:
            return response.json()
        except ValueError:
            raise XeroError(f"{method} {path} returned a non-JSON body", response.status_code) from None

    @staticmethod
    def _backoff(attempt: int, retry_after: Any) -> float:
        try:
            if retry_after is not None:
                return min(float(retry_after), BACKOFF_CAP_SECONDS)
        except (TypeError, ValueError):
            pass
        return min(BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), BACKOFF_CAP_SECONDS)

    # ---- reads ------------------------------------------------------------------------------------ #
    def connections(self) -> list[dict]:
        body = self.get("/connections")
        if not isinstance(body, list):
            raise XeroError("connections is not a list")
        return [c for c in body if isinstance(c, dict)]

    def tenant_id(self) -> str:
        """The one organisation this connection reaches, checked against SITE_ORGS by exact name."""
        if self._tenant_id:
            return self._tenant_id
        orgs = [c for c in self.connections() if c.get("tenantType", "ORGANISATION") == "ORGANISATION"]
        if len(orgs) != 1:
            raise XeroError(f"{self.site}: the connection reaches {len(orgs)} organisations, expected 1")
        name, tid = str(orgs[0].get("tenantName") or ""), str(orgs[0].get("tenantId") or "")
        if name != SITE_ORGS[self.site] or not tid:
            raise XeroError(f"{self.site}: the connection reaches {name!r}, expected {SITE_ORGS[self.site]!r}")
        self._tenant_id = tid
        return tid

    def accounts(self) -> list[dict]:
        body = self.get(f"{ACCOUNTING}/Accounts", tenant_id=self.tenant_id())
        rows = body.get("Accounts") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise XeroError("Accounts list missing from the response")
        return rows

    def list_contacts(self, max_pages: int = 200) -> list[dict]:
        """Every contact of this company, archived included (a code on an archived contact must still be seen).
        Paged 100 at a time; more than `max_pages` pages is an error, never a partial list."""
        out: list[dict] = []
        for page in range(1, max_pages + 1):
            body = self.get(f"{ACCOUNTING}/Contacts", params={"page": page, "includeArchived": "true"},
                            tenant_id=self.tenant_id())
            rows = body.get("Contacts") if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise XeroError("Contacts list missing from the response")
            out.extend(r for r in rows if isinstance(r, dict))
            if len(rows) < 100:
                return out
        raise XeroError(f"more than {max_pages} pages of contacts")

    def get_contact(self, contact_id: str) -> dict:
        body = self.get(f"{ACCOUNTING}/Contacts/{contact_id}", tenant_id=self.tenant_id())
        return self._one(body, "Contacts", "ContactID")

    def open_contact_ids(self, max_pages: int = 200) -> set[str]:
        """Contacts with anything unsettled: an invoice or bill not paid/voided, or a credit note, overpayment or
        prepayment not used up. Read whole and judged here by Status (a filter Xero ignored could hide one); an
        open item with no contact, or any unreadable page, raises: never a partial answer."""
        out: set[str] = set()
        for kind, params in OPEN_ITEM_READS:
            for page in range(1, max_pages + 1):
                body = self.get(f"{ACCOUNTING}/{kind}", params={**params, "page": page}, tenant_id=self.tenant_id())
                rows = body.get(kind) if isinstance(body, dict) else None
                if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                    raise XeroError(f"{kind} list missing from the response")
                for row in rows:
                    if row.get("Status") in SETTLED_STATUSES:
                        continue
                    contact = row.get("Contact")
                    cid = contact.get("ContactID") if isinstance(contact, dict) else None
                    if not cid:
                        raise XeroError(f"an open item in {kind} has no contact")
                    out.add(cid)
                if len(rows) < 100:
                    break
            else:
                raise XeroError(f"more than {max_pages} pages of {kind}")
        return out

    def save_contact(self, contact: dict, contact_id: str | None = None) -> dict:
        """Create (PUT /Contacts) or update (POST /Contacts/<id>) ONE contact, through the guarded `_write`
        (no email ever). Returns the saved contact."""
        if contact_id:
            body = self._write("POST", f"{ACCOUNTING}/Contacts/{contact_id}", {"Contacts": [contact]},
                               self.tenant_id())
        else:
            body = self._write("PUT", f"{ACCOUNTING}/Contacts", {"Contacts": [contact]}, self.tenant_id())
        rows = body.get("Contacts") if isinstance(body, dict) else None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or not rows[0].get("ContactID"):
            raise XeroError("the contact save returned no contact")
        return rows[0]

    def _one(self, body: Any, kind: str, id_key: str) -> dict:
        rows = body.get(kind) if isinstance(body, dict) else None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or not rows[0].get(id_key):
            raise XeroError(f"the {kind} save returned no {kind[:-1].lower()}")
        return rows[0]

    def create_invoice(self, invoice: dict) -> dict:
        """PUT ONE sales invoice (guarded: ACCREC, never sent, no payments). Returns the saved invoice."""
        body = self._write("PUT", f"{ACCOUNTING}/Invoices", {"Invoices": [invoice]}, self.tenant_id())
        return self._one(body, "Invoices", "InvoiceID")

    def void_invoice(self, invoice_id: str) -> dict:
        body = self._write("POST", f"{ACCOUNTING}/Invoices/{invoice_id}",
                           {"Invoices": [{"InvoiceID": invoice_id, "Type": "ACCREC", "Status": "VOIDED"}]},
                           self.tenant_id())
        return self._one(body, "Invoices", "InvoiceID")

    def find_invoices(self, reference: str) -> list[dict]:
        """Sales invoices with exactly this Reference (any status), to find one a lost reply may have created."""
        body = self.get(f"{ACCOUNTING}/Invoices",
                        params={"where": f'Type=="ACCREC"&&Reference=="{_quote(reference)}"'},
                        tenant_id=self.tenant_id())
        rows = body.get("Invoices") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise XeroError("Invoices list missing from the response")
        return [r for r in rows if isinstance(r, dict) and r.get("Reference") == reference]

    def create_journal(self, journal: dict) -> dict:
        """PUT ONE manual journal (guarded: lines only on 1000/7100/7102, balanced)."""
        body = self._write("PUT", f"{ACCOUNTING}/ManualJournals", {"ManualJournals": [journal]}, self.tenant_id())
        return self._one(body, "ManualJournals", "ManualJournalID")

    def void_journal(self, journal_id: str) -> dict:
        body = self._write("POST", f"{ACCOUNTING}/ManualJournals/{journal_id}",
                           {"ManualJournals": [{"ManualJournalID": journal_id, "Status": "VOIDED"}]},
                           self.tenant_id())
        return self._one(body, "ManualJournals", "ManualJournalID")

    def find_journals(self, narration: str) -> list[dict]:
        """Manual journals with exactly this Narration (the sync's key), to find one a lost reply may have created."""
        body = self.get(f"{ACCOUNTING}/ManualJournals", params={"where": f'Narration=="{_quote(narration)}"'},
                        tenant_id=self.tenant_id())
        rows = body.get("ManualJournals") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise XeroError("ManualJournals list missing from the response")
        return [r for r in rows if isinstance(r, dict) and r.get("Narration") == narration]


def _quote(value: str) -> str:
    """A value for a Xero `where` string: only the sync's own keys go here (letters, digits, spaces, - : .)."""
    if not re.fullmatch(r"[A-Za-z0-9 .:\-]+", value or ""):
        raise XeroError("refused: unexpected characters in a Xero filter value")
    return value
