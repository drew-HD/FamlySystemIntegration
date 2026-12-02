"""Receive one Famly webhook for a nursery site and record its shape (probe only, no writes)."""

import logging

from . import probe

logger = logging.getLogger(__name__)


def handle(site: str, headers: dict, raw: bytes) -> int:
    """HTTP status for the request: 404 for a site not in FAMLY_WEBHOOK_SECRETS, else 200.

    Recording never fails the request: Famly gets 200 so it does not retry while we probe."""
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
    except Exception as exc:  # noqa: BLE001 - a probe must never fail the request
        logger.error("FAMLY WEBHOOK record failed site=%s error=%s", site, type(exc).__name__)
    return 200
