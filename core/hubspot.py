"""HubSpot client for the onboarding pipeline: READ-ONLY, plus one narrow writer.

Bearer token from env HUBSPOT_TOKEN (the private app "Famly_Server_Key").

HARD RULES, each pinned by tests:

  * `HubSpotClient` IS READ ONLY. The only HTTP method it can send is GET
    (`_get`). There is no POST/PUT/PATCH/DELETE code path, so nothing on it can
    write to HubSpot. Contacts and quotes are read one at a time with GET rather
    than via the POST batch-read endpoint for exactly this reason.
  * `HubSpotDealWriter` (below) is the ONE writer: it can PATCH a deal, and only
    the sync properties and `end_date` in WRITABLE_DEAL_PROPERTIES (phase 2). Nothing else
    is writable through it: not another property, not a contact, not a quote.
  * EXPLICIT ALLOW-LISTS. Every object read names the properties it wants
    (`DEAL_PROPERTIES`, `CONTACT_PROPERTIES`, `QUOTE_PROPERTIES`). Never "all
    properties": a contact also holds national insurance numbers, dates of
    birth and photos that must never be requested.
  * NEVER LOGS PROPERTY VALUES. A log line carries the method, path and status
    only; an error carries the status and path, never a response body.
  * RETRIES 429 and 5xx with backoff (honouring Retry-After), then raises.

Values read here (names, emails, dates of birth) are held in memory by the
caller for a single run only: never stored, logged or printed (CLAUDE.md).
"""

import logging
import os
import re
import time
from datetime import date
from typing import Any, Callable

import requests

from core.config import ConfigError

logger = logging.getLogger(__name__)

BASE_URL = "https://api.hubapi.com"
DEFAULT_TIMEOUT = 30
MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 30.0

# The deal properties the dry run reads. `dealname` is requested but must never
# be printed or logged (it can be a child's name).
DEAL_PROPERTIES = (
    "dealname",
    "dealstage",
    "pipeline",
    "child_urn",
    "child_date_of_birth",
    "actual_start_date_1",
    "end_date",
    "location_of_interest",
    "deposit_amount",
    "famly_childid",
    # The booked slot per weekday ("morning" / "afternoon" / "full day", empty = not booked) and
    # the expected fees; read by onboard-audit to compare a child's plan with the deal.
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "billable_fees",
)
# Child name properties, used ONLY for the in-memory possible-duplicate check
# before a child would be created; never printed or logged. THE INTERNAL NAMES
# are `child_first_name` and `child_last_name` (design doc, section 16) -- override with
# HUBSPOT_CHILD_NAME_PROPERTIES (comma-separated). HubSpot ignores a property
# that does not exist, and with none returned the duplicate check treats every
# same-site, same-birth-date child as a possible duplicate (the safe side).
CHILD_NAME_PROPERTIES = tuple(
    p.strip()
    for p in os.environ.get(
        "HUBSPOT_CHILD_NAME_PROPERTIES",
        "child_first_name,child_last_name",
    ).split(",")
    if p.strip()
)
DEAL_PROPERTIES = DEAL_PROPERTIES + tuple(
    p for p in CHILD_NAME_PROPERTIES if p not in DEAL_PROPERTIES
)
# The deposit pipeline's read (actions/deposit). Names go to Slack only.
DEPOSIT_DEAL_PROPERTIES = (
    "dealstage", "pipeline", "famly_childid", "famly_plan_status", "location_of_interest",
    "deposit_amount", "deposit_preference", "n1st_deposit_installment_50", "n2nd_and_3rd_deposit_installments",
) + CHILD_NAME_PROPERTIES
# The child's whole name as HubSpot often holds it (may include a middle name Famly leaves out). Read for the
# children registry name match only; never printed or logged.
CHILD_FULL_NAME_PROPERTY = "child_full_name"
if CHILD_FULL_NAME_PROPERTY not in DEAL_PROPERTIES:
    DEAL_PROPERTIES = DEAL_PROPERTIES + (CHILD_FULL_NAME_PROPERTY,)
# The contact's email (to match it) plus the fields a Famly contact would be
# built from. Values are read into memory only to derive booleans and codes;
# the plan never carries them. The WhatsApp property name is HubSpot's standard
# one ("WhatsApp phone number"); override with HUBSPOT_WHATSAPP_PROPERTY.
WHATSAPP_PROPERTY = os.environ.get("HUBSPOT_WHATSAPP_PROPERTY", "hs_whatsapp_phone_number")
# Drew 2026-12-03: the work phone lives in `work_number` (a phone-number property); the old text property
# `work_contact_number` is copied over once by `hubspot-work-number-migrate`, then deleted by hand.
WORK_NUMBER_PROPERTY = "work_number"
# The Famly bill payer's BP code (BP0001CW, var/xero_sync.sqlite3) on the contact holding the Bill Payer label;
# written only by `hubspot-bp-code-sync` (Drew 2026-12-11), never overwritten.
BILL_PAYER_CODE_PROPERTY = "famly_bill_payer_code"
BP_CODE_SHAPE = re.compile(r"^BP\d{4}[A-Z]{2}$")
OLD_WORK_NUMBER_PROPERTY = "work_contact_number"
CONTACT_PROPERTIES = (
    "email",
    # The contact's other email addresses, semicolon separated: a parent's Famly email may be one of
    # these. Matching only; never logged or printed.
    "hs_additional_emails",
    "firstname",
    "lastname",
    "mobilephone",
    "phone",
    WORK_NUMBER_PROPERTY,
    WHATSAPP_PROPERTY,
    "address",
    "city",
    "zip",
    "state",
    "country",
)
QUOTE_PROPERTIES = ("hs_status", "hs_quote_esign_status", "hs_manually_signed")

