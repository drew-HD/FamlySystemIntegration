"""Receive one Famly webhook for a nursery site.

Every request for a known site is recorded as shapes only (probe.py). Then Famly's signature
(X-Famly-Hmac) is checked: a bad or missing one is 401 and nothing is queued. With FAMLY_SYNC_MODE
dry or live a verified event is queued by id (store.py); off (the default) only records.
"""

import hashlib
import json
import logging
import os

from . import probe, store

logger = logging.getLogger(__name__)
MODES = ("off", "dry", "live")


def sync_mode() -> str:
    mode = os.environ.get("FAMLY_SYNC_MODE", "off").strip().lower() or "off"
    if mode not in MODES:
        logger.warning("FAMLY_SYNC_MODE=%r not recognised; treated as off", mode)
        return "off"
    return mode


def _id(value):
    return value if isinstance(value, str) and probe._ID_VALUE.match(value) else None


def _event_fields(raw: bytes) -> dict | None:
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    word = lambda v: v if isinstance(v, str) and probe._EVENT_VALUE.match(v) else None  # noqa: E731
    return {
        "event_id": _id(body.get("eventId")) or "sha256:" + hashlib.sha256(raw).hexdigest(),
        "object_type": word(body.get("objectType")),
        "operation": word(body.get("operation")),
        "child_id": _id(data.get("childId")),
        "contact_id": _id(data.get("contactId")),
    }


def handle(site: str, headers: dict, raw: bytes) -> int:
    """HTTP status: 404 unknown site, 401 bad signature, 400 unreadable body, 500 queue failure, else 200."""
    site = (site or "").strip().lower()
    secret = probe.load_secrets().get(site)
    if not secret:
        logger.warning("FAMLY WEBHOOK unknown site (not in FAMLY_WEBHOOK_SECRETS)")
        return 404
    try:
        line = probe.record(site, headers, raw, secret)
        probe.write(line)
        logger.info("FAMLY WEBHOOK site=%s event=%s ids=%s signature=%s",
                    site, line["event"], line["ids"], line["signature"]["scheme"])
    except Exception as exc:  # noqa: BLE001 - recording must never fail the request
        logger.error("FAMLY WEBHOOK record failed site=%s error=%s", site, type(exc).__name__)

    if not probe.verify(headers, raw, secret):
        logger.warning("FAMLY WEBHOOK rejected: bad or missing X-Famly-Hmac site=%s", site)
        return 401
    mode = sync_mode()
    if mode == "off":
        return 200
    fields = _event_fields(raw)
    if fields is None:
        logger.warning("FAMLY WEBHOOK body not a JSON object site=%s", site)
        return 400
    try:
        queued = store.enqueue(site=site, **fields)
    except Exception as exc:  # noqa: BLE001 - 500 so Famly resends; the event id drops a duplicate
        logger.error("FAMLY WEBHOOK queue failed site=%s error=%s", site, type(exc).__name__)
        return 500
    logger.info("FAMLY SYNC %s site=%s event=%s.%s child=%s contact=%s mode=%s",
                "queued" if queued else "duplicate", site, fields["object_type"], fields["operation"],
                fields["child_id"], fields["contact_id"], mode)
    return 200
