"""Phase 2 configuration, read fresh from the environment on every call.

    ONBOARD_MODE              off | dry | live   (default off; anything else is off)
        off   the enqueue command refuses and the worker does nothing.
        dry   the worker runs the full plan and the Slack message but makes NO
              Famly or HubSpot writes; the job ends `dry_done`.
        live  writes happen, but ONLY for deals in ONBOARD_ALLOWED_DEAL_IDS.
    ONBOARD_ALLOWED_DEAL_IDS  comma-separated deal ids. Empty means NONE.
    ONBOARD_ENFORCE_ALLOWLIST enforced unless the value is exactly "off" (any case); unset,
                              empty or any other value keeps it enforced. Off: the allowlist
                              no longer restricts which deals are enqueued or written.
                              Mode, stage checks and Gate A are unchanged.
    ONBOARD_TEST_DEAL_IDS     comma-separated. A deal on it creates its child with
                              isTestChild true, whether the allowlist is enforced or not.
                              The flag is never set otherwise.
    ONBOARD_BILL_PAYER        off | on   (default off). On: the plan shows the bill payer
                              decision and, in live mode after Gate A, the worker creates or
                              attaches the bill payer. Off: behaviour is unchanged.
    ONBOARD_BILL_PAYER_DETAIL_SELECTION
                              optional GraphQL selection for the name and phone fields of a
                              BillPayer (enables the `bill_payer_differs` comparison).
    ONBOARD_JOIN              off | on   (default off). Registry stage 4: on, a nursery deal whose child is
                              already in Famly as an ad hoc child JOINS it (dates, Ad Hoc Only tag) after
                              Gate A. Off: such a deal is HELD (`registry_join_off`), never created twice.
                              Turn on only after the adhoc-probe-write join steps passed live.
    ONBOARD_JOIN_LEAVING_REASON_ID
                              optional override of the reason-for-leaving id sent with a join's nursery end
                              date (Famly requires one). Default: "Other" (join_writes.REASON_OTHER_ID).
    HUBSPOT_PORTAL_ID         optional; used only to build the deal link in Slack.
    ONBOARD_STORE_PATH        optional path to the jobs SQLite file (default
                              var/onboard_jobs.sqlite3, gitignored).
"""

import logging
import os

logger = logging.getLogger(__name__)

MODE_OFF, MODE_DRY, MODE_LIVE = "off", "dry", "live"


def join_enabled() -> bool:
    """ONBOARD_JOIN=on (default off): a nursery deal may join a child ad hoc already created."""
    return os.environ.get("ONBOARD_JOIN", "").strip().lower() == "on"


def join_leaving_reason_id() -> str | None:
    return os.environ.get("ONBOARD_JOIN_LEAVING_REASON_ID", "").strip() or None


def mode() -> str:
    raw = os.environ.get("ONBOARD_MODE", "").strip().lower()
    if raw == "":
        return MODE_OFF
    if raw in (MODE_OFF, MODE_DRY, MODE_LIVE):
        return raw
    logger.error("ONBOARD_MODE=%r is not off, dry or live; treating it as off", raw)
    return MODE_OFF


def _ids(name: str) -> frozenset[str]:
    return frozenset(
        item.strip()
        for item in os.environ.get(name, "").split(",")
        if item.strip()
    )


def allowed_deal_ids() -> frozenset[str]:
    return _ids("ONBOARD_ALLOWED_DEAL_IDS")


def test_deal_ids() -> frozenset[str]:
    return _ids("ONBOARD_TEST_DEAL_IDS")


def allowlist_enforced() -> bool:
    """True unless ONBOARD_ENFORCE_ALLOWLIST is exactly `off`. Fails closed."""
    return os.environ.get("ONBOARD_ENFORCE_ALLOWLIST", "").strip().lower() != "off"


def log_allowlist_state() -> None:
    """One startup line with the parsed state (never the ids)."""
    logger.info("onboard allowlist enforced=%s", allowlist_enforced())


def is_allowed(deal_id: str) -> bool:
    if not allowlist_enforced():
        return True
    return str(deal_id).strip() in allowed_deal_ids()


CHILD_CREATION_SOURCE = "child_creation"     # a job from the child_creation action


def allowed_for_job(job, mode: str) -> bool:
    """Whether a job may write LIVE for its deal.

    Either the deal is on ONBOARD_ALLOWED_DEAL_IDS (the original gate, unchanged), or the
    job came from a FILE enqueue: the job row records the source `file` and a hash of the
    file the id was in, it was enqueued LIVE (so a dry-mode job is never replayed live),
    and the deal is not on ONBOARD_TEST_DEAL_IDS. The gate stays an explicit list of ids:
    the ids in the file the operator passed. Gate A is separate and always applies."""
    deal_id = str(job.deal_id).strip()
    if is_allowed(deal_id):  # also true for every deal when the allowlist is off
        return True
    if getattr(job, "source", None) == CHILD_CREATION_SOURCE:
        # The `child_creation` action (Drew, 2026-12-02): no deal allow-list; live mode and Gate A only.
        return mode == MODE_LIVE and job.mode == MODE_LIVE
    return (
        mode == MODE_LIVE
        and job.mode == MODE_LIVE
        and getattr(job, "source", None) == "file"
        and bool(getattr(job, "file_hash", None))
        and deal_id not in test_deal_ids()
    )


def is_test_deal(deal_id: str) -> bool:
    """True for a deal on the test list. With the allowlist enforced it must also be on the
    allowlist (a test id outside it is not allowed to write at all, so it is not a test deal
    either); with the allowlist off the test list alone decides."""
    deal_id = str(deal_id).strip()
    return deal_id in test_deal_ids() and is_allowed(deal_id)


def portal_id() -> str:
    return os.environ.get("HUBSPOT_PORTAL_ID", "").strip()


def deal_link(deal_id: str) -> str | None:
    portal = portal_id()
    if not portal:
        return None
    return f"https://app.hubspot.com/contacts/{portal}/record/0-3/{deal_id}"


def parent_role_enabled() -> bool:
    """CONTACT_PARENT_ROLE=on (default off): contacts the onboarding and ad hoc workers CREATE get the Parent role on
    the child (Famly creates a login and invites them; Drew 2026-12-02). Existing contacts are never changed."""
    return os.environ.get("CONTACT_PARENT_ROLE", "").strip().lower() == "on"


def bill_payer_enabled() -> bool:
    """ONBOARD_BILL_PAYER=on (anything else, and the default, is off)."""
    return os.environ.get("ONBOARD_BILL_PAYER", "").strip().lower() == "on"