# Association labels (verified by Drew in HubSpot's API details, 2026-10-15).
# Matched by LABEL and INTERNAL NAME first; the type id is only a cross-check
# and is reported when it differs. Each can be overridden from the environment.
BILL_PAYER_LABEL = os.environ.get("HUBSPOT_BILL_PAYER_LABEL", "Bill Payer")
BILL_PAYER_INTERNAL_NAME = os.environ.get(
    "HUBSPOT_BILL_PAYER_INTERNAL_NAME", "bill_payer_childcare_account"
)
BILL_PAYER_TYPE_ID = int(os.environ.get("HUBSPOT_BILL_PAYER_TYPE_ID", "91"))
SALES_LABEL = os.environ.get("HUBSPOT_SALES_LABEL", "Sales")
SALES_INTERNAL_NAME = os.environ.get("HUBSPOT_SALES_INTERNAL_NAME", "sales_operations")
SALES_OPERATIONS_TYPE_ID = int(os.environ.get("HUBSPOT_SALES_OPERATIONS_TYPE_ID", "138"))


class HubSpotError(RuntimeError):
    """A HubSpot call failed. Carries the status and path, never a body."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class HubSpotConfigError(ConfigError):
    """HUBSPOT_TOKEN is missing."""


class HubSpotClient:
    def __init__(
        self,
        token: str | None = None,
        *,
        session: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        base_url: str = BASE_URL,
    ):
        token = (token if token is not None else os.environ.get("HUBSPOT_TOKEN", "")).strip()
        if not token:
            raise HubSpotConfigError("HUBSPOT_TOKEN is not set")
        self._token = token
        self._session = session or requests.Session()
        self._sleep = sleep
        self._base_url = base_url.rstrip("/")

    # ------------------------------------------------------------------ #
    # The one and only transport. GET, with retry.
    # ------------------------------------------------------------------ #
    def _get(self, path: str, params: dict | None = None) -> dict:
        return self._call("GET", path, params)

    def _call(
        self, method: str, path: str, params: dict | None = None,
        json_body: dict | list | None = None, attempts: int | None = None, timeout: float | None = None,
        ok_statuses: tuple = (200,),
    ) -> dict:
        """The one transport: send, retry 429/5xx with backoff, return JSON. `attempts` caps the
        tries (1 = send once, never retried).

        Only `_get`, `search_deals` (a read) and the writer's PATCH call this."""
        url = f"{self._base_url}{path}"
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}

        limit = attempts or MAX_ATTEMPTS
        wait = timeout or DEFAULT_TIMEOUT
        for attempt in range(1, limit + 1):
            try:
                if method == "GET":
                    response = self._session.get(
                        url, headers=headers, params=params, timeout=wait
                    )
                else:
                    response = getattr(self._session, method.lower())(
                        url, headers=headers, json=json_body, timeout=wait
                    )
            except requests.RequestException as exc:
                # Type only: the message can echo the URL.
                if attempt == limit:
                    raise HubSpotError(f"{method} {path} failed: {type(exc).__name__}") from None
                self._sleep(self._backoff(attempt, None))
                continue

            status = response.status_code
            if status == 429 or status >= 500:
                if attempt == limit:
                    raise HubSpotError(f"{method} {path} failed with HTTP {status}", status)
                logger.info("hubspot: %s %s -> %s, retrying", method, path, status)
                self._sleep(self._backoff(attempt, response.headers.get("Retry-After")))
                continue

            if status not in ok_statuses:
                raise HubSpotError(f"{method} {path} failed with HTTP {status}", status)
            if status == 204:
                return {}

            try:
                body = response.json()
            except ValueError:
                raise HubSpotError(f"{method} {path} returned a non-JSON body", status) from None
            return body if isinstance(body, dict) else {}

        raise HubSpotError(f"{method} {path} failed")  # unreachable; loop always returns/raises

    @staticmethod
    def _backoff(attempt: int, retry_after: Any) -> float:
        try:
            if retry_after is not None:
                return min(float(retry_after), BACKOFF_CAP_SECONDS)
        except (TypeError, ValueError):
            pass
        return min(BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), BACKOFF_CAP_SECONDS)

    # ------------------------------------------------------------------ #
    # Objects (allow-listed properties only)
    # ------------------------------------------------------------------ #
    def get_deal(self, deal_id: str, extra_properties=()) -> dict:
        """The deal's allow-listed properties, as a flat dict. Raises HubSpotError
        (status 404) if there is no such deal. `extra_properties`: named deal properties
        to read as well (e.g. the ad hoc session dates for `child_creation`)."""
        names = list(dict.fromkeys([*DEAL_PROPERTIES, *extra_properties]))
        body = self._get(
            f"/crm/v3/objects/deals/{deal_id}",
            {"properties": ",".join(names)},
        )
        return dict(body.get("properties") or {})

    def get_deposit_deal(self, deal_id: str) -> dict:
        """READ-ONLY: the deal properties the deposit pipeline needs (DEPOSIT_DEAL_PROPERTIES), flat.
        Child names are for the Slack message only; never print or log them."""
        body = self._get(f"/crm/v3/objects/deals/{deal_id}",
                         {"properties": ",".join(DEPOSIT_DEAL_PROPERTIES)})
        return dict(body.get("properties") or {})

    def read_plan_uploaded(self, deal_id: str) -> str | None:
        """The deal's current `famly_plan_uploaded` value (read-only; None when empty). Raises
        HubSpotError (status 404) if there is no such deal."""
        body = self._get(f"/crm/v3/objects/deals/{deal_id}", {"properties": PLAN_UPLOADED_PROPERTY})
        value = (body.get("properties") or {}).get(PLAN_UPLOADED_PROPERTY)
        return None if value in (None, "") else str(value)

    def read_deal_property(self, deal_id: str, name: str, *, attempts: int = 1, timeout: float = 5) -> str | None:
        """One deal property's value (read-only; None when empty), e.g. `full_funded` for the plan message.
        By default ONE short try (a message must not wait on a slow HubSpot). Raises HubSpotError."""
        body = self._call("GET", f"/crm/v3/objects/deals/{deal_id}", {"properties": name},
                          attempts=attempts, timeout=timeout)
        value = (body.get("properties") or {}).get(name)
        return None if value in (None, "") else str(value)

    def read_plan_state(self, deal_id: str) -> tuple[str | None, str | None]:
        """(the deal's `famly_childid`, its `famly_plan_uploaded` value), each None when empty. One
        read-only GET of those two properties. Raises HubSpotError (status 404) if there is no deal."""
        body = self._get(f"/crm/v3/objects/deals/{deal_id}",
                         {"properties": f"famly_childid,{PLAN_UPLOADED_PROPERTY}"})
        props = body.get("properties") or {}

        def clean(value):
            return None if value in (None, "") else str(value).strip() or None
        return clean(props.get("famly_childid")), clean(props.get(PLAN_UPLOADED_PROPERTY))

    def read_plan_status_state(self, deal_id: str) -> tuple[str | None, str | None, str | None]:
        """(the deal's `famly_childid`, its `famly_plan_status`, its `famly_plan_note`), each None when empty.
        One read-only GET. Raises HubSpotError (status 404) if there is no deal."""
        body = self._get(f"/crm/v3/objects/deals/{deal_id}",
                         {"properties": f"famly_childid,{PLAN_STATUS_PROPERTY},{PLAN_NOTE_PROPERTY}"})
        props = body.get("properties") or {}

        def clean(value):
            return None if value in (None, "") else str(value).strip() or None
        return (clean(props.get("famly_childid")), clean(props.get(PLAN_STATUS_PROPERTY)),
                clean(props.get(PLAN_NOTE_PROPERTY)))

    def search_deals(self, filters: list[dict], properties: list[str], limit: int = 100) -> list[dict]:
        """READ-ONLY deal search (HubSpot's search endpoint is a POST, but it only reads).

        `filters` is ONE filter group (ANDed): [{"propertyName", "operator", "value"}].
        Returns every match's `{"id", **properties}` over all pages, requesting only the
        named `properties`. Used for the child URN checks; it is the one POST this class
        sends and the endpoint cannot write."""
        found: list[dict] = []
        after = None
        for _ in range(500):                                  # a runaway cursor must end
            body = {"filterGroups": [{"filters": filters}], "properties": list(properties),
                    "limit": limit}
            if after:
                body["after"] = after
            page = self._call("POST", "/crm/v3/objects/deals/search", json_body=body)
            for row in page.get("results") or []:
                if isinstance(row, dict):
                    found.append({"id": str(row.get("id")), **(row.get("properties") or {})})
            after = ((page.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return found
        raise HubSpotError("deal search did not end")

    def search_contacts(self, filters: list[dict], properties: list[str], limit: int = 100) -> list[dict]:
        """READ-ONLY contact search (a POST that only reads), like `search_deals`: ONE filter group (ANDed);
        every match's `{"id", **properties}` over all pages. Used by `hubspot-work-number-migrate`."""
        found: list[dict] = []
        after = None
        for _ in range(500):                                  # a runaway cursor must end
            body = {"filterGroups": [{"filters": filters}], "properties": list(properties), "limit": limit,
                    "sorts": [{"propertyName": "hs_object_id", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            page = self._call("POST", "/crm/v3/objects/contacts/search", json_body=body)
            for row in page.get("results") or []:
                if isinstance(row, dict):
                    found.append({"id": str(row.get("id")), **(row.get("properties") or {})})
            after = ((page.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return found
        raise HubSpotError("contact search did not end")

    def contacts_email_history(self, contact_ids: list) -> dict:
        """READ-ONLY (a POST batch read): {contact id: (current email, [history entries, newest first])} for up to
        50 contacts (HubSpot's limit for history reads). Used by `hubspot-email-restore`. Values are never logged."""
        if not contact_ids or len(contact_ids) > 50:
            raise ValueError("contacts_email_history takes 1 to 50 contacts")
        body = self._call("POST", "/crm/v3/objects/contacts/batch/read",
                          json_body={"inputs": [{"id": str(c)} for c in contact_ids], "properties": ["email"],
                                     "propertiesWithHistory": ["email"]}, ok_statuses=(200, 207))
        found = {}
        for row in body.get("results") or []:
            if not isinstance(row, dict):
                continue
            history = (row.get("propertiesWithHistory") or {}).get("email") or []
            found[str(row.get("id"))] = (str((row.get("properties") or {}).get("email") or ""),
                                         [h for h in history if isinstance(h, dict)])
        return found

    def contact_bill_payer_codes(self, contact_ids: list) -> dict:
        """READ-ONLY (a POST batch read): {contact id: {"code": its `famly_bill_payer_code` or "", "emails": its
        normalised email + additional emails}} for up to 100 contacts. Used by `hubspot-bp-code-sync`; emails are
        for matching in memory only, never logged."""
        from actions.onboard_dry_run.famly_reads import normalise_email

        if not contact_ids or len(contact_ids) > 100:
            raise ValueError("contact_bill_payer_codes takes 1 to 100 contacts")
        body = self._call("POST", "/crm/v3/objects/contacts/batch/read",
                          json_body={"inputs": [{"id": str(c)} for c in contact_ids],
                                     "properties": [BILL_PAYER_CODE_PROPERTY, "email", "hs_additional_emails"]},
                          ok_statuses=(200, 207))
        out = {}
        for r in body.get("results") or []:
            if not isinstance(r, dict):
                continue
            props = r.get("properties") or {}
            raw = [props.get("email")] + str(props.get("hs_additional_emails") or "").split(";")
            out[str(r.get("id"))] = {"code": str(props.get(BILL_PAYER_CODE_PROPERTY) or "").strip(),
                                     "emails": {normalise_email(e) for e in raw if str(e or "").strip()}}
        return out

    def search_invoices(self, since_ms: str) -> list[dict]:
        """READ-ONLY invoice search (a POST that only reads): every invoice created on/after `since_ms` (epoch ms)
        with `hs_number`, `xero_invoice_id`, `hs_amount_billed`. Used by `hubspot-invoice-link`."""
        found: list[dict] = []
        after = None
        for _ in range(500):                                  # a runaway cursor must end
            body = {"filterGroups": [{"filters": [{"propertyName": "hs_createdate", "operator": "GTE",
                                                   "value": since_ms}]}],
                    "properties": ["hs_number", "xero_invoice_id", "hs_amount_billed"], "limit": 100,
                    "sorts": [{"propertyName": "hs_object_id", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            page = self._call("POST", "/crm/v3/objects/invoices/search", json_body=body)
            for row in page.get("results") or []:
                if isinstance(row, dict):
                    found.append({"id": str(row.get("id")), **(row.get("properties") or {})})
            after = ((page.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return found
        raise HubSpotError("invoice search did not end")

    def contacts_with_bill_payer_code(self, code: str) -> list[str]:
        """READ-ONLY: ids of contacts whose `famly_bill_payer_code` is `code`."""
        return [c["id"] for c in self.search_contacts(
            [{"propertyName": BILL_PAYER_CODE_PROPERTY, "operator": "EQ", "value": code}], ["hs_object_id"])]

    def get_contact(self, contact_id: str) -> dict:
        body = self._get(
            f"/crm/v3/objects/contacts/{contact_id}",
            {"properties": ",".join(CONTACT_PROPERTIES)},
        )
        return dict(body.get("properties") or {})

    def get_quote(self, quote_id: str) -> dict:
        body = self._get(
            f"/crm/v3/objects/quotes/{quote_id}",
            {"properties": ",".join(QUOTE_PROPERTIES)},
        )
        return dict(body.get("properties") or {})

    def stage_names(self) -> dict[str, tuple[str, str]]:
        """Deal stage id -> (pipeline label, stage label), for every pipeline."""
        body = self._get("/crm/v3/pipelines/deals")
        names: dict[str, tuple[str, str]] = {}
        for pipeline in body.get("results") or []:
            for stage in pipeline.get("stages") or []:
                names[str(stage.get("id"))] = (
                    str(pipeline.get("label") or ""),
                    str(stage.get("label") or ""),
                )
        return names

    # ------------------------------------------------------------------ #
    # Associations (v4), with labels
    # ------------------------------------------------------------------ #
    def association_labels(self, from_type: str, to_type: str) -> list[dict]:
        """The association definitions from `from_type` to `to_type`:
        [{"typeId", "label", "category", "name"?}, ...]."""
        body = self._get(f"/crm/v4/associations/{from_type}/{to_type}/labels")
        return [dict(item) for item in body.get("results") or [] if isinstance(item, dict)]

    def associations(self, from_type: str, from_id: str, to_type: str) -> list[dict]:
        """Objects of `to_type` associated with the object, each as
        {"id": str, "types": [{"typeId", "label", "category"}, ...]}. Follows
        paging."""
        out: list[dict] = []
        after: str | None = None
        while True:
            params = {"limit": 500}
            if after:
                params["after"] = after
            body = self._get(
                f"/crm/v4/objects/{from_type}/{from_id}/associations/{to_type}", params
            )
            for item in body.get("results") or []:
                if not isinstance(item, dict) or item.get("toObjectId") is None:
                    continue
                out.append(
                    {
                        "id": str(item["toObjectId"]),
                        "types": [
                            dict(t)
                            for t in item.get("associationTypes") or []
                            if isinstance(t, dict)
                        ],
                    }
                )
            after = ((body.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return out


# --------------------------------------------------------------------------- #
# Phase 2: the one writer
# --------------------------------------------------------------------------- #
# The only deal properties anything may write, and only through the writer below.
FAMLY_CHILDID_PROPERTY = "famly_childid"
SYNC_STATUS_PROPERTY = "famly_sync_status"
SYNC_NOTE_PROPERTY = "famly_sync_note"
SYNC_GAPS_PROPERTY = "famly_sync_gaps"
# The deal's own end date: written ONLY when it was empty and the pipeline
# DEFAULTED one (after the Famly write succeeded); never overwritten.
END_DATE_PROPERTY = "end_date"
# The child URN the pipeline ALLOCATED (ONBOARD_URN_GENERATION=on), written ONLY to a deal
# that has none, before the Famly child is created; never overwritten.
CHILD_URN_PROPERTY = "child_urn"
# The ad hoc worker moves an Ad Hoc deal from Approved to Invoice Sent after its invoice is sent
# (HubSpotDealWriter.move_adhoc_to_invoice_sent only; `dealstage` is NOT in WRITABLE_DEAL_PROPERTIES).
ADHOC_PIPELINE_LABEL = "ad hoc"
ADHOC_STAGE_APPROVED = "approved"
ADHOC_STAGE_INVOICE_SENT = "invoice sent"

WRITABLE_DEAL_PROPERTIES = frozenset(
    {
        CHILD_URN_PROPERTY,
        FAMLY_CHILDID_PROPERTY,
        SYNC_STATUS_PROPERTY,
        SYNC_NOTE_PROPERTY,
        SYNC_GAPS_PROPERTY,
        END_DATE_PROPERTY,
    }
)


# `famly_plan_uploaded` is NOT in WRITABLE_DEAL_PROPERTIES: the onboarding job and every other caller of
# `write_deal_properties` are refused for it. Only `HubSpotDealWriter.write_plan_uploaded`, which only
# the `hubspot-set-plan-uploaded` command calls, may write it.
PLAN_UPLOADED_PROPERTY = "famly_plan_uploaded"

# Written only by the one-off hubspot-funding-start-revert (HubSpotDealWriter.write_funding_start); NOT in
# WRITABLE_DEAL_PROPERTIES.
FUNDING_START_PROPERTY = "funding_start_date"

# The plan status the deal's workflows wait on (replaces famly_plan_uploaded): a dropdown with exactly these
# internal values and a short text note that holds a CODE only. Like the old flag they are NOT in
# WRITABLE_DEAL_PROPERTIES: only the two dedicated writers below may write them, one PATCH each.
PLAN_STATUS_PROPERTY = "famly_plan_status"
PLAN_NOTE_PROPERTY = "famly_plan_note"
PLAN_STATUS_CREATED = "plan_created"
PLAN_STATUS_NEEDS_ATTENTION = "needs_attention"
PLAN_STATUS_VALUES = (PLAN_STATUS_CREATED, PLAN_STATUS_NEEDS_ATTENTION)
# The deposit pipeline's status (actions/deposit), a dropdown created by Drew 2026-11-27.
DEPOSIT_STATUS_PROPERTY = "famly_deposit_status"
DEPOSIT_STATUS_ADDED = "deposit_added"
DEPOSIT_STATUS_NEEDS_ATTENTION = "needs_attention"
DEPOSIT_STATUS_PAID = "deposit_paid"  # installment 1 paid (Drew 2026-12-08); written once, never overwritten
DEPOSIT_STATUS_VALUES = (DEPOSIT_STATUS_ADDED, DEPOSIT_STATUS_NEEDS_ATTENTION, DEPOSIT_STATUS_PAID)
# A note is a code: lowercase letters, digits and _ : . , - + only (never a name, an email or free text), or
# empty. The `+` is for a "+N" count of further sub-codes (`a,b,c,+2`).
PLAN_NOTE_PATTERN = re.compile(r"^[a-z0-9_:.,+-]{0,100}$")

# The plan change pipeline's status on the deal (actions/plan_change/worker.py; dropdown + note created by Drew).
# NOT in WRITABLE_DEAL_PROPERTIES: only `write_plan_change_status` writes them, one PATCH, never retried.
# The note is a code (PLAN_NOTE_PATTERN), never a name or free text.
CHANGE_OF_HOURS_STATUS_PROPERTY = "famly_change_of_hours_status"
PLAN_CHANGE_NOTE_PROPERTY = "famly_plan_change_note"
CHANGE_OF_HOURS_PENDING, CHANGE_OF_HOURS_APPLIED = "pending", "applied"
CHANGE_OF_HOURS_NEEDS_ATTENTION = "needs_attention"
CHANGE_OF_HOURS_STATUS_VALUES = (CHANGE_OF_HOURS_PENDING, CHANGE_OF_HOURS_APPLIED, CHANGE_OF_HOURS_NEEDS_ATTENTION)
# Plan change kind -> its status property (same three values; Drew 2026-12-16). A leave date has none.
PLAN_CHANGE_STATUS_PROPERTIES = {"change_of_hours": CHANGE_OF_HOURS_STATUS_PROPERTY,
                                 "funding_reconfirmation": "famly_funding_reconfirmation_status",
                                 "advanced_fee_extension": "famly_advanced_fee_extension_status"}
# Once an end date change is applied in Famly (Drew 2026-12-16): the deal's current dates take the new ones and the
# request properties are cleared. NOT in WRITABLE_DEAL_PROPERTIES: only `write_plan_change_applied` sends them.
# The reconfirmation is due on the new FUNDING end (when the new term starts), not the grace period end.
PLAN_CHANGE_END_PROPERTIES = {"funding_reconfirmation": ("grace_period_end_date",),
                              "advanced_fee_extension": ("advanced_fee_discount_end_date",)}
FUNDING_END_PROPERTIES = ("funding_end_date", "funding_reconfirmation_due_date")
PLAN_CHANGE_REQUEST_PROPERTIES = {
    "funding_reconfirmation": ("funding_reconfirmation_received", "funding_reconfirmation_new_end_date",
                               "funding_reconfirmation_new_grace_period_end", "funding_reconfirmation_approval"),
    "advanced_fee_extension": ("advanced_fee_extension_requested", "advanced_fee_extension_new_end_date",
                               "advanced_fee_extension_approval")}

# The Famly -> HubSpot child sync (actions/famly_webhook/child_sync.py, Drew 2026-12-02: Famly owns the child's
# personal data). NOT in WRITABLE_DEAL_PROPERTIES: only `HubSpotDealWriter.write_child_details` sends them, one
# PATCH of the differing fields on the child's operations deal, never retried. Values are never logged.
CHILD_SYNC_PROPERTIES = ("child_first_name", "child_last_name", "child_date_of_birth", "child_urn")
CHILD_DOB_PROPERTY = "child_date_of_birth"

# The Famly -> HubSpot contact sync (actions/famly_webhook/contact_sync.py, Drew 2026-12-02). NOT in
# WRITABLE_DEAL_PROPERTIES: only `HubSpotDealWriter.write_contact_details` sends them, one PATCH of the differing
# fields on one HubSpot contact, never retried. Values are never logged.
CONTACT_SYNC_PROPERTIES = ("firstname", "lastname", "email", "phone", "mobilephone", WORK_NUMBER_PROPERTY,
                           "address", "city", "zip")

# A follow-up for the CS team on an OPERATIONS deal (Drew, 2026-11-25: active segments and a dashboard). A dropdown
# Drew creates in HubSpot; only `write_followup` writes it, with exactly these values. Nothing creates notes on deals.
FOLLOWUP_PROPERTY = "famly_followup"
FOLLOWUP_VALUES = ("no_famly_plan", "registry_conflict", "registry_failed")


class HubSpotDealWriter(HubSpotClient):
    """A HubSpotClient that can also write the sync properties (and a defaulted
    `end_date`) on a deal.

    `write_deal_properties` refuses any other property name before sending
    anything, and the values are codes and a Famly child id (no personal data).
    PATCH of the same values is idempotent, so a retry cannot change the outcome.
    """

    def deal_property_definitions(self) -> dict[str, dict]:
        """Every deal property: name -> {"type", "fieldType", "options"} (GET)."""
        body = self._get("/crm/v3/properties/deals")
        out: dict[str, dict] = {}
        for item in body.get("results") or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            out[str(item["name"])] = {
                "type": item.get("type"),
                "fieldType": item.get("fieldType"),
                "options": [
                    str(o.get("value"))
                    for o in item.get("options") or []
                    if isinstance(o, dict) and o.get("value") is not None
                ],
            }
        return out

    def write_plan_uploaded(self, deal_id: str, value: str) -> None:
        """PATCH `famly_plan_uploaded` to "true" or "false": ONE request, never retried here.
        Called only by the `hubspot-set-plan-uploaded` command.

        Raises:
            ValueError: any other value (nothing sent).
            HubSpotError: the request failed.
        """
        if value not in ("true", "false"):
            raise ValueError("famly_plan_uploaded must be true or false")
        self._call(
            "PATCH",
            f"/crm/v3/objects/deals/{deal_id}",
            json_body={"properties": {PLAN_UPLOADED_PROPERTY: value}},
            attempts=1,
        )

    def write_funding_start(self, deal_id: str, value: str) -> None:
        """PATCH `funding_start_date` to an ISO date (YYYY-MM-DD): ONE request, never retried here.
        Called only by the one-off `hubspot-funding-start-revert`, to put back the funding starts the 2026-12-02
        nightly check moved (Drew, 2026-12-02). Not in WRITABLE_DEAL_PROPERTIES: no other writer may send it.

        Raises:
            ValueError: the value is not an ISO date (nothing sent).
            HubSpotError: the request failed.
        """
        from datetime import date as _date

        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("funding_start_date must be an ISO date")
        _date.fromisoformat(value)
        self._call(
            "PATCH",
            f"/crm/v3/objects/deals/{deal_id}",
            json_body={"properties": {FUNDING_START_PROPERTY: value}},
            attempts=1,
        )

    def write_child_details(self, deal_id: str, properties: dict) -> None:
        """PATCH the child's name, date of birth and URN on an operations deal: ONE request, never retried here.
        Called only by the Famly child sync (FAMLY_SYNC_MODE=live). Values are never logged.

        Raises:
            ValueError: a property outside CHILD_SYNC_PROPERTIES, no properties, a blank value or a date of birth
                that is not an ISO date (nothing sent).
            HubSpotError: the request failed.
        """
        from datetime import date as _date

        extra = set(properties or {}) - set(CHILD_SYNC_PROPERTIES)
        if extra or not properties:
            raise ValueError(f"refusing to write child properties: {sorted(extra) or 'none given'}")
        if any(not isinstance(v, str) or not v.strip() for v in properties.values()):
            raise ValueError("refusing to write a blank child property")
        if CHILD_DOB_PROPERTY in properties:
            value = properties[CHILD_DOB_PROPERTY]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError("child_date_of_birth must be an ISO date")
            _date.fromisoformat(value)
        self._call(
            "PATCH",
            f"/crm/v3/objects/deals/{deal_id}",
            json_body={"properties": {k: v.strip() for k, v in properties.items()}},
            attempts=1,
        )

    def write_contact_details(self, contact_id: str, properties: dict) -> None:
        """PATCH a parent's name, email, phone and address on ONE HubSpot contact: ONE request, never retried here.
        Called only by the Famly contact sync (FAMLY_SYNC_MODE=live). Values are never logged.

        Raises:
            ValueError: a property outside CONTACT_SYNC_PROPERTIES, no properties or a blank value (nothing sent).
            HubSpotError: the request failed.
        """
        extra = set(properties or {}) - set(CONTACT_SYNC_PROPERTIES)
        if extra or not properties:
            raise ValueError(f"refusing to write contact properties: {sorted(extra) or 'none given'}")
        if any(not isinstance(v, str) or not v.strip() for v in properties.values()):
            raise ValueError("refusing to write a blank contact property")
        self._call("PATCH", f"/crm/v3/objects/contacts/{contact_id}",
                   json_body={"properties": {k: v.strip() for k, v in properties.items()}}, attempts=1)

    def write_work_numbers(self, values: dict) -> set:
        """ONE-OFF (`hubspot-work-number-migrate --confirm`, Drew 2026-12-03): set `work_number` on up to 100
        contacts in ONE batch update, never retried. Returns the contact ids HubSpot reports as updated (a 207
        partial answer leaves the others out). Values are never logged.

        Raises:
            ValueError: more than 100, none, or a blank value (nothing sent).
            HubSpotError: the request failed.
        """
        if not values or len(values) > 100:
            raise ValueError("write_work_numbers takes 1 to 100 contacts")
        if any(not isinstance(v, str) or not v.strip() for v in values.values()):
            raise ValueError("refusing to write a blank work_number")
        body = self._call("POST", "/crm/v3/objects/contacts/batch/update",
                          json_body={"inputs": [{"id": str(cid), "properties": {WORK_NUMBER_PROPERTY: v.strip()}}
                                                for cid, v in values.items()]},
                          attempts=1, ok_statuses=(200, 207))
        return {str(r.get("id")) for r in body.get("results") or [] if isinstance(r, dict)}

    def write_restored_email(self, contact_id: str, email: str) -> None:
        """ONE-OFF (`hubspot-email-restore --confirm`, Drew 2026-12-11): put back the `email` HubSpot's Xero app
        blanked on 2026-12-10. ONE PATCH of `email` only, never retried. The caller re-reads the contact just
        before and writes only if its email is still blank. Values are never logged.

        Raises:
            ValueError: a blank value or one without "@" (nothing sent).
            HubSpotError: the request failed (409 = another contact holds that email).
        """
        value = str(email or "").strip()
        if not value or "@" not in value:
            raise ValueError("refusing to write a blank or malformed email")
        self._call("PATCH", f"/crm/v3/objects/contacts/{contact_id}",
                   json_body={"properties": {"email": value}}, attempts=1)

    def write_bill_payer_code(self, contact_id: str, code: str) -> None:
        """`hubspot-bp-code-sync --confirm` (Drew 2026-12-11): set `famly_bill_payer_code` on ONE contact (the
        caller checks it is empty). ONE PATCH of that property only, never retried.

        Raises:
            ValueError: not a BP code (nothing sent).
            HubSpotError: the request failed.
        """
        value = str(code or "").strip().upper()
        if not BP_CODE_SHAPE.match(value):
            raise ValueError("refusing to write a malformed bill payer code")
        self._call("PATCH", f"/crm/v3/objects/contacts/{contact_id}",
                   json_body={"properties": {BILL_PAYER_CODE_PROPERTY: value}}, attempts=1)

    def link_invoice(self, invoice_id: str, to_type: str, to_id: str) -> None:
        """`hubspot-invoice-link --confirm` (Drew 2026-12-11): add HubSpot's default association from ONE invoice to
        ONE contact or deal. ONE request (v4 batch associate-default with one pair), never retried; adds only (an
        existing link is unchanged), never removes.

        Raises:
            ValueError: a target type other than contacts/deals or a non-numeric id (nothing sent).
            HubSpotError: the request failed.
        """
        if to_type not in ("contacts", "deals") or not str(invoice_id).isdigit() or not str(to_id).isdigit():
            raise ValueError("refusing an invoice link other than invoice -> contact/deal by numeric id")
        self._call("POST", f"/crm/v4/associations/invoices/{to_type}/batch/associate/default",
                   json_body={"inputs": [{"from": {"id": str(invoice_id)}, "to": {"id": str(to_id)}}]},
                   attempts=1, ok_statuses=(200, 201, 204))

    @staticmethod
    def _bill_payer_type(label_type: dict) -> dict:
        from actions.onboard_dry_run.links import matches_label

        if not isinstance(label_type, dict) or not isinstance(label_type.get("typeId"), int) \
                or not label_type.get("category") or not matches_label(label_type, BILL_PAYER_LABEL,
                                                                       BILL_PAYER_INTERNAL_NAME):
            raise ValueError("refusing a label that is not the deal-to-contact Bill Payer label")
        return {"associationCategory": str(label_type["category"]), "associationTypeId": label_type["typeId"]}

    def add_bill_payer_label(self, deal_id: str, contact_id: str, label_type: dict, keep_types=()) -> None:
        """Put the Bill Payer label on the deal -> contact link (the Famly contact sync only): ONE POST, never retried.
        `keep_types` are the link's other labels as read ({typeId, category}), sent again so none is lost whether
        HubSpot adds or replaces. Never creates a link the caller has not read (the contact must be on the deal).

        Raises:
            ValueError: `label_type` is not the Bill Payer label (nothing sent).
            HubSpotError: the request failed.
        """
        types = [self._bill_payer_type(label_type)]
        for item in keep_types or ():
            if isinstance(item, dict) and isinstance(item.get("typeId"), int) and item.get("category") \
                    and item["typeId"] != label_type["typeId"]:
                types.append({"associationCategory": str(item["category"]), "associationTypeId": item["typeId"]})
        # POST batch/create (not the single-pair PUT: no PUT outside the plan modules, tests/test_plan_estimate.py).
        self._call("POST", "/crm/v4/associations/deal/contact/batch/create",
                   json_body={"inputs": [{"from": {"id": str(deal_id)}, "to": {"id": str(contact_id)},
                                          "types": types}]},
                   attempts=1, ok_statuses=(200, 201))

    def remove_bill_payer_label(self, deal_id: str, contact_id: str, label_type: dict) -> None:
        """Take ONLY the Bill Payer label off the deal -> contact link (the link and its other labels stay): ONE
        request, never retried (the Famly contact sync only).

        Raises:
            ValueError: `label_type` is not the Bill Payer label (nothing sent).
            HubSpotError: the request failed.
        """
        types = [self._bill_payer_type(label_type)]
        self._call("POST", "/crm/v4/associations/deal/contact/batch/labels/archive",
                   json_body={"inputs": [{"from": {"id": str(deal_id)}, "to": {"id": str(contact_id)},
                                          "types": types}]},
                   attempts=1, ok_statuses=(200, 204))

    def write_plan_status(self, deal_id: str, value: str) -> None:
        """PATCH `famly_plan_status` to `plan_created` or `needs_attention`: ONE request, never retried here.

        Raises:
            ValueError: any other value (nothing sent).
            HubSpotError: the request failed.
        """
        if value not in PLAN_STATUS_VALUES:
            raise ValueError("famly_plan_status must be plan_created or needs_attention")
        self._call("PATCH", f"/crm/v3/objects/deals/{deal_id}",
                   json_body={"properties": {PLAN_STATUS_PROPERTY: value}}, attempts=1)

    def write_plan_change_status(self, deal_id: str, kind: str, value: str, note: str = "") -> None:
        """PATCH the kind's status property (PLAN_CHANGE_STATUS_PROPERTIES; pending | applied | needs_attention) and
        `famly_plan_change_note` (a code, or empty to clear it): ONE request, never retried here.

        Raises:
            ValueError: another kind or status, or a note that is not a code (nothing sent).
            HubSpotError: the request failed.
        """
        if kind not in PLAN_CHANGE_STATUS_PROPERTIES:
            raise ValueError("this plan change kind has no status property")
        if value not in CHANGE_OF_HOURS_STATUS_VALUES:
            raise ValueError("the plan change status must be pending, applied or needs_attention")
        if not isinstance(note, str) or not PLAN_NOTE_PATTERN.fullmatch(note):
            raise ValueError("famly_plan_change_note must be a code")
        self._call("PATCH", f"/crm/v3/objects/deals/{deal_id}",
                   json_body={"properties": {PLAN_CHANGE_STATUS_PROPERTIES[kind]: value,
                                             PLAN_CHANGE_NOTE_PROPERTY: note}}, attempts=1)

    def write_plan_change_applied(self, deal_id: str, kind: str, new_end: date, new_funding_end: date | None) -> None:
        """An end date change is in Famly: in ONE PATCH, never retried here, set the kind's status to applied (note
        cleared), copy the new date(s) over the deal's current ones and clear the request properties.

        Raises:
            ValueError: another kind, a value that is not a date, or a funding reconfirmation without its new funding
                end (nothing sent).
            HubSpotError: the request failed.
        """
        if kind not in PLAN_CHANGE_END_PROPERTIES:
            raise ValueError("this plan change kind has no end date on the deal")
        funding = kind == "funding_reconfirmation"
        if type(new_end) is not date or (funding and type(new_funding_end) is not date):
            raise ValueError("the new end dates must be dates")
        properties = {PLAN_CHANGE_STATUS_PROPERTIES[kind]: CHANGE_OF_HOURS_APPLIED, PLAN_CHANGE_NOTE_PROPERTY: ""}
        properties.update({name: new_end.isoformat() for name in PLAN_CHANGE_END_PROPERTIES[kind]})
        if funding:
            properties.update({name: new_funding_end.isoformat() for name in FUNDING_END_PROPERTIES})
        properties.update({name: "" for name in PLAN_CHANGE_REQUEST_PROPERTIES[kind]})
        self._call("PATCH", f"/crm/v3/objects/deals/{deal_id}", json_body={"properties": properties}, attempts=1)

    def write_deposit_status(self, deal_id: str, value: str) -> None:
        """PATCH `famly_deposit_status` to `deposit_added`, `needs_attention` or `deposit_paid`: ONE request, never retried.

        Raises:
            ValueError: any other value (nothing sent).
            HubSpotError: the request failed.
        """
        if value not in DEPOSIT_STATUS_VALUES:
            raise ValueError("famly_deposit_status must be deposit_added, needs_attention or deposit_paid")
        self._call("PATCH", f"/crm/v3/objects/deals/{deal_id}",
                   json_body={"properties": {DEPOSIT_STATUS_PROPERTY: value}}, attempts=1)

    def write_followup(self, deal_id: str, value: str) -> None:
        """PATCH `famly_followup` to one of FOLLOWUP_VALUES: ONE request, never retried.

        Raises:
            ValueError: any other value (nothing sent).
            HubSpotError: the request failed (e.g. the property does not exist yet).
        """
        if value not in FOLLOWUP_VALUES:
            raise ValueError("famly_followup must be one of " + ", ".join(FOLLOWUP_VALUES))
        self._call("PATCH", f"/crm/v3/objects/deals/{deal_id}",
                   json_body={"properties": {FOLLOWUP_PROPERTY: value}}, attempts=1)

    def write_plan_note(self, deal_id: str, note: str) -> None:
        """PATCH `famly_plan_note` to a CODE (PLAN_NOTE_PATTERN) or to "" (clears it): ONE request, never retried.

        Raises:
            ValueError: anything that is not a code (nothing sent).
            HubSpotError: the request failed.
        """
        if not isinstance(note, str) or not PLAN_NOTE_PATTERN.match(note):
            raise ValueError("famly_plan_note must be a code (a-z 0-9 _ : . , -) or empty")
        self._call("PATCH", f"/crm/v3/objects/deals/{deal_id}",
                   json_body={"properties": {PLAN_NOTE_PROPERTY: note}}, attempts=1)

    def move_adhoc_to_invoice_sent(self, deal_id: str) -> None:
        """Move an AD HOC deal from Approved to Invoice Sent: ONE PATCH of `dealstage`, never retried. Called only by
        the ad hoc worker after its invoice was sent (Drew, 2026-12-02). Both stage ids are looked up by name in the
        Ad Hoc pipeline (never guessed) and the deal must be at Approved now.

        Raises:
            ValueError: the stages are not exactly one each, or the deal is not at Approved (nothing sent).
            HubSpotError: a read or the request failed.
        """
        def norm(text):
            return " ".join(str(text or "").split()).casefold()

        ids = {}
        for stage_id, (pipeline, stage) in self.stage_names().items():
            if norm(pipeline) == ADHOC_PIPELINE_LABEL and norm(stage) in (ADHOC_STAGE_APPROVED, ADHOC_STAGE_INVOICE_SENT):
                ids.setdefault(norm(stage), []).append(stage_id)
        approved, sent = ids.get(ADHOC_STAGE_APPROVED, []), ids.get(ADHOC_STAGE_INVOICE_SENT, [])
        if len(approved) != 1 or len(sent) != 1:
            raise ValueError("ad hoc Approved / Invoice Sent stage not found exactly once")
        if str(self.get_deal(str(deal_id)).get("dealstage") or "") != approved[0]:
            raise ValueError("the deal is not at Approved in the Ad Hoc pipeline")
        self._call("PATCH", f"/crm/v3/objects/deals/{deal_id}",
                   json_body={"properties": {"dealstage": sent[0]}}, attempts=1)

    def write_deal_properties(self, deal_id: str, properties: dict) -> None:
        """PATCH the deal's sync properties.

        Raises:
            ValueError: a property outside WRITABLE_DEAL_PROPERTIES (nothing sent).
            HubSpotError: the request failed.
        """
        extra = set(properties) - WRITABLE_DEAL_PROPERTIES
        if extra or not properties:
            raise ValueError(f"refusing to write deal properties: {sorted(extra) or 'none given'}")
        self._call(
            "PATCH",
            f"/crm/v3/objects/deals/{deal_id}",
            json_body={"properties": {k: str(v) for k, v in properties.items()}},
        )
