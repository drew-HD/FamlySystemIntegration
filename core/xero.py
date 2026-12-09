"""Xero client for the Famly -> Xero sync: READ-ONLY in this branch (step 1, xero-probe).

OAuth2 (Xero "web app"): XERO_CLIENT_ID, XERO_CLIENT_SECRET, XERO_REDIRECT_URI, XERO_SCOPES (optional).
`xero-auth` does the one-time consent and stores the tokens in XERO_TOKEN_PATH (default
var/xero_tokens.json, gitignored, mode 0600). Xero refresh tokens are SINGLE USE: every refresh writes the
new pair atomically (temp file + os.replace) while holding an exclusive file lock, so two processes never
spend the same refresh token.

HARD RULES (pinned by tests):
  * `XeroClient` IS READ ONLY: the only API method it sends is GET. The token endpoint (POST) is the one
    other call, and it only exchanges or refreshes tokens.
  * NEVER LOGS VALUES: a log line carries method, path and status only; an error never carries a body.
    Tokens are never printed or logged.
  * Retries 429 and 5xx with backoff (Retry-After honoured), then raises.
"""

import base64
import fcntl
import json
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

import requests

from core.config import ConfigError

logger = logging.getLogger(__name__)

AUTHORIZE_URL = "https://login.xero.com/identity/connect/authorize"
TOKEN_URL = "https://identity.xero.com/connect/token"
API_BASE = "https://api.xero.com"
ACCOUNTING = "/api.xro/2.0"
# Write scopes are requested now so one consent covers the later steps; this client still only GETs.
# Apps made after Xero's granular-scope change may need e.g. accounting.invoices: set XERO_SCOPES.
DEFAULT_SCOPES = "offline_access accounting.settings.read accounting.contacts accounting.transactions"
DEFAULT_TOKEN_PATH = Path("var/xero_tokens.json")
DEFAULT_TIMEOUT = 30
MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 60.0
EXPIRY_MARGIN_SECONDS = 60

# Famly site code -> the exact Xero organisation name (Drew 2026-12-09). Resolved against /connections by
# exact name: a renamed or missing organisation is an error, never a guess.
SITE_ORGS = {
    "HDCITY": "HD City Ltd",
    "HDWEST": "HD Westminster Ltd",
    "HDCW": "HD Southwark Ltd",
}


class XeroError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class XeroConfigError(ConfigError):
    """A Xero setting or the stored tokens are missing."""


def settings() -> dict:
    values = {
        "client_id": os.environ.get("XERO_CLIENT_ID", "").strip(),
        "client_secret": os.environ.get("XERO_CLIENT_SECRET", "").strip(),
        "redirect_uri": os.environ.get("XERO_REDIRECT_URI", "").strip(),
        "scopes": os.environ.get("XERO_SCOPES", "").strip() or DEFAULT_SCOPES,
    }
    missing = [k for k in ("client_id", "client_secret", "redirect_uri") if not values[k]]
    if missing:
        raise XeroConfigError("Xero settings missing: " + ", ".join(f"XERO_{k.upper()}" for k in missing))
    return values


def token_path() -> Path:
    return Path(os.environ.get("XERO_TOKEN_PATH", "").strip() or DEFAULT_TOKEN_PATH)


def authorize_url(cfg: dict, state: str) -> str:
    return AUTHORIZE_URL + "?" + urlencode({
        "response_type": "code", "client_id": cfg["client_id"], "redirect_uri": cfg["redirect_uri"],
        "scope": cfg["scopes"], "state": state})


class TokenStore:
    """The token file plus its lock file. `locked()` holds an exclusive (blocking) lock."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path or token_path())
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def read(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            raise XeroConfigError("no Xero tokens stored: run `python main.py xero-auth`") from None
        except (OSError, ValueError):
            raise XeroConfigError("the Xero token file cannot be read") from None
        if not isinstance(data, dict) or not data.get("refresh_token"):
            raise XeroConfigError("the Xero token file has no refresh token: run xero-auth again")
        return data

    def write(self, data: dict) -> None:
        """Atomic: a crash leaves the old file or the new one, never half of one."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.unlink(missing_ok=True)  # a leftover temp file would keep its old mode
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)


