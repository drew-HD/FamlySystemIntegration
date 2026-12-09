"""famly-bill-payer-ref-probe: can Famly set a bill payer's externalId (the BP code) WITHOUT clearing anything?

`billPayers.update` (public API) REPLACES the bill payer: probe 2026-12-09 showed a minimal update (name +
externalId) CLEARED phone and email, and an empty externalId was ignored (not cleared). So the only safe update
is an ECHO: read the bill payer fresh, send every input field back exactly as read, change only externalId,
read again and compare. This probe tries that on ONE bill payer whose children are ALL verified test children.

  read    prints the bill payer's externalId and which fields are set (set/empty only, never a value).
  echo    (--confirm) ONE write: every field as just read + externalId = PROBE_REF; reads back and reports every
          field as same / changed / CLEARED. No restore write (Famly ignores an empty externalId). Values are
          held in memory only; never printed, logged or saved.
"""

import copy
from pathlib import Path
from typing import Any, Callable

from actions.testchild_seed import runner as seed

HERE = Path(__file__).parent
READ_QUERY = HERE / "bp_ref_read.graphql"
UPDATE_MUTATION = HERE / "bp_ref_update.graphql"
STEPS = ("read", "echo")
PROBE_REF = "BP-PROBE-2"
MAX_WRITES = 1
FIELDS = ("name", "phone", "address", "email", "accountNumber", "sortCode", "note", "externalId",
          # not in BillPayerUpdateInput: compared only, to catch the replace wiping them
          "accountDetails", "billingReference", "socialSecurityNumber", "tags", "invoiceRecipients")


class ProbeRefused(Exception):
    pass


def read_bill_payer(gql, site_id: str, bill_payer_id: str) -> dict | None:
    cursor = None
    while True:
        body = gql.execute(query_path=READ_QUERY, variables={"siteIds": [site_id], "next": cursor},
                           operation_name="XeroBpRefRead")
        listing = ((body.get("data") or {}).get("billPayers") or {}).get("listBySiteIds") or {}
        for node in listing.get("result") or []:
            if isinstance(node, dict) and node.get("billPayerId") == bill_payer_id:
                return copy.deepcopy(node)  # a later read must never change the "before" snapshot
        cursor = listing.get("next")
        if not cursor:
            return None


def _set(value: Any) -> bool:
    if isinstance(value, list):
        return any(_set(v) for v in value)
    if isinstance(value, dict):
        return any(_set(v) for v in value.values())
    return bool(str(value or "").strip())


def compare(before: dict, after: dict, skip=("externalId",)) -> dict:
    """field -> same / changed / CLEARED / added. Values never leave this function."""
    out = {}
    for f in FIELDS:
        if f in skip:
            continue
        b, a = before.get(f), after.get(f)
        if b == a:
            out[f] = "same"
        elif _set(b) and not _set(a):
            out[f] = "CLEARED"
        elif not _set(b) and _set(a):
            out[f] = "added"
        else:
            out[f] = "changed"
    return out


ADDRESS_KEYS = ("street", "zip", "city", "state", "country")


def echo_body(node: dict, external_id: str) -> dict:
    """Every BillPayerUpdateInput field exactly as read; only externalId differs. A field read as null is sent as
    null (omitting it would clear it just the same)."""
    address = node.get("address")
    return {"billPayerId": node["billPayerId"], "siteId": node["siteId"], "name": node["name"],
            "phone": node.get("phone"),
            "address": {k: address.get(k) for k in ADDRESS_KEYS} if isinstance(address, dict) else None,
            "email": node.get("email"), "accountNumber": node.get("accountNumber"),
            "sortCode": node.get("sortCode"), "note": node.get("note"), "externalId": external_id}


def run(steps: list[str], confirm: bool, site_id: str, bill_payer_id: str, gql, rest,
        out: Callable[[str], None] = print) -> dict:
    steps = list(dict.fromkeys(steps))
    if not steps or any(s not in STEPS for s in steps):
        raise ProbeRefused(f"choose --step from {', '.join(STEPS)}")
    if "echo" in steps and not confirm:
        raise ProbeRefused("the echo step needs --confirm")

    def verified() -> dict:
        node = read_bill_payer(gql, site_id, bill_payer_id)
        if not node or node.get("deletedAt"):
            raise ProbeRefused("bill payer not found at that site (or deleted); nothing written")
        children = [c.get("childId") for c in node.get("children") or [] if isinstance(c, dict)]
        if not children or not all(c and seed.is_test_child(rest.get(f"/v2/children/{c}/summary")) for c in children):
            raise ProbeRefused("the bill payer has a child that is not a verified test child; nothing written")
        return node

    node = verified()  # the fresh read the echo is built from
    result = {"bill_payer_id": bill_payer_id, "externalId_before": node.get("externalId")}
    out(f"bill payer {bill_payer_id}: externalId {node.get('externalId')!r}")
    out("fields set: " + ", ".join(f"{f}={'set' if _set(node.get(f)) else 'empty'}" for f in FIELDS if f != "externalId"))
    if "echo" not in steps:
        return result

    gql.execute(query_path=UPDATE_MUTATION, operation_name="XeroBpRefUpdate",
                variables={"billPayers": [echo_body(node, PROBE_REF)]})
    after = verified()
    result["set_ok"] = after.get("externalId") == PROBE_REF
    result["after_echo"] = compare(node, after)
    out(f"after the echo with {PROBE_REF!r}: externalId {'OK' if result['set_ok'] else repr(after.get('externalId'))}")
    out("  " + ", ".join(f"{k}={v}" for k, v in result["after_echo"].items()))
    bad = [k for k, v in result["after_echo"].items() if v != "same"]
    out("ECHO SAFE: every field unchanged" if not bad and result["set_ok"]
        else f"WARNING: fields not unchanged: {', '.join(bad) or '-'}; fix them by hand on this test bill payer.")
    return result
