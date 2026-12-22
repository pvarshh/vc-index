"""Acquisitions disclosed in SEC filings, for companies we think died. A derived source.

A company whose website is gone counts as dead unless a source records an exit,
and quiet acquisitions often leave no record in the open datasets: the buyer
lets the old domain lapse. Public acquirers usually do disclose them, in an
8-K, 10-K, 10-Q, S-4 or merger proxy, or a 20-F / 6-K for foreign filers.

For every company the graph presumes closed (our website check found it dead)
with a distinctive name, this asks EDGAR full-text search
(efts.sec.gov/LATEST/search-index, filings since 2001) for
    "acquisition of <name>" OR "acquired <name>" OR "acquire <name>"
    OR "merger with <name>" OR "merger of <name>"
and records an acquisition when one filer clearly dominates the hits (at least
60% of them, and no more than 5 filers in all) in at least two filings (three
for one-word names), dated by that filer's earliest such filing, and no earlier
than a year before the company's first recorded investment. The filer is taken
as the acquirer. Lenders, business development companies and blank-check
companies are not taken as acquirers, and a merger announcement (Form 425) is
not an acquisition until the buyer reports it. The raw hits are kept, so these
rules can change without asking EDGAR again.

Needs the resolved graph (run `resolve` first), then `resolve` again to apply
the outcomes. Results are cached per company in data/raw/sec_acquisitions/;
companies without a hit are asked again after RECHECK_DAYS.

License: public domain (U.S. government work). SEC fair-access rules apply:
declared User-Agent via VCGRAPH_USER_AGENT, under 10 requests a second.
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import re
import sqlite3
import threading
import urllib.parse
from collections import Counter

from ..normalize import name_key
from ..records import NOT_REDISTRIBUTED, RAW_DIR, StagingWriter, read_staging, staged_sources
from ._portfolio import save_json
from .sec_form_d import SecAccessDenied, sec_get

SOURCE = "sec_acquisitions"
ORDER = 130
META = {
    "name": "Acquisitions found in SEC filings (EDGAR full-text search)",
    "url": "https://efts.sec.gov/LATEST/search-index",
    "license": "Public domain (U.S. government work); derived",
    "as_of": None,
}
_RAW = RAW_DIR / SOURCE
_RESULTS = _RAW / "results.json"
FORMS = "8-K,10-K,10-Q,20-F,6-K,S-4,425,DEFM14A"
RECHECK_DAYS = 180
_LEGAL = re.compile(r",?\s+\b(inc|incorporated|corp|corporation|co|company|llc|l\.l\.c|ltd|limited|"
                    r"gmbh|ag|sa|s\.a|bv|b\.v|plc|pte|pty|oy|ab)\b\.?\s*$", re.I)


def _words() -> set[str]:
    try:
        with open("/usr/share/dict/words", encoding="utf-8", errors="ignore") as f:
            return {w.strip().lower() for w in f}
    except OSError:
        return set()


def clean_name(name: str) -> str:
    """'Acopia Networks, Inc.' -> 'Acopia Networks'."""
    n = " ".join((name or "").replace('"', " ").split())
    while True:
        m = _LEGAL.search(n)
        if not m:
            return n.strip(" ,.")
        n = n[:m.start()]


def distinctive(name: str, words: set[str]) -> bool:
    """A name precise enough to search for: several words, or one word that isn't ordinary."""
    toks = re.findall(r"[A-Za-z0-9]+", name)
    if len(name_key(name)) < 6 or not toks:
        return False
    return len(toks) >= 2 or (toks[0].lower() not in words if words else False)


def query_name(name: str) -> str:
    """The name as EDGAR's search accepts it: no parenthetical, no symbols its firewall
    refuses ('Related Content Database (RCDb)' -> 'Related Content Database')."""
    n = re.sub(r"\([^)]*\)|\[[^]]*\]", " ", name)
    return " ".join(re.sub(r"[^\w&'.\- ]", " ", n).split())


