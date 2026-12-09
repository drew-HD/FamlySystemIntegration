"""Step 1 of the Famly -> Xero sync: read-only probes. Nothing is written to Xero or Famly.

  xero-probe           per site (one Xero custom connection each): gets a token, checks the connection reaches
                       exactly the expected company (core/xero.py SITE_ORGS), prints the granted scopes and
                       checks the accounts the sync posts to (REQUIRED_ACCOUNTS) exist, are active and typed right.
  famly-invoice-probe  reads one site's Famly invoices (per bill payer, up to --limit payers) and tallies the
                       line shape the account rules depend on: line types (which one is a deposit?), keys per
                       type, lines spanning two months, billed month vs invoice month, invoices with more than
                       one child. Also tries one site-wide listing (no billPayerIds) for the later worker.

Printed: ids, types, counts, account codes and names. Raw responses go to reports/xero_probe/ (gitignored;
they can hold names, which reports/ may keep).
"""

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from core import xero

REPORTS = Path("reports/xero_probe")
# code -> Xero account type the sync expects (Drew 2026-12-09).
REQUIRED_ACCOUNTS = {
    "1000": "REVENUE",   # Nursery Parent Fee Revenue: fees for the invoice's own month
    "1010": "REVENUE",   # Ad Hoc & Emergency Fee Revenue
    "7000": "CURRLIAB",  # Nursery Placement Deposits
    "7100": "CURRLIAB",  # Deferred income - Nursery fees invoiced in advance
}
SITES = tuple(xero.SITE_ORGS)
EXAMPLES_PER_TYPE = 3


def _save(name: str, body: Any) -> str | None:
    try:
        REPORTS.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = REPORTS / f"{name}_{stamp}.json"
        path.write_text(json.dumps(body, indent=2, default=str))
        return str(path)
    except OSError:
        return None


# --------------------------------------------------------------------------------------------------- #
# xero-probe
# --------------------------------------------------------------------------------------------------- #
def check_accounts(accounts: list[dict]) -> list[str]:
    """One problem line per required account that is missing, archived or of another type."""
    by_code = {str(a.get("Code") or ""): a for a in accounts if isinstance(a, dict)}
    problems = []
    for code, wanted in REQUIRED_ACCOUNTS.items():
        acc = by_code.get(code)
        if acc is None:
            problems.append(f"{code}: missing")
        elif acc.get("Status") != "ACTIVE":
            problems.append(f"{code}: status {acc.get('Status')}")
        elif acc.get("Type") != wanted:
            problems.append(f"{code}: type {acc.get('Type')}, expected {wanted}")
    return problems


def xero_probe(make_client: Callable[[str], Any], sites=SITES, out: Callable[[str], None] = print) -> dict:
    """One site's failure (missing settings, wrong company, HTTP error) is reported and the next site runs."""
    result = {}
    for site in sites:
        try:
            client = make_client(site)
            accounts = client.accounts()
        except (xero.XeroError, xero.XeroConfigError) as exc:
            out(f"{site}: FAILED: {exc}")
            result[site] = {"ok": False, "error": str(exc)}
            continue
        _save(f"accounts_{site}", accounts)
        problems = check_accounts(accounts)
        result[site] = {"ok": not problems, "problems": problems, "scopes": client.granted_scopes}
        out(f"{site} -> {xero.SITE_ORGS[site]} ({client.tenant_id()}): accounts {'OK' if not problems else 'PROBLEMS'}")
        out(f"  granted scopes: {client.granted_scopes or '(none listed)'}")
        for line in problems:
            out(f"  {line}")
        names = {str(a.get("Code")): a.get("Name") for a in accounts if isinstance(a, dict)}
        for code in REQUIRED_ACCOUNTS:
            if code in names:
                out(f"  {code}  {names[code]}")
    return result


# --------------------------------------------------------------------------------------------------- #
# famly-invoice-probe
# --------------------------------------------------------------------------------------------------- #
def _invoices(body: Any) -> list[dict] | None:
    """The invoice list from a /v2/invoicing/invoices response (a list, or a dict holding one), else None."""
    if isinstance(body, list):
        return [i for i in body if isinstance(i, dict)]
    if isinstance(body, dict):
        for key in ("invoices", "result", "items"):
            if isinstance(body.get(key), list):
                return [i for i in body[key] if isinstance(i, dict)]
    return None


def _month(value: Any) -> str | None:
    text = str(value or "")
    return text[:7] if len(text) >= 7 and text[4] == "-" else None


