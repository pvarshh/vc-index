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
"operating" record dated today: alive and public, its exit date unknown. A
quote on the OTC market says nothing either way (shells, bankrupt "Q" tickers),
so OTC rows give no record of life.

Tickers are reused: COGT was Cogent Inc's in 2004 and is Cogent Biosciences'
(formerly Unum Therapeutics) today. So a Ritter IPO is taken only when it is no
older than the CIK itself, as far as the SEC numbers' order shows: CIKs are
handed out in sequence, and most Form D filers file within days of getting
theirs, so the earliest filings around a CIK date it. For CIKs from before
electronic Form D (2009), which that can't date, an IPO before 2009 needs the
issuer's name in Ritter's list to agree with a name the CIK filed under, not
just its first word.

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
_EXCHANGES = {"nasdaq", "nyse", "nyse american", "nyse arca", "cboe", "txse"}
_PLAIN = frozenset("""inc incorporated corp corporation co company ltd limited llc lp plc sa ag nv bv
    group holding holdings international intl the and of de""".split())


def fetch(refresh: bool = False) -> None:
    download(_URL, _FILE, refresh=True)


def _first_word(name: str | None) -> str:
    m = re.search(r"[a-z0-9]+", (name or "").lower())
    return m.group(0) if m else ""


def _words(name: str | None) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", (name or "").lower())) - _PLAIN


def _ritter() -> dict[str, list[tuple[str, str]]]:
    """Ticker -> every (issuer name, IPO date) Ritter's list has under it."""
    names = {r["key"]: (r.get("name"), (r.get("ids") or {}).get("ticker"))
             for r in read_staging("ritter_ipo", "company")}
    out: dict[str, list[tuple[str, str]]] = {}
    for o in read_staging("ritter_ipo", "outcome"):
        name, tick = names.get(o["company_key"], (None, None))
        if tick and o.get("date"):
            out.setdefault(tick.upper(), []).append((name or "", o["date"]))
    return out


def _cik_years() -> list[tuple[int, int]]:
    """(first CIK of a block of 10,000, the year its CIKs were handed out by), for
    blocks the Form D filings date: the tenth percentile of their first filings,
    never later than any later block's. Blocks from before 2011 are left out:
    old CIKs' first Form D says nothing about when they were issued."""
    first: dict[str, str] = {}
    for o in read_staging("sec_form_d", "outcome"):
        d = o.get("as_of") or ""
        if d[:4].isdigit():
            k = o["company_key"]
            first[k] = min(d, first.get(k, d))
    blocks: dict[int, list[int]] = {}
    for k, d in first.items():
        if k.isdigit():
            blocks.setdefault(int(k) // 10000, []).append(int(d[:4]))
    out, latest = [], 9999
    for b in sorted(blocks, reverse=True):
        ys = sorted(blocks[b])
        if len(ys) >= 20:
            latest = min(latest, ys[len(ys) // 10])
            if latest >= 2011:
                out.append((b * 10000, latest))
    return sorted(out)


def _issued(cik: str, years: list[tuple[int, int]]) -> int | None:
    n, year = int(cik), None
    for start, y in years:
        if start > n:
            break
        year = y
    return year


def _ipo(rit: list[tuple[str, str]], cik: str, listed: str, filed: list[str],
         years: list[tuple[int, int]]) -> tuple[str, str] | None:
    """The IPO in Ritter's list under this ticker that is this company's, if any."""
    issued = _issued(cik, years)
    for name, date in rit:
        if not _first_word(name) or _first_word(name) != _first_word(listed) or not date[:4].isdigit():
            continue
        if issued and int(date[:4]) < issued - 4:
            continue  # older than the CIK: the ticker's earlier holder
        if not issued and int(date[:4]) < 2009:
            w = _words(name)
            if not any(w and (w <= _words(f) or _words(f) <= w) for f in (listed, *filed) if _words(f)):
                continue
        return name, date
    return None


def parse() -> dict[str, int]:
    if not _FILE.exists():
        return {"company": 0, "outcome": 0}
    raw = json.loads(_FILE.read_text())
    fields = raw["fields"]
    rows = [dict(zip(fields, r)) for r in raw["data"]]
    filed: dict[str, list[str]] = {}
    for s in _CIK_SOURCES:
        for r in read_staging(s, "company"):
            if (r.get("ids") or {}).get("sec_cik"):
                filed.setdefault(str(r["ids"]["sec_cik"]).zfill(10), []).append(r.get("name") or "")
    ritter = _ritter()
    years = _cik_years()
    today = dt.date.fromtimestamp(_FILE.stat().st_mtime).isoformat()
    seen: set[str] = set()
    with StagingWriter(SOURCE) as w:
        for r in rows:
            cik = f"{int(r['cik']):010d}"
            if cik not in filed or cik in seen or not r.get("ticker"):
                continue
            tick, exch = str(r["ticker"]).upper(), r.get("exchange") or "an exchange"
            rit = _ipo(ritter.get(tick, []), cik, r["name"], filed[cik], years)
            exchange = (r.get("exchange") or "").lower() in _EXCHANGES
            if not rit and not exchange:
                continue  # an OTC quote, perhaps beside a listing in a later row
            seen.add(cik)
            w.write({"kind": "company", "key": cik, "name": r["name"], "ids": {"sec_cik": cik}})
            listed = f"listed on {exch} as {tick} (SEC's list of listed companies)"
            if rit:
                w.write({"kind": "outcome", "company_key": cik, "status": "ipo", "basis": "reported",
                         "as_of": today if exchange else rit[1], "date": rit[1],
                         "detail": f"IPO {rit[1]}, {listed}", "url": _URL})
            else:
                w.write({"kind": "outcome", "company_key": cik, "status": "operating", "basis": "reported",
                         "as_of": today, "date": None, "detail": listed, "url": _URL})
    return w.counts