def query(name: str) -> str:
    name = query_name(name)
    return " OR ".join(f'"{p} {name}"' for p in
                       ("acquisition of", "acquired", "acquire", "merger with", "merger of"))


# a dated funding round: not a firm-page sighting (dated when a copy of the page was
# made, often years after the deal) and not a board seat (dated at a later filing)
_PUBLIC_ROUND = ("i.date IS NOT NULL AND COALESCE(i.round_key, '') NOT LIKE 'listed:%' "
                 "AND COALESCE(i.round_key, '') NOT LIKE 'formd:board%'")


_RESTRICTED_SQL = ", ".join(f"'{s}'" for s in sorted(NOT_REDISTRIBUTED))


def _tables(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _open_sql(db: sqlite3.Connection) -> dict[str, str]:
    """SQL pieces that read the graph's open view: each company's values without
    those only restricted sources give, its status from open records, no company
    that only restricted sources know, no round only they record. A graph without
    the open view (an old one, a test's) is read as it is."""
    t = _tables(db)
    view = {"company_open", "status_open", "release_drop"} <= t
    src = "source" in _columns(db, "investment")
    return {
        "join": ("LEFT JOIN company_open o ON o.id = c.id LEFT JOIN status_open so ON so.company_id = c.id"
                 if view else ""),
        "name": "COALESCE(o.name, c.name)" if view else "c.name",
        "domain": "CASE WHEN o.id IS NULL THEN c.domain ELSE o.domain END" if view else "c.domain",
        "founded": "CASE WHEN o.id IS NULL THEN c.founded ELSE o.founded END" if view else "c.founded",
        "status": "COALESCE(so.status, s.status)" if view else "s.status",
        "kept": ("c.id NOT IN (SELECT id FROM release_drop WHERE kind = 'company')" if view else "1"),
        "round": f"{_PUBLIC_ROUND} AND i.source NOT IN ({_RESTRICTED_SQL})" if src else _PUBLIC_ROUND,
    }


def candidates(db_path) -> list[dict]:
    """Companies the graph presumes closed, with their first investment year: by
    their open values only, the name and domain a search for them is staged under."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    q = _open_sql(db)
    rows = db.execute(f"""
        SELECT c.id, {q['name']}, {q['domain']}, MIN(CASE WHEN {q['round']} THEN substr(i.date, 1, 4) END),
               {q['founded']}
        FROM company c JOIN company_status s ON s.company_id = c.id {q['join']}
        JOIN investment i ON i.company_id = c.id
        WHERE {q['status']} = 'presumed_closed' AND {q['kept']}
        GROUP BY c.id""").fetchall()
    db.close()
    words = _words()
    out = []
    for cid, name, domain, first, founded in rows:
        n = clean_name(name)
        if distinctive(n, words):
            out.append({"id": cid, "name": n, "domain": domain,
                        "first": floor_year(int(first) if first and first.isdigit() else None, founded, domain)})
    return out


_NOT_BUYERS = re.compile(r"\b(acquisition corp|capital corp|capital,? inc|investment corp|bdc|business development|"
                         r"venture lending|growth capital|specialty capital|private equity|investors? inc)\b", re.I)
EVIDENCE_FORMS = {"8-K", "8-K/A", "10-K", "10-K/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "6-K", "6-K/A", "S-4", "S-4/A"}


def rows_of(hits: list[dict], name: str) -> list[list[str]]:
    """[cik, filer, form, file date, accession] for each hit not filed by the company itself."""
    out = []
    for h in hits:
        s = h.get("_source") or {}
        filer = (s.get("display_names") or [""])[0]
        cik = (s.get("ciks") or [""])[0]
        if cik and name_key(name) not in name_key(filer):
            out.append([cik, filer, s.get("form") or "", s.get("file_date") or "", s.get("adsh") or ""])
    return out


# the year each newer top-level domain came into common startup use: a company on
# mozart.xyz is not the "Mozart" a 2001 filing bought
_TLD_SINCE = {"xyz": 2014, "app": 2018, "dev": 2019, "ai": 2016, "io": 2010, "co": 2010, "tech": 2014,
              "so": 2016, "me": 2008, "ly": 2009, "gg": 2017}


def floor_year(first: int | None, founded: int | None, domain: str | None) -> int | None:
    """The earliest year an acquisition of this company can be: its first funding,
    its founding, and the launch of its domain's TLD, whichever is latest."""
    tld = (domain or "").rsplit(".", 1)[-1].lower()
    years = [y for y in (first, founded, _TLD_SINCE.get(tld)) if y]
    return max(years) if years else None


def judge(rows: list[list[str]], name: str, first_year: int | None) -> dict | None:
    """The acquirer, when one filer clearly dominates the hits."""
    if not rows:
        return None
    by = Counter(r[0] for r in rows)
    top, _ = by.most_common(1)[0]
    if len(by) > 5 or by[top] < 0.6 * len(rows):
        return None  # many unrelated filers use the phrase: too common to trust
    mine = sorted((r for r in rows if r[0] == top and r[2] in EVIDENCE_FORMS), key=lambda r: r[3])
    one_word = len(re.findall(r"[A-Za-z0-9]+", name)) == 1
    if len(mine) < (3 if one_word else 2):
        return None  # a passing mention
    if _NOT_BUYERS.search(mine[0][1]):
        return None  # a lender, fund or blank-check company: it holds or finances, it does not buy
    first = mine[0]
    if first_year and first[3][:4].isdigit() and int(first[3][:4]) < first_year - 1:
        return None  # disclosed before anyone invested: a different company of that name
    acquirer = re.sub(r"\s*\(.*$", "", first[1]).strip()
    return {"acquirer": acquirer, "cik": top, "form": first[2], "date": first[3], "adsh": first[4],
            "hits": len(mine)}


def fetch(refresh: bool = False) -> None:
    from ..resolve import DB_PATH
    _RAW.mkdir(parents=True, exist_ok=True)
    results = {} if refresh or not _RESULTS.exists() else json.loads(_RESULTS.read_text())
    if not DB_PATH.exists():
        print("  no resolved graph yet: run `resolve` first", flush=True)
        return
    today = dt.date.today()
    todo = []
    for c in candidates(DB_PATH):
        key = c["domain"] or "name:" + name_key(c["name"])
        prev = results.get(key)
        if prev and "rows" in prev and (prev["rows"] or (today - dt.date.fromisoformat(prev["checked"])).days < RECHECK_DAYS):
            continue
        todo.append((key, c))
    print(f"  asking EDGAR about {len(todo)} companies presumed closed ({len(results)} cached)", flush=True)
    lock = threading.Lock()
    n = Counter()

    def one(job):
        key, c = job
        q = urllib.parse.urlencode({"q": query(c["name"]), "forms": FORMS})
        try:
            data = json.loads(sec_get(f"https://efts.sec.gov/LATEST/search-index?{q}", timeout=60))
        except SecAccessDenied:
            # SEC's firewall refuses some queries outright; only a refused plain query means we are refused
            sec_get("https://efts.sec.gov/LATEST/search-index?q=%22acquisition%22&forms=8-K", timeout=60)
            print(f"  {c['name']}: the search refused this name; skipped", flush=True)
            return
        except Exception as e:  # a bad answer for one name: ask again next run
            print(f"  {c['name']}: {e!r}"[:160], flush=True)
            return
        rows = rows_of((data.get("hits") or {}).get("hits") or [], c["name"])
        with lock:
            results[key] = {"name": c["name"], "domain": c["domain"], "first": c["first"],
                            "checked": today.isoformat(), "rows": rows}
            n["done"] += 1
            n["found"] += bool(judge(rows, c["name"], c["first"]))
            if n["done"] % 500 == 0:
                save_json(_RESULTS, results)
                print(f"  {n['done']}/{len(todo)}, {n['found']} acquisitions found", flush=True)

    with cf.ThreadPoolExecutor(4) as ex:  # search answers take seconds; the shared throttle keeps us < 7/s
        for f in [ex.submit(one, j) for j in todo]:
            f.result()
    save_json(_RESULTS, results)
    print(f"  {n['found']} acquisitions found among {len(todo)} companies", flush=True)


def _first_round() -> dict[str, int]:
    """Company domain, or "name:" + name key -> year of its first dated funding round."""
    from ..resolve import DB_PATH
    if not DB_PATH.exists():
        return {}
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        out: dict[str, int] = {}
        q = _open_sql(db)
        for name, dom, y in db.execute(f"""
                SELECT {q['name']}, {q['domain']}, MIN(substr(i.date, 1, 4)) FROM investment i
                JOIN company c ON c.id = i.company_id {q['join']}
                WHERE {q['round']} AND {q['kept']} GROUP BY c.id"""):
            if not (y and y.isdigit()):
                continue
            for k in (dom, "name:" + name_key(clean_name(name or ""))):
                if k and (k not in out or int(y) < out[k]):
                    out[k] = int(y)
        return out
    finally:
        db.close()


def _founded() -> dict[str, int]:
    """Company domain -> founding year, from the resolved graph when there is one."""
    from ..resolve import DB_PATH
    if not DB_PATH.exists():
        return {}
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        q = _open_sql(db)
        return dict(db.execute(f"""
            SELECT d, MAX(f) FROM (SELECT {q['domain']} AS d, {q['founded']} AS f FROM company c {q['join']}
                                   WHERE {q['kept']})
            WHERE d IS NOT NULL AND f IS NOT NULL GROUP BY d"""))
    finally:
        db.close()


def open_keys() -> tuple[dict[str, str], set[str]]:
    """(domain -> a name for it, name keys): what the staged sources we may pass on
    say about companies. A search staged under a domain or a name that only a
    restricted source gives stages nothing."""
    domains: dict[str, str] = {}
    names: set[str] = set()
    for s in staged_sources():
        if s in (SOURCE, "websites", "dns_liveness") or s in NOT_REDISTRIBUTED:
            continue
        for r in read_staging(s, "company"):
            n = r.get("name") or ""
            k = name_key(clean_name(n))
            if k:
                names.add(k)
            d = (r.get("domain") or (r.get("ids") or {}).get("domain") or "").lower()
            if d and (d not in domains or domains[d] == d) and n:
                domains[d] = n
    return domains, names


def parse() -> dict[str, int]:
    results = json.loads(_RESULTS.read_text()) if _RESULTS.exists() else {}
    founded = _founded()
    first_round = _first_round()
    open_domains, open_names = open_keys() if results else ({}, set())
    with StagingWriter(SOURCE) as w:
        for key, r in sorted(results.items()):
            dom = (r.get("domain") or "").lower()
            if dom and dom not in open_domains or not dom and name_key(clean_name(r["name"])) not in open_names:
                continue  # searched for under a domain or name only a restricted source gives
            # the floor comes from dated rounds and the founding year, never from page sightings
            first = first_round.get(r.get("domain") or "") or first_round.get(key)
            h = judge(r.get("rows") or [], r["name"],
                      floor_year(first, founded.get(r.get("domain")), r.get("domain")))
            if not h:
                continue
            # the name searched for, when an open source gives it; else the domain's open name
            name = r["name"] if name_key(clean_name(r["name"])) in open_names else clean_name(open_domains[dom])
            rec = {"kind": "company", "key": key, "name": name}
            if r.get("domain"):
                rec.update(domain=r["domain"], ids={"domain": r["domain"]})
            w.write(rec)
            adsh = h.get("adsh") or ""
            w.write({"kind": "outcome", "company_key": key, "status": "acquired", "basis": "reported",
                     "date": h["date"] or None, "as_of": r["checked"],
                     "detail": f"{h['acquirer']} disclosed the acquisition in a {h['form']} filed {h['date']}",
                     "url": f"https://www.sec.gov/Archives/edgar/data/{int(h['cik'])}/{adsh.replace('-', '')}/"
                            if adsh and h.get("cik", "").isdigit() else None})
        return w.counts
