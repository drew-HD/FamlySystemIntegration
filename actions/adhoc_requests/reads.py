"""Read Famly purchases (the PurchasesOverviewList query the Famly app uses on its Purchases page). Read-only.

`fetch(client, approved=..., max_pages=...)` reads every catalogued nursery (reference/catalogue.json `sites`),
one call per nursery so each purchase carries its nursery label, following the cursor. A failed call, no
configured nursery, or (for `fetch`) the page cap reached RAISES:
the runner then does nothing that pass, so a Famly outage never looks like "every request was resolved".
Names are held in memory for the Slack message only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from integrations import catalogue

QUERY_PATH = Path(__file__).with_name("purchases.graphql")
OPERATION = "PurchasesOverviewList"
PAGE_SIZE = 100


@dataclass
class Booking:
    day: str            # YYYY-MM-DD
    label: str          # "Afternoon 13:00-18:30" or a product title


@dataclass
class Purchase:
    id: str
    site: str                       # nursery label, e.g. "Westminster"
    child_id: str
    child_name: str
    room: str
    created_at: str | None
    approved_at: str | None
    approved_by: str | None
    rejected_at: str | None
    rejected_by: str | None
    rejection_message: str | None
    total: str | None
    note: str | None
    bookings: list = field(default_factory=list)
    session_days: list = field(default_factory=list)   # YYYY-MM-DD, sessions only (no products)

    @property
    def pending(self) -> bool:
        return not self.approved_at and not self.rejected_at


def sites() -> list[tuple[str, str]]:
    """(label, institutionId) for every catalogued nursery, in file order, without duplicates."""
    out, seen = [], set()
    for code, entry in catalogue.load_sites().items():
        inst = entry.get("institutionId") if isinstance(entry, dict) else None
        if inst and inst not in seen:
            seen.add(inst)
            out.append((entry.get("label") or code, inst))
    return out


def _name(node) -> str | None:
    return ((node or {}).get("name") or {}).get("fullName") if isinstance(node, dict) else None


def _hhmm(value) -> str:
    return value[:5] if isinstance(value, str) else "?"


def _bookings(raw: dict) -> list[Booking]:
    out = []
    for b in raw.get("sessionBookings") or []:
        title = (((b.get("sessionAvailability") or {}).get("session") or {}).get("title")) or "Session"
        time = b.get("sessionTime") or {}
        out.append(Booking(b.get("purchaseDate") or "?", f"{title} {_hhmm(time.get('from'))}-{_hhmm(time.get('to'))}"))
    for b in raw.get("productBookings") or []:
        title = (((b.get("productAvailability") or {}).get("product") or {}).get("title")) or "Product"
        out.append(Booking(b.get("purchaseDate") or "?", title))
    return sorted(out, key=lambda b: b.day)


def parse(raw: dict, site: str) -> Purchase | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    child = raw.get("child") or {}
    return Purchase(
        id=raw["id"], site=site, child_id=child.get("id") or "", child_name=_name(child) or "",
        room=((child.get("group") or {}).get("title")) or "",
        created_at=raw.get("createdAt"), approved_at=raw.get("approvedAt"), approved_by=_name(raw.get("approvedBy")),
        rejected_at=raw.get("rejectedAt"), rejected_by=_name(raw.get("rejectedBy")),
        rejection_message=raw.get("rejectionMessage"), total=raw.get("total"), note=raw.get("note"),
        bookings=_bookings(raw),
        session_days=sorted(b["purchaseDate"] for b in raw.get("sessionBookings") or [] if b.get("purchaseDate")),
    )


class IncompleteRead(RuntimeError):
    """The read could not cover every purchase (no nurseries configured, or the page cap reached)."""


def fetch_all(client, *, approved: bool | None = None, rejected: bool | None = None,
              max_pages: int = 10) -> tuple[list[Purchase], bool]:
    """(purchases matching the filter across all nurseries, complete). `complete` is False when the page cap was
    reached with a cursor left. Raises IncompleteRead when no nursery is configured, and on any failed call."""
    nurseries = sites()
    if not nurseries:
        raise IncompleteRead("no institutionId in reference/catalogue.json sites")
    out: list[Purchase] = []
    complete = True
    for label, inst in nurseries:
        after = None
        for page_no in range(max_pages):
            variables = {"institutionSetIds": [inst], "count": PAGE_SIZE, "ordering": "ByCreation"}
            if approved is not None:
                variables["approved"] = approved
            if rejected is not None:
                variables["rejected"] = rejected
            if after:
                variables["after"] = after
            body = client.execute(QUERY_PATH, variables, OPERATION)
            page = (((body.get("data") or {}).get("finance") or {}).get("purchases") or {}).get("filter")
            if not isinstance(page, dict):
                raise RuntimeError("purchases response has no filter page")
            rows = page.get("purchases") or []
            out.extend(p for p in (parse(r, label) for r in rows) if p)
            after = page.get("cursor")
            if len(rows) < PAGE_SIZE or not after:
                break
            if page_no == max_pages - 1:
                complete = False
    return out, complete


def fetch(client, *, approved: bool | None = None, rejected: bool | None = None, max_pages: int = 10) -> list[Purchase]:
    """Like fetch_all, but every purchase or nothing: raises IncompleteRead when the page cap is reached."""
    out, complete = fetch_all(client, approved=approved, rejected=rejected, max_pages=max_pages)
    if not complete:
        raise IncompleteRead(f"more than {max_pages} pages of purchases")
    return out