def _token_request(session, cfg: dict, form: dict) -> dict:
    basic = base64.b64encode(f"{cfg['client_id']}:{cfg['client_secret']}".encode()).decode()
    try:
        response = session.post(TOKEN_URL, data=form, timeout=DEFAULT_TIMEOUT,
                                headers={"Authorization": f"Basic {basic}", "Accept": "application/json"})
    except requests.RequestException as exc:
        raise XeroError(f"token request failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise XeroError(f"token request failed with HTTP {response.status_code}", response.status_code)
    try:
        body = response.json()
    except ValueError:
        raise XeroError("token response is not JSON") from None
    if not isinstance(body, dict) or not body.get("access_token") or not body.get("refresh_token"):
        raise XeroError("token response has no access or refresh token")
    return body


def _stored(body: dict, now: float) -> dict:
    return {"access_token": body["access_token"], "refresh_token": body["refresh_token"],
            "expires_at": now + float(body.get("expires_in") or 1800), "scope": body.get("scope", "")}


def exchange_code(code: str, *, store: TokenStore | None = None, session=None, cfg: dict | None = None,
                  clock: Callable[[], float] = time.time) -> None:
    """xero-auth: swap the one-time consent code for tokens and store them."""
    cfg = cfg or settings()
    store = store or TokenStore()
    session = session or requests.Session()
    body = _token_request(session, cfg, {"grant_type": "authorization_code", "code": code,
                                         "redirect_uri": cfg["redirect_uri"]})
    with store.locked():
        store.write(_stored(body, clock()))


class XeroClient:
    def __init__(self, *, store: TokenStore | None = None, session: Any = None, cfg: dict | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self._cfg = cfg or settings()
        self._store = store or TokenStore()
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._access: str | None = None
        self._expires_at = 0.0

    # ---- tokens ---------------------------------------------------------------------------------- #
    def _access_token(self, force: bool = False) -> str:
        if not force and self._access and self._clock() < self._expires_at - EXPIRY_MARGIN_SECONDS:
            return self._access
        with self._store.locked():
            data = self._store.read()  # re-read under the lock: another process may have refreshed already
            if force or self._clock() >= float(data.get("expires_at") or 0) - EXPIRY_MARGIN_SECONDS:
                body = _token_request(self._session, self._cfg,
                                      {"grant_type": "refresh_token", "refresh_token": data["refresh_token"]})
                data = _stored(body, self._clock())
                self._store.write(data)
                logger.info("xero: access token refreshed")
        self._access, self._expires_at = data["access_token"], float(data["expires_at"])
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
                refreshed = force = True  # one forced refresh, then the same request again
                logger.info("xero: GET %s -> 401, refreshing the token once", path)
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

    def accounts(self, tenant_id: str) -> list[dict]:
        body = self.get(f"{ACCOUNTING}/Accounts", tenant_id=tenant_id)
        rows = body.get("Accounts") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise XeroError("Accounts list missing from the response")
        return rows


def resolve_tenants(connections: list[dict]) -> dict:
    """site code -> tenant id, by exact organisation name. Raises XeroError listing what is missing or
    ambiguous: never picks one of two same-named organisations."""
    by_name: dict[str, list[str]] = {}
    for c in connections:
        if c.get("tenantType", "ORGANISATION") == "ORGANISATION":
            by_name.setdefault(str(c.get("tenantName") or ""), []).append(str(c.get("tenantId") or ""))
    out, problems = {}, []
    for site, name in SITE_ORGS.items():
        ids = [i for i in by_name.get(name, []) if i]
        if len(ids) == 1:
            out[site] = ids[0]
        else:
            problems.append(f"{site} ({name}): {'not connected' if not ids else 'connected more than once'}")
    if problems:
        raise XeroError("Xero organisations not resolved: " + "; ".join(problems))
    return out
