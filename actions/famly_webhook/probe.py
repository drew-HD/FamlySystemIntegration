"""Record one Famly webhook request as shapes only (see the package docstring).

FAMLY_WEBHOOK_SECRETS (.env): `site=secret,site=secret`, one webhook per nursery. The site is the
last path segment of the webhook URL (/famly/webhook/<site>).
"""

import base64
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

REPORTS = Path(__file__).resolve().parents[2] / "reports" / "famly_webhooks"

# Values kept from the body: event-type keys, and ids that look like a UUID or a plain number.
EVENT_KEYS = {"type", "event", "eventtype", "event_type", "topic", "action"}
_ID_KEY = re.compile(r"(^id$|Id$|_id$|ID$)")
_ID_VALUE = re.compile(r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|\d{1,20})$")
_EVENT_VALUE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,60}$")
_MAX_PATHS = 300


def load_secrets(raw: str | None = None) -> dict[str, str]:
    """{site: secret} from FAMLY_WEBHOOK_SECRETS. Sites are lower-cased; blank entries skipped."""
    raw = os.environ.get("FAMLY_WEBHOOK_SECRETS", "") if raw is None else raw
    out = {}
    for part in raw.split(","):
        site, sep, secret = part.partition("=")
        site, secret = site.strip().lower(), secret.strip()
        if sep and site and secret:
            out[site] = secret
    return out


def _candidates(raw: bytes, secret: str) -> dict[str, str]:
    key = secret.encode("utf-8")
    out = {"plain_secret": secret}
    for algo in ("sha256", "sha1"):
        digest = hmac.new(key, raw, getattr(hashlib, algo)).digest()
        out[f"hmac_{algo}_hex"] = digest.hex()
        out[f"hmac_{algo}_base64"] = base64.b64encode(digest).decode("ascii")
    return out


def _header_values(value: str) -> list[str]:
    """The header value as sent, without a `sha256=` style prefix, and each comma part (t=...,v1=...)."""
    vals = [value.strip()]
    for part in value.split(","):
        part = part.strip()
        if "=" in part:
            vals.append(part.split("=", 1)[1].strip())
        if part.lower().startswith("bearer "):
            vals.append(part[7:].strip())
    return [v for v in vals if v]


def signature_verdict(headers: dict, raw: bytes, secret: str) -> dict:
    """Which header (name only) and which scheme matches the site's secret, or "no_match"."""
    cands = _candidates(raw, secret)
    for name, value in headers.items():
        for v in _header_values(str(value)):
            for scheme, expected in cands.items():
                if hmac.compare_digest(v.encode("utf-8"), expected.encode("utf-8")):
                    return {"scheme": scheme, "header": name}
    return {"scheme": "no_match", "header": None}


def _type(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    return "object"


def body_shape(obj) -> dict:
    """Key paths with value types, id-like values, and the event type. No other values."""
    paths, ids, events = [], {}, []

    def walk(node, path):
        if len(paths) >= _MAX_PATHS:
            return
        if isinstance(node, dict):
            for key, val in node.items():
                p = f"{path}.{key}" if path else str(key)
                paths.append(f"{p}:{_type(val)}")
                if isinstance(val, (str, int)) and not isinstance(val, bool):
                    sval = str(val)
                    if _ID_KEY.search(str(key)) and _ID_VALUE.match(sval):
                        ids.setdefault(p, sval)
                    elif str(key).lower() in EVENT_KEYS and isinstance(val, str) and _EVENT_VALUE.match(val):
                        events.append(val)
                walk(val, p)
        elif isinstance(node, list):
            for item in node[:3]:
                walk(item, f"{path}[]")

    walk(obj, "")
    event = events[0] if events else None
    if isinstance(obj, dict):
        kind, op = obj.get("objectType"), obj.get("operation")
        if all(isinstance(v, str) and _EVENT_VALUE.match(v) for v in (kind, op)):
            event = f"{kind}.{op}"
    return {"paths": sorted(set(paths)), "ids": ids, "event": event}


def verify(headers: dict, raw: bytes, secret: str) -> bool:
    """Famly's signature: X-Famly-Hmac = hex HMAC-SHA256 of the raw body with the site's secret."""
    sent = next((str(v) for k, v in headers.items() if k.lower() == "x-famly-hmac"), "").strip().lower()
    expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return bool(sent) and hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))


def record(site: str, headers: dict, raw: bytes, secret: str, now: datetime | None = None) -> dict:
    """Build the shapes-only line for one request."""
    now = now or datetime.now(timezone.utc)
    try:
        shape = body_shape(json.loads(raw.decode("utf-8")))
        body_kind = "json"
    except (UnicodeDecodeError, ValueError):
        shape, body_kind = {"paths": [], "ids": {}, "event": None}, "not_json"
    return {
        "received_at": now.isoformat(timespec="seconds"),
        "site": site,
        "header_names": sorted(headers.keys()),
        "signature": signature_verdict(headers, raw, secret),
        "body_kind": body_kind,
        "body_bytes": len(raw),
        **shape,
    }


def write(line: dict, folder: Path | None = None) -> Path:
    folder = folder or REPORTS
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{line['received_at'][:10]}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, sort_keys=True) + "\n")
    return path


def summarise(folder: Path | None = None, day: str | None = None) -> dict:
    """Read-only summary of the recorded lines: requests per site and event, schemes, paths seen."""
    folder = folder or REPORTS
    files = sorted(folder.glob(f"{day or '*'}.jsonl")) if folder.exists() else []
    sites: dict = {}
    for f in files:
        for text in f.read_text(encoding="utf-8").splitlines():
            if not text.strip():
                continue
            line = json.loads(text)
            s = sites.setdefault(line.get("site"), {"requests": 0, "events": {}, "schemes": {},
                                                     "header_names": set(), "paths": {}})
            s["requests"] += 1
            ev = line.get("event") or "(none)"
            s["events"][ev] = s["events"].get(ev, 0) + 1
            sig = line.get("signature") or {}
            key = f"{sig.get('scheme')} via {sig.get('header')}"
            s["schemes"][key] = s["schemes"].get(key, 0) + 1
            s["header_names"].update(line.get("header_names") or [])
            s["paths"].setdefault(ev, set()).update(line.get("paths") or [])
    for s in sites.values():
        s["header_names"] = sorted(s["header_names"])
        s["paths"] = {ev: sorted(p) for ev, p in s["paths"].items()}
    return {"files": [f.name for f in files], "sites": sites}
