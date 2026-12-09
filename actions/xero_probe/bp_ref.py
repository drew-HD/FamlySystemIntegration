"""famly-bill-payer-ref-probe: can Famly set a bill payer's externalId (the BP code) WITHOUT clearing anything?

`billPayers.update` (public API) requires the name; every other field is optional, and it is unknown whether an
omitted field is kept or cleared (bank details included). This probe answers that on ONE bill payer whose
children are ALL verified test children (isTestChild), and on nothing else.

  read    prints the bill payer's externalId and which fields are set (set/empty only, never a value).
  update  (--confirm) sends {billPayerId, siteId, name (echoed), externalId: PROBE_REF}, reads back and reports
          every field as same / changed / CLEARED; then a second update puts the old externalId back and reads
          again. At most MAX_WRITES writes. Values are compared in memory only; never printed, logged or saved.
"""

import copy
from pathlib import Path
from typing import Any, Callable

from actions.testchild_seed import runner as seed

HERE = Path(__file__).parent
READ_QUERY = HERE / "bp_ref_read.graphql"
UPDATE_MUTATION = HERE / "bp_ref_update.graphql"
STEPS = ("read", "update")
PROBE_REF = "BP-PROBE"
MAX_WRITES = 2
FIELDS = ("name", "phone", "address", "email", "accountNumber", "sortCode", "note", "externalId")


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


def _update(gql, node: dict, external_id: str) -> None:
    gql.execute(query_path=UPDATE_MUTATION, operation_name="XeroBpRefUpdate", variables={"billPayers": [{
        "billPayerId": node["billPayerId"], "siteId": node["siteId"], "name": node["name"],
        "externalId": external_id}]})


def run(steps: list[str], confirm: bool, site_id: str, bill_payer_id: str, gql, rest,
        out: Callable[[str], None] = print) -> dict:
    steps = list(dict.fromkeys(steps))
    if not steps or any(s not in STEPS for s in steps):
        raise ProbeRefused(f"choose --step from {', '.join(STEPS)}")
    if "update" in steps and not confirm:
        raise ProbeRefused("the update step needs --confirm")

    def verified() -> dict:
        node = read_bill_payer(gql, site_id, bill_payer_id)
        if not node or node.get("deletedAt"):
            raise ProbeRefused("bill payer not found at that site (or deleted); nothing written")
        children = [c.get("childId") for c in node.get("children") or [] if isinstance(c, dict)]
        if not children or not all(c and seed.is_test_child(rest.get(f"/v2/children/{c}/summary")) for c in children):
            raise ProbeRefused("the bill payer has a child that is not a verified test child; nothing written")
        return node

    node = verified()
    result = {"bill_payer_id": bill_payer_id, "externalId_before": node.get("externalId")}
    out(f"bill payer {bill_payer_id}: externalId {node.get('externalId')!r}")
    out("fields set: " + ", ".join(f"{f}={'set' if _set(node.get(f)) else 'empty'}" for f in FIELDS if f != "externalId"))
    if "update" not in steps:
        return result

    writes = 0
    original = node.get("externalId") or ""
    try:
        _update(gql, node, PROBE_REF)
        writes += 1
        after = verified()
        result["set_ok"] = after.get("externalId") == PROBE_REF
        result["after_set"] = compare(node, after)
        out(f"after setting {PROBE_REF!r}: externalId {'OK' if result['set_ok'] else repr(after.get('externalId'))}")
        out("  " + ", ".join(f"{k}={v}" for k, v in result["after_set"].items()))
    finally:
        # always try to put the old externalId back, even if the set or its read-back failed
        if writes < MAX_WRITES:
            try:
                _update(gql, node, original)
                writes += 1
            except Exception:  # noqa: BLE001 - report, never hide
                out(f"RESTORE FAILED: externalId may still be {PROBE_REF!r}; reset it by hand")
                raise
    restored = verified()
    stored = restored.get("externalId")
    result["restored"] = (stored or "") == original
    result["restored_as"] = "null" if stored is None else ("empty string" if stored == "" else "value")
    result["after_restore"] = compare(node, restored)
    out(f"restored externalId: {'OK' if result['restored'] else 'NO: ' + repr(stored)} "
        f"(stored as {result['restored_as']}; before: {'null' if node.get('externalId') is None else 'set'})")
    out("  " + ", ".join(f"{k}={v}" for k, v in result["after_restore"].items()))
    if any(v == "CLEARED" for v in result.get("after_set", {}).values()):
        out("WARNING: the update CLEARED fields it was not given; fix them by hand on this test bill payer.")
    return result
