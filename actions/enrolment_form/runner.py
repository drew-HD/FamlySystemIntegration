"""Email Famly's enrolment form to a new child's family, behind ENROLMENT_FORM=on (default off).

The only Famly write here is `attendance.customRegistrationForm.sendEmailForRecipients` on the
INTERNAL API (the BulkSendForm request Famly's own app sends), for ONE child target, which Famly
sends to the child's contacts. No Slack gate (Drew 2026-12-08). It is sent ONCE and never
retried: an error, a timeout or a reply that does not confirm the email is UNCONFIRMED, a flag
for a person. The reply is cut down to status fields; ids and error types only in logs.

Called by the onboarding worker (a child this job created, not a `child_creation` job) and the
ad hoc worker (a new child), after the contact stage, when at least one contact is on the child.
"""

import logging
import os
import re
from pathlib import Path

import requests

from core.client import GraphQLError, GraphQLHTTPError

logger = logging.getLogger(__name__)

QUERY = Path(__file__).with_name("send_form.graphql")
OPERATION = "EnrolmentFormSend"
FORM_ID = "1e01467b-dd34-42e7-acb3-c623e80a0888"      # the enrolment form, the same at every nursery
SITE_SET_ID = "f063972a-60bc-4d1e-a3cb-680c1c097122"

SENT = "enrolment_form_sent"
UNCONFIRMED = "enrolment_form_unconfirmed"


def enabled() -> bool:
    """ENROLMENT_FORM=on (anything else, and the default, is off)."""
    return os.environ.get("ENROLMENT_FORM", "").strip().lower() == "on"


def assert_mutation(text: str) -> None:
    """Exactly one mutation, calling only sendEmailForRecipients; nothing that creates, updates or deletes."""
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#")).lower()
    calls = [c for c in re.findall(r"\b(\w+)\s*\(", code) if c != "enrolmentformsend"]   # every field with arguments
    if (code.count("mutation") != 1 or calls != ["sendemailforrecipients"]
            or not code.strip().startswith("mutation enrolmentformsend(") or "query" in code):
        raise AssertionError("not a single sendEmailForRecipients mutation")
    for forbidden in ("delete", "archive", "create", "update", "remove"):
        if forbidden in code:
            raise AssertionError(f"the enrolment form document contains {forbidden!r}")


def recipient(child_id: str) -> str:
    return f"Famly.Daycare:Child|{child_id}|CHILDREN"


def variables(child_id: str) -> dict:
    return {"formId": FORM_ID, "siteSetId": SITE_SET_ID, "recipients": [recipient(child_id)]}


def _valid_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[\w-]{1,64}", value.strip()))


def _status(value) -> str:
    return re.sub(r"[^A-Za-z_]", "", str(value))[:32] or "none"


def send(client, child_id: str) -> tuple[bool, str | None]:
    """ONE request for one child. Returns (confirmed, error type or None). Never raises for a failed response."""
    text = QUERY.read_text(encoding="utf-8")
    assert_mutation(text)
    try:
        body = client.execute(query_path=QUERY, variables=variables(child_id), operation_name=OPERATION)
    except GraphQLHTTPError as exc:
        return False, f"http_{exc.status_code}"
    except GraphQLError:
        return False, "graphql_errors"
    except (requests.RequestException, TimeoutError, ConnectionError) as exc:
        return False, type(exc).__name__
    node = ((((body or {}).get("data") or {}).get("attendance") or {}).get("customRegistrationForm") or {})
    node = node.get("sendEmailForRecipients") or {}
    results = node.get("emailBatchResult") or []
    statuses = [_status((r or {}).get("status")) for r in results]
    logger.info("enrolment form: child=%s total=%s statuses=%s",
                child_id, node.get("totalChildrenToContact"), ",".join(statuses) or "none")
    total = node.get("totalChildrenToContact")
    if not isinstance(total, int) or total < 1:
        return False, "no_child_to_contact"
    if any((r or {}).get("errorMessage") for r in results):
        return False, "email_error"
    return True, None


def after_contacts(client, child_id, contact_codes) -> str | None:
    """The worker hook. Returns SENT, UNCONFIRMED, or None when nothing was due (switch off, or no
    contact created or present on the child). Never raises; a failure is a flag, never a stop."""
    if not enabled() or not any(code in ("created", "present") for code in contact_codes):
        return None
    if client is None or not _valid_id(child_id):
        logger.error("enrolment form: no internal client or no valid child id")
        return UNCONFIRMED
    try:
        ok, error = send(client, child_id.strip())
    except Exception as exc:  # noqa: BLE001 - never stop the job
        ok, error = False, type(exc).__name__
    code = SENT if ok else UNCONFIRMED
    if not ok:
        logger.warning("enrolment form: child=%s unconfirmed (%s)", child_id, error)
    return code
