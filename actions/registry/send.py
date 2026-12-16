"""registry-send: the nightly list of Famly child ids and their HubSpot deal ids, sent to the KPI dashboard server.

IDS AND CODES ONLY (Drew 2026-12-16): Famly child id, nursery code, deal ids and deal types. Never a name, date of
birth, URN or email. The whole list every time, so the dashboard replaces its copy and a missed night mends itself.

Request: POST, JSON {version, generatedAt, refreshedAt, count, children: [{famlyChildId, site, deals: [{dealId,
kind}]}]}, headers X-Registry-Timestamp (unix seconds) and X-Registry-Signature: "sha256=" + hex HMAC-SHA256 of
"<timestamp>.<body>" with REGISTRY_SEND_SECRET. The answer must be 2xx with {"children": <count>}: anything else is
a failure. A repeat is harmless (a full replace), so a timeout, 429 or 5xx is tried again, TRIES in all.

Nothing is sent when the last refresh is missing or older than MAX_AGE_HOURS, or the list is empty. A child Famly no
longer had at the last refresh is left out.
"""

import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests

from . import refresh, store

logger = logging.getLogger(__name__)

VERSION = 1
TRIES = 3
WAIT_SECONDS = 20
TIMEOUT = 30
MAX_AGE_HOURS = 36
MIN_SECRET = 32


class SendRefused(Exception):
    """Nothing was accepted by the dashboard. `code` is a short code (never a response body)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def live() -> bool:
    return os.environ.get("REGISTRY_SEND_MODE", "").strip().lower() == "live"


def settings() -> tuple[str, str]:
    url, secret = (os.environ.get(k, "").strip() for k in ("REGISTRY_SEND_URL", "REGISTRY_SEND_SECRET"))
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise SendRefused("url_not_https")
    if len(secret) < MIN_SECRET:
        raise SendRefused("secret_missing_or_short")
    return url, secret


def build(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    try:
        last = json.loads(refresh.last_path().read_text(encoding="utf-8"))
        refreshed, gone = datetime.fromisoformat(last["refreshedAt"]), set(last["gone"])
        old = now - refreshed > timedelta(hours=MAX_AGE_HOURS)
    except (OSError, ValueError, KeyError, TypeError):
        raise SendRefused("no_refresh_record") from None
    if old:
        raise SendRefused("refresh_too_old")
    unheld = gone | store.excluded_ids()
    children = [row for row in store.id_rows() if row["famlyChildId"] not in unheld]
    if not children:
        raise SendRefused("empty_registry")
    return {"version": VERSION, "generatedAt": now.isoformat(), "refreshedAt": refreshed.isoformat(),
            "count": len(children), "children": children}


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def _attempt(post, url: str, secret: str, body: bytes, count: int) -> tuple[str | None, bool]:
    """(None, False) when accepted, else (code, worth another try)."""
    timestamp = str(int(time.time()))
    try:
        # no redirects: a redirected POST could lose its body or go to another host
        response = post(url, data=body, timeout=TIMEOUT, allow_redirects=False, headers={
            "Content-Type": "application/json", "X-Registry-Timestamp": timestamp,
            "X-Registry-Signature": sign(secret, timestamp, body)})
    except requests.RequestException as exc:
        return type(exc).__name__, True
    status = response.status_code
    if not 200 <= status < 300:
        return f"http_{status}", status == 429 or status >= 500
    try:
        stored = response.json()["children"]
    except (ValueError, KeyError, TypeError):
        return "answer_not_understood", False
    return (None, False) if stored == count else ("count_differs", False)


def send(payload: dict, *, post=requests.post, sleep=time.sleep) -> int:
    """Send it; the number of tries it took. Raises SendRefused."""
    url, secret = settings()
    body = json.dumps(payload, separators=(",", ":")).encode()
    for attempt in range(1, TRIES + 1):
        code, again = _attempt(post, url, secret, body, payload["count"])
        if code is None:
            logger.info("registry-send: accepted children=%d tries=%d", payload["count"], attempt)
            return attempt
        logger.warning("registry-send: try %d failed code=%s", attempt, code)
        if not again:
            break
        if attempt < TRIES:
            sleep(WAIT_SECONDS)
    raise SendRefused(code)
