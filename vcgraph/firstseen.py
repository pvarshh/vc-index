"""When each company first appeared on a firm's own portfolio listing, as we saw it.

A firm's current portfolio page lists survivors: it drops companies that died,
so a listing seen only today can't count toward mortality. A company that
appears after we started reading the page is different: we saw it arrive,
before it had any chance to die and be taken down. This register keeps, for
every listing source, the day each (firm, company) pair first showed up, and
`mark` turns a current listing first seen after the source's start into a
counted, dated one (round_key "listed:new").

Tracked: the generic portfolio crawl (its "listed:now" rows) and the
single-firm connectors (a16z, Accel, Sequoia, ...). The first time a source or
a firm is read, everything listed is the baseline: not new, and so is all of the
first day's reading. A run that adds more than MAX_NEW_SHARE of a source's or a
firm's listings at once is a parser change or a redesign of the firm's site,
not a wave of investments: those join the baseline too.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from pathlib import Path

from .records import ROOT

PATH = ROOT / "data" / "first_seen.json"
BASE = "base"
MAX_NEW_SHARE = 0.25
MIN_SURGE = 50          # fewer new listings than this in one run are never a surge
MIN_FIRM_SURGE = 10     # nor fewer than this for one firm
OWN_DATE_DAYS = 365     # a firm's own date for the deal, if no older than this before we saw it


def tracked_sources() -> set[str]:
    """The generic crawl and the single-firm connectors (on the firm cadence)."""
    from .connectors import all_connectors
    from .pipeline import DERIVED, PLAN
    return {"portfolios"} | {k for k in all_connectors() if k not in PLAN and k not in DERIVED}


def _listing(source: str, row: dict) -> bool:
    return row.get("round_key") == "listed:now" if source == "portfolios" else not row.get("round_key")


class Register:
    def __init__(self, path: Path = PATH, today: str | None = None):
        self.path = path
        self.today = today or dt.date.today().isoformat()
        try:
            self.data: dict[str, dict] = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.stats: dict[str, int] = {}

    def update(self, source: str, rows: list[dict]) -> None:
        """Stamp listings of `source` not seen before with today's date."""
        pairs = {f"{r['firm_key']}|{r['company_key']}" for r in rows if _listing(source, r)}
        entry = self.data.get(source)
        if entry is None:
            self.data[source] = {"since": self.today, "pairs": dict.fromkeys(pairs, BASE)}
            return
        seen = entry["pairs"]
        fresh = pairs - seen.keys()
        if not fresh:
            return
        held = Counter(p.split("|", 1)[0] for p in seen)
        added = Counter(p.split("|", 1)[0] for p in fresh)
        surge = len(fresh) >= MIN_SURGE and len(fresh) > MAX_NEW_SHARE * max(1, len(seen))
        firm_surge = {f for f, n in added.items()
                      if held[f] and n >= MIN_FIRM_SURGE and n > MAX_NEW_SHARE * held[f]}
        first_day = entry["since"] >= self.today
        for p in fresh:
            f = p.split("|", 1)[0]
            seen[p] = BASE if (first_day or surge or not held[f] or f in firm_surge) else self.today
        if surge:
            self.stats[f"{source}: listings added at once, kept as baseline"] = len(fresh)
        if firm_surge:
            self.stats[f"{source}: firms whose listing grew at once, kept as baseline"] = len(firm_surge)

    def mark(self, source: str, row: dict) -> dict:
        """The row as a counted new listing if it first appeared after the baseline."""
        entry = self.data.get(source)
        if not entry or not _listing(source, row):
            return row
        first = entry["pairs"].get(f"{row['firm_key']}|{row['company_key']}")
        if not first or first == BASE:
            return row
        own = (row.get("date") or "")[:10]  # '2026', '2026-06' or '2026-06-15'
        oldest = (dt.date.fromisoformat(first) - dt.timedelta(days=OWN_DATE_DAYS)).isoformat()
        if own and own < oldest[:len(own)]:
            return row  # the firm dates the deal years back: an old holding newly shown, not a new deal
        return {**row, "round_key": "listed:new", "date": own if own and own <= first[:len(own)] else first}

    def save(self) -> None:
        tmp = self.path.with_name(self.path.name + ".part")
        tmp.write_text(json.dumps(self.data, separators=(",", ":"), sort_keys=True))
        tmp.replace(self.path)
