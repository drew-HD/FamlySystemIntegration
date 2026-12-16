"""registry-remove: delete children from the registry for good (and undo that). Writes ONLY the registry: never Famly
or HubSpot. Names go to the terminal only (CLAUDE.md); the log gets ids, the reason and counts."""

import argparse
import csv
import logging
import sys
from pathlib import Path

from core.logging_setup import configure_logging

from . import refresh, store

NAME = "registry-remove"
HELP = ("Delete children from the children registry and keep them out of it (the nightly refresh skips them). Lists "
        "what would go unless --confirm. Never touches Famly or HubSpot. --allow-again undoes the exclusion")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--child-id", action="append", required=True, metavar="ID", help="Famly child id (repeatable)")
    parser.add_argument("--reason", choices=store.REASONS, default=store.REQUESTED)
    parser.add_argument("--allow-again", action="store_true", help="Let these children back in instead")
    parser.add_argument("--confirm", action="store_true", help="Make the change (otherwise list only)")


def scrub_reports(child_ids: set, deal_ids: set, folder: Path | None = None) -> int:
    """Drop the children's lines (they carry names) from the kept nightly refresh reports."""
    dropped = 0
    for path in sorted(Path(folder or refresh.REPORTS_DIR).glob("registry_refresh*_2*.csv")):
        with path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        keep = [r for r in rows if not (len(r) > 2 and (r[1] in child_ids or r[2] in deal_ids))]
        if len(keep) < len(rows):
            dropped += len(rows) - len(keep)
            temp = path.with_suffix(".tmp")
            with temp.open("w", newline="", encoding="utf-8") as handle:
                csv.writer(handle).writerows(keep)
            temp.replace(path)
    return dropped


def handle(args: argparse.Namespace):
    ids = list(dict.fromkeys(i.strip() for i in args.child_id))
    excluded = store.excluded_ids()
    found = {i: store.by_child_id(i) for i in ids}
    unknown = [i for i in ids if (i not in excluded if args.allow_again else not found[i] and i not in excluded)]
    if unknown:                                   # a mistyped id: nothing is done for any of them
        print(f"Not {'excluded' if args.allow_again else 'in the registry'}, nothing done: {', '.join(unknown)}",
              file=sys.stderr)
        raise SystemExit(3)
    for i in ids:
        child = found[i]
        print(f"{i}  {child.full_name if child else '(no row)'}  {(child.site_code if child else '') or ''}  "
              f"deals: {', '.join(d for d, _ in child.deals) if child and child.deals else 'none'}", file=sys.stderr)
    action = "allow_again" if args.allow_again else "remove"
    if not args.confirm:
        return {"mode": "list", "action": action, "children": len(ids), "note": "add --confirm to do it"}
    configure_logging()
    log = logging.getLogger(__name__)
    rows = lines = 0
    if not args.allow_again:          # before the removal: a re-run could no longer tell which deals were theirs
        lines = scrub_reports(set(ids), {d for c in found.values() if c for d, _ in c.deals})
    for i in ids:
        if args.allow_again:
            store.allow_child(i)
        else:
            rows += sum(store.remove_child(i, args.reason).values())
        log.info("registry-remove: %s child=%s reason=%s", action, i, args.reason)
    result = {"mode": "confirm", "action": action, "children": len(ids), "rowsDeleted": rows}
    if not args.allow_again:
        result["reportLinesDeleted"] = lines
    return result