class Tally:
    def __init__(self):
        self.invoices = 0
        self.invoice_kinds = Counter()        # (type, status)
        self.line_types = Counter()
        self.line_keys = defaultdict(Counter)  # line type -> key names
        self.spanning = Counter()             # line type -> lines whose from/to months differ
        self.billed_vs_invoice = defaultdict(Counter)  # line type -> same / later / earlier / no_dates
        self.negative = Counter()
        self.multi_child_invoices = 0
        self.multi_month_invoices = 0
        self.examples = defaultdict(list)     # line type -> invoice ids
        self.shapes = Counter()               # unknown response shapes (top-level key names)
        self.paged = 0                        # responses saying there is a further page (undercounted)
        self.errors = Counter()               # HTTP status of bill payers whose read failed

    def add_invoice(self, inv: dict) -> None:
        self.invoices += 1
        self.invoice_kinds[(str(inv.get("type")), str(inv.get("status")))] += 1
        inv_month = _month(inv.get("date"))
        if len(inv.get("coveringMonths") or []) > 1:
            self.multi_month_invoices += 1
        children = set()
        for line in inv.get("lines") or []:
            if not isinstance(line, dict):
                continue
            kind = str(line.get("type"))
            self.line_types[kind] += 1
            self.line_keys[kind].update(sorted(line))
            if line.get("childId"):
                children.add(line["childId"])
            try:
                if float(line.get("amount") or 0) < 0:
                    self.negative[kind] += 1
            except (TypeError, ValueError):
                pass
            start, end = _month(line.get("from")), _month(line.get("to"))
            if start and end and start != end:
                self.spanning[kind] += 1
            if not start or not inv_month:
                self.billed_vs_invoice[kind]["no_dates"] += 1
            elif start == inv_month:
                self.billed_vs_invoice[kind]["same_month"] += 1
            elif start > inv_month:
                self.billed_vs_invoice[kind]["later_month"] += 1
            else:
                self.billed_vs_invoice[kind]["earlier_month"] += 1
            if inv.get("id") not in self.examples[kind] and len(self.examples[kind]) < EXAMPLES_PER_TYPE:
                self.examples[kind].append(inv.get("id"))
        if len(children) > 1:
            self.multi_child_invoices += 1

    def lines(self) -> list[str]:
        out = [f"invoices: {self.invoices}  multi-child: {self.multi_child_invoices}  "
               f"multi-month: {self.multi_month_invoices}"]
        for (kind, status), n in sorted(self.invoice_kinds.items()):
            out.append(f"  invoice type {kind} status {status}: {n}")
        for kind, n in self.line_types.most_common():
            out.append(f"line type {kind}: {n}  spanning months: {self.spanning[kind]}  negative: {self.negative[kind]}")
            out.append(f"  billed vs invoice month: {dict(self.billed_vs_invoice[kind])}")
            out.append(f"  keys: {', '.join(sorted(self.line_keys[kind]))}")
            out.append(f"  example invoice ids: {', '.join(str(i) for i in self.examples[kind])}")
        if self.paged:
            out.append(f"PAGED responses (more not read, counts low): {self.paged}")
        for status, n in sorted(self.errors.items()):
            out.append(f"bill payer reads failed with HTTP {status}: {n}")
        for shape, n in self.shapes.items():
            out.append(f"UNKNOWN response shape {shape}: {n}")
        return out


def famly_invoice_probe(site: str, rest, bill_payer_ids: list[str], institution_id: str, *, limit: int = 50,
                        since: date | None = None, out: Callable[[str], None] = print) -> dict:
    from actions.deposit import famly  # the one existing invoice read
    from core.rest_client import RestHTTPError

    since = since or (date.today() - timedelta(days=60))
    target = f"Famly.Daycare:Institution|{institution_id}"
    try:
        site_wide = _invoices(rest.get("/v2/invoicing/invoices", params={"target": target}))
        site_note = "unknown shape" if site_wide is None else f"{len(site_wide)} invoice(s)"
    except RestHTTPError as exc:
        site_note = f"HTTP {exc.status_code}"
    out(f"{site}: site-wide invoice listing (no billPayerIds): {site_note}")

    tally, raw = Tally(), {}
    payers = sorted(set(bill_payer_ids))[:limit]
    for bp in payers:
        try:
            body = famly.list_invoices(rest, institution_id, bp)
        except RestHTTPError as exc:
            tally.errors[exc.status_code] += 1
            continue
        raw[bp] = body
        if isinstance(body, dict) and body.get("next"):
            tally.paged += 1
        invoices = _invoices(body)
        if invoices is None:
            tally.shapes[",".join(sorted(body)) if isinstance(body, dict) else type(body).__name__] += 1
            continue
        for inv in invoices:
            if (inv.get("date") or "") >= since.isoformat():
                tally.add_invoice(inv)
    saved = _save(f"famly_invoices_{site}", raw)
    out(f"{site}: {len(payers)} of {len(set(bill_payer_ids))} bill payer(s) read, invoices dated from {since}")
    for line in tally.lines():
        out(line)
    if saved:
        out(f"raw responses: {saved}")
    return {"site": site, "invoices": tally.invoices, "line_types": dict(tally.line_types)}
