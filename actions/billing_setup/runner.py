"""Turn on automatic invoicing for bill payers: schedule MONTHLY, send invoices automatically.

The only Famly write here is `finance.invoices.automaticInvoicing.updateBillPayerSetups` on the
INTERNAL API (the request Famly's own app sends), with exactly those two values. It is idempotent
(it sets values, it adds nothing), but it is still sent ONCE per batch and never retried: an error,
a timeout or a response without `success: true` is an unknown outcome, reported, not resent.

Used by the backfill (`billing-setup-backfill`) and, behind BILL_PAYER_AUTO_INVOICING=on, by the
onboarding and ad hoc workers right after their bill payer stage succeeds. Ids only; no names.
"""

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import requests

from core.client import GraphQLError, GraphQLHTTPError

logger = logging.getLogger(__name__)

QUERY = Path(__file__).with_name("update_setups.graphql")
OPERATION = "UpdateBillingSetups"
SCHEDULE = "MONTHLY"
BATCH_SIZE = 25

ON = "bill_payer_autoinvoice_on"
UNCONFIRMED = "bill_payer_autoinvoice_unconfirmed"


def enabled() -> bool:
    """BILL_PAYER_AUTO_INVOICING=on (anything else, and the default, is off)."""
    return os.environ.get("BILL_PAYER_AUTO_INVOICING", "").strip().lower() == "on"


def assert_mutation(text: str) -> None:
    """Exactly one mutation, calling only updateBillPayerSetups; nothing that creates, deletes,
    archives or touches invoices themselves."""
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#")).lower()
    calls = re.findall(r"\b(\w+)\s*\(\s*\w+\s*:\s*\$", code)
    if (code.count("mutation") != 1 or calls != ["updatebillpayersetups"]
            or not code.strip().startswith("mutation updatebillingsetups(") or "query" in code):
        raise AssertionError("not a single updateBillPayerSetups mutation")
    for forbidden in ("delete", "archive", "create", "add", "remove", "send("):
        if forbidden in code:
            raise AssertionError(f"the billing setup document contains {forbidden!r}")


def variables(ids: list[str]) -> dict:
    return {"billPayerIds": list(ids), "invoicingOccurrence": SCHEDULE, "sendInvoicesAutomatically": True}


def _valid_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[\w-]{1,64}", value.strip()))


@dataclass
class Result:
    on: list[str] = field(default_factory=list)          # batches that returned success: true
    unconfirmed: list[str] = field(default_factory=list)  # anything else (never resent)
    invalid: list[str] = field(default_factory=list)      # not a bill payer id: never sent
    errors: list[str] = field(default_factory=list)       # error TYPES per failed batch (no bodies)


def send_batch(client, ids: list[str]) -> tuple[bool, str | None]:
    """ONE request for `ids`. Returns (success, error type or None). Never raises for a failed response."""
    text = QUERY.read_text(encoding="utf-8")
    assert_mutation(text)
    try:
        body = client.execute(query_path=QUERY, variables=variables(ids), operation_name=OPERATION)
    except GraphQLHTTPError as exc:
        return False, f"http_{exc.status_code}"
    except GraphQLError:
        return False, "graphql_errors"
    except (requests.RequestException, TimeoutError, ConnectionError) as exc:
        return False, type(exc).__name__
    node = ((((body or {}).get("data") or {}).get("finance") or {}).get("invoices") or {})
    node = ((node.get("automaticInvoicing") or {}).get("updateBillPayerSetups") or {})
    return node.get("success") is True, None if node.get("success") is True else "no_success"


def enable(client, ids, batch_size: int = BATCH_SIZE) -> Result:
    """Turn automatic invoicing on for `ids`, `batch_size` per request, each batch sent once."""
    result = Result()
    seen = list(dict.fromkeys(str(i).strip() for i in ids if i is not None))
    good = [i for i in seen if _valid_id(i)]
    result.invalid = [i for i in seen if not _valid_id(i)]
    for start in range(0, len(good), batch_size):
        batch = good[start:start + batch_size]
        try:
            ok, error = send_batch(client, batch)
        except Exception as exc:  # noqa: BLE001 - one batch never stops the run or loses the report
            ok, error = False, type(exc).__name__
        if ok:
            result.on += batch
        else:
            result.unconfirmed += batch
            result.errors.append(error or "unknown")
            logger.warning("billing setup: batch of %d unconfirmed (%s)", len(batch), error)
    return result


def after_stage(client, stage_result, success_codes) -> str | None:
    """The worker hook: after a bill payer stage that created or matched a payer, turn automatic
    invoicing on for that one payer. Returns ON, UNCONFIRMED, or None when nothing was due
    (switch off, or no payer). Never raises; a failure is a flag for a person, never a stop."""
    if not enabled() or stage_result is None:
        return None
    if stage_result.code not in success_codes or not stage_result.bill_payer_id:
        return None
    if client is None:
        logger.error("billing setup: no internal client configured")
        return UNCONFIRMED
    try:
        result = enable(client, [stage_result.bill_payer_id])
    except Exception as exc:  # noqa: BLE001 - never stop the job
        logger.error("billing setup: hook hit %s", type(exc).__name__)
        return UNCONFIRMED
    code = ON if result.on else UNCONFIRMED
    logger.info("billing setup: payer=%s code=%s", stage_result.bill_payer_id, code)
    return code
