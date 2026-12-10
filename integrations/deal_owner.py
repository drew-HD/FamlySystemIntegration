"""@mention a HubSpot deal's owner in a Slack message about that deal.

HUBSPOT_OWNER_SLACK maps HubSpot owner ids to Slack user ids: `ownerId=U123,ownerId=U456`. The deal's
`hubspot_owner_id` is read (read-only, one short try) and cached per process for CACHE_SECONDS.

Never raises and never blocks a message: no map, no deal id, no owner, an unmapped owner or a HubSpot error
all leave the text unchanged. Logs carry the deal id and owner id only.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Callable

logger = logging.getLogger(__name__)

OWNER_PROPERTY = "hubspot_owner_id"
CACHE_SECONDS = 600

_cache: dict[str, tuple[float, str | None]] = {}


def owner_map(raw: str | None = None) -> dict[str, str]:
    """`ownerId=SlackUserId,...` -> {ownerId: SlackUserId}. Malformed items are skipped."""
    raw = os.environ.get("HUBSPOT_OWNER_SLACK", "") if raw is None else raw
    found = {}
    for item in raw.split(","):
        owner, sep, user = item.partition("=")
        owner, user = owner.strip(), user.strip()
        if sep and owner and user:
            found[owner] = user
    return found


def _read_owner(deal_id: str) -> str | None:
    from core.hubspot import HubSpotClient
    return HubSpotClient(sleep=lambda _s: None).read_deal_property(deal_id, OWNER_PROPERTY)


def owner_id(deal_id: str, *, read: Callable[[str], str | None] | None = None,
             now: Callable[[], float] = time.monotonic) -> str | None:
    """The deal's HubSpot owner id (cached), or None on any failure."""
    hit = _cache.get(deal_id)
    if hit and now() - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        value = (read or _read_owner)(deal_id)
    except Exception as exc:   # noqa: BLE001 -- a mention must never stop a message
        logger.info("deal_owner: owner of deal %s not read (%s)", deal_id, type(exc).__name__)
        return None            # not cached: the next message tries again
    _cache[deal_id] = (now(), value)
    return value


def mention(deal_id, *, read=None, raw_map: str | None = None) -> str:
    """`<@U123>` for the deal's owner, or "" when there is nothing to mention."""
    mapping = owner_map(raw_map)
    deal_id = str(deal_id or "").strip()
    if not mapping or not deal_id:
        return ""
    owner = owner_id(deal_id, read=read)
    if not owner:
        return ""
    user = mapping.get(owner)
    if not user:
        logger.info("deal_owner: owner %s of deal %s has no Slack user in HUBSPOT_OWNER_SLACK", owner, deal_id)
        return ""
    return f"<@{user}>"


def with_owner(text: str, deal_id, *, read=None, raw_map: str | None = None) -> str:
    """The text with `cc <@owner>` on a new line, or the text unchanged."""
    tag = mention(deal_id, read=read, raw_map=raw_map)
    return f"{text}\ncc {tag}" if tag and text else text
