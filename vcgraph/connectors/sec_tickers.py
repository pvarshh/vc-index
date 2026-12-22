"""SEC's list of companies listed on a U.S. exchange (company_tickers_exchange.json).

One file, updated daily by the SEC: every operating company with a ticker on
NYSE, Nasdaq, NYSE American or Cboe, with its CIK. A startup files Form D under
the same CIK it later files its IPO under, so the file says which of the graph's
SEC filers are public today: Instacart's Form D filer, "Maplebear Inc.", trades
as CART. That fills two gaps the other sources leave. A company whose old domain
is gone but which trades today is not dead, and when Jay Ritter's IPO list has
the same ticker under a name that agrees, the IPO and its date belong to it.

Only CIKs that a source we may share already gave (Form D, Form ADV) are staged,
so this source adds no companies of its own. A listed company with no IPO in
Ritter's list (a SPAC merger, a direct listing, an IPO after 2025) gets an
"operating" record dated today: alive and public, its exit date unknown.

License: U.S. government work, public domain.
"""

from __future__ import annotations

import datetime as dt
import json
import re

from ..http import download
from ..records import RAW_DIR, StagingWriter, read_staging

SOURCE = "sec_tickers"
ORDER = 120  # after the SEC filings and Ritter's list, whose staging it reads
META = {
    "name": "SEC company tickers and exchanges (company_tickers_exchange.json)",
    "url": "https://www.sec.gov/files/company_tickers_exchange.json",
    "license": "U.S. government work (public domain)",
    "as_of": "daily",
}

_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
_RAW = RAW_DIR / SOURCE
_FILE = _RAW / "company_tickers_exchange.json"
_CIK_SOURCES = ("sec_form_d", "sec_adv")


def fetch(refresh: bool = False) -> None:
    download(_URL, _FILE, refresh=True)


def _first_word(name: str | None) -> str:
    m = re.search(r"[a-z0-9]+", (name or "").lower())
    return m.group(0) if m else ""


def _ritter() -> dict[str, tuple[str, str]]:
    """Ticker -> (issuer name, IPO date) from Ritter's list, for tickers it holds once."""
    names = {r["key"]: (r.get("name"), (r.get("ids") or {}).get("ticker"))
             for r in read_staging("ritter_ipo", "company")}
    out: dict[str, tuple[str, str]] = {}
    for o in read_staging("ritter_ipo", "outcome"):
        name, tick = names.get(o["company_key"], (None, None))
        if tick and o.get("date"):
            out[tick.upper()] = (name or "", o["date"])
    return out


def parse() -> dict[str, int]:
    if not _FILE.exists():
        return {"company": 0, "outcome": 0}
    raw = json.loads(_FILE.read_text())
    fields = raw["fields"]
    rows = [dict(zip(fields, r)) for r in raw["data"]]
    known = {str((r.get("ids") or {}).get("sec_cik")).zfill(10)
             for s in _CIK_SOURCES for r in read_staging(s, "company") if (r.get("ids") or {}).get("sec_cik")}
    ritter = _ritter()
    today = dt.date.fromtimestamp(_FILE.stat().st_mtime).isoformat()
    seen: set[str] = set()
    with StagingWriter(SOURCE) as w:
        for r in rows:
            cik = f"{int(r['cik']):010d}"
            if cik not in known or cik in seen or not r.get("ticker"):
                continue
            seen.add(cik)
            tick, exch = str(r["ticker"]).upper(), r.get("exchange") or "an exchange"
            w.write({"kind": "company", "key": cik, "name": r["name"], "ids": {"sec_cik": cik}})
            listed = f"listed on {exch} as {tick} (SEC's list of listed companies)"
            rit = ritter.get(tick)
            if rit and _first_word(rit[0]) and _first_word(rit[0]) == _first_word(r["name"]):
                w.write({"kind": "outcome", "company_key": cik, "status": "ipo", "basis": "reported",
                         "as_of": today, "date": rit[1], "detail": f"IPO {rit[1]}, {listed}", "url": _URL})
            else:
                w.write({"kind": "outcome", "company_key": cik, "status": "operating", "basis": "reported",
                         "as_of": today, "date": None, "detail": listed, "url": _URL})
    return w.counts
