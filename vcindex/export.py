"""Write site/data/vcindex.json: the index plus enough of the graph to explain
every number (which companies died, who else backed them, where each fact
came from)."""

from __future__ import annotations

import datetime
import json
import math
import os
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

from vcgraph.connectors import curated
from vcgraph.normalize import name_key
from vcgraph.resolve import DB_PATH
from vcgraph.records import NOT_REDISTRIBUTED, ROOT

from . import stats
from .index import MODES, RECENT_FROM, _died, compute

OUT = ROOT / "site" / "data" / "vcindex.json"

NORTH_AMERICA = {"USA", "CAN"}
EUROPE = {"GBR", "DEU", "FRA", "ESP", "ITA", "NLD", "SWE", "CHE", "IRL", "FIN", "DNK", "NOR", "BEL",
          "AUT", "PRT", "POL", "CZE", "EST", "LTU", "LVA", "UKR", "RUS", "GRC", "HUN", "ROU", "BGR",
          "LUX", "ISL", "CYP", "MLT", "SVN", "SVK", "HRV", "SRB", "BLR", "MCO", "LIE", "GIB", "IMN",
          "JEY", "GGY"}
ASIA_PACIFIC = {"CHN", "IND", "JPN", "KOR", "SGP", "HKG", "TWN", "IDN", "MYS", "THA", "VNM", "PHL",
                "AUS", "NZL", "PAK", "BGD", "LKA", "NPL", "KHM", "MMR", "MNG", "KAZ"}


_RANK = {"dead": 0, "acquired": 1, "moved": 2, "alive": 3}


def region(country: str | None) -> str:
    if not country:
        return "unknown"
    if country in NORTH_AMERICA:
        return "na"
    if country in EUROPE:
        return "eu"
    if country in ASIA_PACIFIC:
        return "ap"
    return "row"
MIN_PORTFOLIO = 5
GRAVEYARD_SIZE = 400
NEWEST = 30            # newest dated deals shown on the site
NEWEST_TYPES = {"vc", "corporate_vc", "accelerator", "angel_group"}


def _r(x: float | None, nd: int = 3):
    return None if x is None else round(x, nd)


SELF_BENCH = ("Most companies tracked the way its companies are tracked are its own, so it has no "
              "independent peer group: with them in, it is compared with itself; without them, with "
              "investors who picked among its companies later.")
MIN_YC_PICKS = 10  # public YC picks a firm needs before its own picking rate adjusts the expectation


def nb_cdf(k: int, shape: float, rate: float, e: float) -> float:
    """P(X <= k) when X ~ Poisson(e * m) and the multiplier m ~ Gamma(shape, rate):
    a negative binomial, so the uncertainty in m widens the test."""
    if k < 0:
        return 0.0
    p = rate / (rate + e)
    total, term = 0.0, p ** shape
    for i in range(k + 1):
        total += term
        term *= (i + shape) / (i + 1) * (1 - p)
    return min(1.0, total)


INDISTINCT_SPREAD = 0.10  # middle 90% of ranked firms' ratios narrower than this: no ranking


def indistinct(res: dict) -> dict:
    """Views in which the data can't tell firms apart (the fitted prior swamps
    every firm's own record): {"all"|"rec": {mode: bool}}. index.compute may say
    so itself; otherwise judge by the spread of the fitted pool's ratios."""
    if isinstance(res.get("indistinct"), dict) and isinstance(res.get("recent_indistinct"), dict):
        return {"all": res["indistinct"], "rec": res["recent_indistinct"]}
    out = {}
    for span, per in (("all", res.get("firms") or {}), ("rec", res.get("recent") or {})):
        out[span] = {}
        for mode in MODES:
            means = sorted(m[mode]["mean"] for m in per.values()
                           if m.get("n", 0) >= 25 and m.get(mode, {}).get("mean") is not None)
            if len(means) < 20:
                out[span][mode] = False
                continue
            lo, hi = means[int(0.05 * len(means))], means[int(0.95 * len(means)) - 1]
            out[span][mode] = hi - lo < INDISTINCT_SPREAD
    return out


def open_view(db: sqlite3.Connection):
    """What may be shown record by record: company values and statuses without the
    sources whose terms forbid passing them on, the (firm, company) links another
    source records, and the companies only those sources know. Uses the resolver's
    company_open / status_open / release_drop tables when the graph has them."""
    from vcgraph.resolve import resolve_status
    have = {n for n, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    q = ",".join("?" * len(NOT_REDISTRIBUTED))
    co = {cid: dict(name=n, country=c, category=(cat or "").split("|")[0] or None, total=ft, domain=dom,
                    founded=fo)
          for cid, n, c, cat, ft, dom, fo in db.execute(
              "SELECT id, name, country, category, funding_total_usd, domain, founded FROM company_open")} \
        if "company_open" in have else {}
    if "release_drop" in have:
        dropped = {i for i, in db.execute("SELECT id FROM release_drop WHERE kind = 'c'")}
    else:
        gone = set(NOT_REDISTRIBUTED)
        dropped = {cid for cid, src in db.execute("SELECT id, sources FROM company")
                   if src and set(src.split(",")) <= gone}
    status: dict[str, dict | None] = {}
    if "status_open" in have:
        for cid, st, b, src, d, rs in db.execute(
                "SELECT company_id, status, basis, source, date, reported_status FROM status_open"):
            status[cid] = None if st is None else dict(status=st, basis=b, source=src, date=d, reported=rs)
    else:
        outs: dict[str, list[dict]] = defaultdict(list)
        touched = {c for c, in db.execute(f"SELECT DISTINCT company_id FROM outcome WHERE source IN ({q})",
                                         NOT_REDISTRIBUTED)}
        for cid, src, st, b, as_of, d in db.execute(
                f"SELECT company_id, source, status, basis, as_of, date FROM outcome WHERE source NOT IN ({q})",
                NOT_REDISTRIBUTED):
            if cid in touched:
                outs[cid].append({"source": src, "status": st, "basis": b, "as_of": as_of or "", "date": d})
        for cid in touched:
            o = outs.get(cid)
            if not o:
                status[cid] = None
                continue
            best = resolve_status(o)
            if best is None:  # nothing recent enough to say
                status[cid] = None
                continue
            rep = resolve_status([x for x in o if x["basis"] == "reported"])
            status[cid] = dict(status=best["status"], basis=best["basis"], source=best["source"],
                               date=best.get("date"), reported=rep["status"] if rep else None)
    pairs = set(db.execute(f"SELECT DISTINCT firm_id, company_id FROM investment WHERE source NOT IN ({q})",
                           NOT_REDISTRIBUTED))
    return co, status, pairs, dropped


def build(db_path: Path = DB_PATH, out: Path = OUT) -> dict:
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA temp_store = MEMORY")  # sorts and temp tables in memory, not beside the graph
    res = compute(db)
    firms = {fid: dict(name=n, type=t, country=c, sources=s) for fid, n, t, c, s in
             db.execute("SELECT id, name, type, country, sources FROM firm")}
    status = {cid: dict(status=s, basis=b, source=src, date=d, reported=rs) for cid, s, b, src, d, rs in
              db.execute("SELECT company_id, status, basis, source, date, reported_status FROM company_status")}
    company = {cid: dict(name=n, country=c, category=(cat or "").split("|")[0] or None,
                         total=ft, domain=dom, founded=fo)
               for cid, n, c, cat, ft, dom, fo in
               db.execute("SELECT id, name, country, category, funding_total_usd, domain, founded FROM company")}

    # funds each manager has filed for: (count, first vintage)
    funds = {fid: (n, v) for fid, n, v in
             db.execute("SELECT firm_id, COUNT(*), MIN(vintage) FROM fund WHERE firm_id IS NOT NULL GROUP BY 1")}

    # our own website check: verdict and evidence per company
    checked: dict[str, tuple[str, str]] = {}
    for cid, st, detail in db.execute("SELECT company_id, status, detail FROM outcome WHERE source = 'websites'"):
        d = (detail or "").removeprefix("website check: ")
        v = ("dead" if st in ("closed", "presumed_closed") else "acquired" if st == "acquired"
             else "moved" if d.startswith("redirects") else "alive")
        # a company with several domains: any live site outranks a dead old one
        if cid not in checked or _RANK[v] > _RANK[checked[cid][0]]:
            checked[cid] = (v, d)

    # record-level output (company rows, lists of names) uses only redistributable sources
    open_co, open_status, open_pairs, dropped = open_view(db)

    def ocompany(cid: str) -> dict:
        return open_co.get(cid, company[cid])

    def ostatus(cid: str) -> dict:
        s = open_status.get(cid, status.get(cid, {}))
        return s if s is not None else {}

    def nameable(fid: str | None, cid: str) -> bool:
        return cid not in dropped and (fid is None or (fid, cid) in open_pairs)

    co_index: dict[str, int] = {}
    co_rows: list[list] = []

    def co(cid: str) -> int:
        if cid not in co_index:
            c, s = ocompany(cid), ostatus(cid)
            co_index[cid] = len(co_rows)
            co_rows.append([c["name"], c["country"], c["category"],
                            int(c["total"]) if c["total"] else None,
                            s.get("status"), s.get("basis"), s.get("source"),
                            c["domain"], (s.get("date") or "")[:4] or None,
                            s.get("reported"), checked.get(cid, (None, None))[0],
                            checked.get(cid, (None, None))[1]])
        return co_index[cid]

    # YC's register: each company's batch year, and the share of each batch now dead
    yc_id = next((fid for fid, f in firms.items() if f["name"] == "Y Combinator" and "yc" in (f["sources"] or "")), None)
    yc_year = {h.company_id: h.year for h in res["holdings"].get(yc_id, []) if h.year}
    batch_n, batch_d = Counter(), Counter()
    for h in res["holdings"].get(yc_id, []):
        if h.year:
            batch_n[h.year] += 1
            batch_d[h.year] += h.reported_status == "closed"
    batch_rate = {y: batch_d[y] / batch_n[y] for y in batch_n if batch_n[y] >= 20}

    def is_dead(h) -> bool:
        # the company's settled status: an acquisition or IPO before it shut down was an exit;
        # and never a company whose site we found live, whatever an old record says
        return (h.status in ("closed", "presumed_closed")
                and checked.get(h.company_id, ("",))[0] not in ("alive", "moved"))

    def yc_oe(hs) -> tuple[int, float, int]:
        ys = [(h, yc_year.get(h.company_id) or h.year) for h in hs if h.tracker == "yc"]
        ys = [(h, y) for h, y in ys if y in batch_rate]
        return sum(h.reported_status == "closed" for h, _ in ys), sum(batch_rate[y] for _, y in ys), len(ys)

    def page_stats(fid: str) -> dict:
        """What the firm's own website shows: dead companies it still lists; how
        many deaths its listed YC companies should show but don't; and, from
        archived copies, how many of the companies it took down were dead."""
        ph = res["page_holdings"].get(fid, [])
        now = [h for h in ph if h.on_page]
        gone = [h for h in ph if h.removed]
        chk = [h for h in now if h.company_id in checked or h.tracker == "yc"]
        dead = [h for h in chk if is_dead(h)]
        o, e, n = yc_oe(now)
        # the firm may simply pick better YC companies than average: scale the
        # expectation by how its YC picks in public records have fared, using only
        # picks its page doesn't list (the listed ones are what is being tested).
        # The scale is itself uncertain, so the odds come from a negative binomial;
        # with fewer than MIN_YC_PICKS such picks there is no scaling at all.
        listed_now = {h.company_id for h in now}
        ro, re_, rn = yc_oe([h for h in res["holdings"].get(fid, []) if h.company_id not in listed_now])
        if rn >= MIN_YC_PICKS:
            pick = (ro + 3) / (re_ + 3)
            p_gap = nb_cdf(o, ro + 3, re_ + 3, e)
        else:
            pick, p_gap = 1.0, stats.poisson_cdf(o, e)
        e_adj = e * pick
        gchk = [h for h in gone if h.company_id in checked or h.tracker == "yc"]
        return {"listed": len(now), "checked": len(chk), "dead": dead,
                "hid": [o, round(e_adj, 2), round(p_gap, 6), n, round(e, 2), rn, round(pick, 2)] if n >= 10 else None,
                "gone": [len(gone), len(gchk), sum(map(is_dead, gchk))] if gone else None}

    pages = {fid: page_stats(fid) for fid, hs in res["page_holdings"].items() if len(hs) >= 10}
    firm_ids = [fid for fid in firms if res["firms"].get(fid, {}).get("n", 0) >= MIN_PORTFOLIO
                or (fid in pages and pages[fid]["checked"] >= 10)]
    firm_ids.sort(key=lambda f: -(res["firms"].get(f) or {}).get("reported", {}).get("mean", 0))
    f_index = {fid: i for i, fid in enumerate(firm_ids)}

    # curated collapses, linked to firms by name
    by_name = defaultdict(list)
    for fid, f in firms.items():
        by_name[name_key(f["name"])].append(fid)
    blowups = []
    shame: dict[str, list[int]] = defaultdict(list)
    for bi, e in enumerate(curated.load()):
        invs = []
        for inv in e.get("investors", []):
            fids = by_name.get(name_key(inv["name"]), [])
            fid = fids[0] if fids else None
            if fid and not e.get("investors_exited_before"):
                shame[fid].append(bi)
            invs.append([inv["name"], f_index.get(fid) if fid else None, inv.get("source")])
        blowups.append({**{k: e.get(k) for k in ("company", "country", "founded", "collapsed",
                                                  "outcome", "raised_usd", "peak_valuation_usd",
                                                  "summary", "note", "sources")}, "investors": invs})

    rows = []
    empty = {"n": 0, **{k: {"o": 0, "e": 0, "mean": None, "lo": None, "hi": None, "p_worse": None}
                        for k in (*MODES, "exits")}}
    cap = lambda lst: sum(company[h.company_id]["total"] or 0 for h in lst)

    fid_of = [None]  # the firm period() is describing

    def dead_ref(fid: str, h, reported: bool, broad: bool) -> int:
        """The company row of a death the redistributable sources support too, in
        every list it is in (reported, broad), else -1."""
        cid = h.company_id
        if not nameable(fid, cid):
            return -1
        s = ostatus(cid)
        ok = ((not reported or s.get("reported") == "closed")
              and (not broad or s.get("status") in ("closed", "presumed_closed")))
        return co(cid) if ok else -1

    def dead_entry(fid: str, h, reported: bool, broad: bool) -> list:
        """[company row or -1, entry year, stage, in reported list, in broad list].
        A named company's year and stage come from redistributable sources only
        (None when only a left-out source dates the deal); an unnamed one keeps
        its year for the death-years chart, and no stage."""
        ref = dead_ref(fid, h, reported, broad)
        if ref >= 0:
            return [ref, h.open_year, h.open_stage, int(reported), int(broad)]
        return [ref, h.year, None, int(reported), int(broad)]

    def period(m: dict, hs: list) -> dict:
        """A firm's numbers over one span of deal years."""
        years = [h.year for h in hs if h.year]
        # the same deaths the index counts in each mode, so a list's length is its count
        dead_r = [h for h in hs if _died(h, "reported")]
        dead_b = [h for h in hs if _died(h, "broad")]
        in_r, in_b = {id(h) for h in dead_r}, {id(h) for h in dead_b}
        dead_any = dead_r + [h for h in dead_b if id(h) not in in_r]
        wins = [h for h in hs if h.status in ("ipo", "acquired")]
        packed = {}
        for mode in MODES:
            p = m[mode]
            packed[mode[0]] = [p["o"], _r(p["e"], 2), _r(p["mean"]), _r(p["lo"]), _r(p["hi"]), _r(p["p_worse"], 4)]
        x = m["exits"]
        if m.get("selfbench"):  # its own companies are most of its peer group: counts, no ratio
            for k in packed:
                packed[k][1:] = [None] * (len(packed[k]) - 1)
        return {
            "why": SELF_BENCH if m.get("selfbench") else None,
            "self": _r(m.get("self_share"), 2),
            "n": m["n"], "y": [min(years), max(years)] if years else None,
            **packed, "x": [x["o"], None, None] if m.get("selfbench") else [x["o"], _r(x["e"], 2), _r(x["mean"])],
            "cap": [int(cap(dead_r)), int(cap(dead_b))],
            # every death stays in the list (the death-years chart counts them), flagged
            # with the modes that count it; one only a left-out source supports is
            # listed without its name (-1)
            "dead": [dead_entry(fid_of[0], h, id(h) in in_r, id(h) in in_b) for h in
                     sorted(dead_any, key=lambda h: -(ocompany(h.company_id)["total"] or 0))],
            "wins": [co(h.company_id) for h in
                     sorted((h for h in wins if nameable(fid_of[0], h.company_id)
                             and ostatus(h.company_id).get("status") in ("ipo", "acquired")),
                            key=lambda h: -(ocompany(h.company_id)["total"] or 0))[:60]],
            "nwins": len(wins),
            "trk": round(sum(h.tracker != "untracked" for h in hs) / len(hs), 3) if hs else 0,
        }

    for fid in firm_ids:
        fid_of[0] = fid
        m, f = res["firms"].get(fid) or empty, firms[fid]
        hs = res["holdings"].get(fid, [])
        regs = Counter(region(h.country) for h in hs if h.country)
        reg = regs.most_common(1)[0][0] if regs else region(f["country"])
        pg = pages.get(fid)
        rec = res["recent"].get(fid)
        rows.append({
            "id": fid, "name": f["name"], "type": f["type"], "country": f["country"], "reg": reg,
            "src": f["sources"], **period(m, hs),
            # the same numbers on deals from RECENT_FROM on (the site's default view)
            "rec": period(rec, res["recent_holdings"][fid]) if rec else None,
            "shame": shame.get(fid, []),
            "nl": res["listed"].get(fid, 0),
            "pg": [pg["listed"], pg["checked"], len(pg["dead"])] if pg else None,
            "gone": pg["gone"] if pg else None,
            "pgdead": [co(h.company_id) for h in sorted(pg["dead"], key=lambda h: -(ocompany(h.company_id)["total"] or 0))
                       if nameable(fid, h.company_id)
                       and ostatus(h.company_id).get("status") in ("closed", "presumed_closed")] if pg else [],
            "hid": pg["hid"] if pg else None,
            "funds": list(funds[fid]) if fid in funds else None,
        })

    # every other investor in the graph, so search finds firms too small to rank,
    # and every fund manager in SEC filings (Form D, Form ADV), deals or not
    directory = []
    for fid, f in firms.items():
        if fid in f_index:
            continue
        hs = res["holdings"].get(fid, [])
        nl = res["listed"].get(fid, 0)
        fu = funds.get(fid)
        if not hs and not nl and not fu:
            continue
        directory.append([f["name"], f["type"], f["country"], len(hs),
                          sum(h.tracker != "untracked" for h in hs), f["sources"], nl,
                          *(fu or (0, None))])
    directory.sort(key=lambda r: -(r[3] + r[6]))

    # graveyard: biggest reported deaths, with every institutional backer
    # (redistributable sources only: the company's status, its funding and each backer link)
    backers = defaultdict(set)
    for fid, cid in open_pairs:
        backers[cid].add(fid)
    # only venture-backed companies: a dissolved conglomerate in Wikidata is no startup failure
    dead = [cid for cid in status if cid not in dropped and ostatus(cid).get("reported") == "closed"
            and ocompany(cid)["total"] and any(f in f_index for f in backers[cid])]
    dead.sort(key=lambda c: -ocompany(c)["total"])
    graveyard = [[co(cid), sorted((f_index[f] for f in backers[cid] if f in f_index))]
                 for cid in dead[:GRAVEYARD_SIZE]]

    # the funnel's limits reach the largest expected count shown in any mode or period
    max_e = max((p[k][1] for r in rows for p in (r, r["rec"] or {}) for k in ("r", "b")
                 if p.get(k) and p[k][1] is not None), default=10)
    grid = [0.3 * (max(max_e, 1) * 1.5 / 0.3) ** (i / 120) for i in range(121)]
    funnel = [[_r(p["e"], 3), _r(p["q0.025"]), _r(p["q0.975"]), _r(p["q0.001"]), _r(p["q0.999"])]
              for p in stats.funnel(grid)]

    sources = [dict(zip(("id", "name", "url", "license", "as_of", "firms", "companies",
                         "investments", "outcomes", "funds"), row))
               for row in db.execute("SELECT * FROM source ORDER BY investments DESC")]
    totals = {k: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for k, t in
              (("firms", "firm"), ("companies", "company"), ("investments", "investment"),
               ("outcomes", "outcome"), ("funds", "fund"))}
    totals["countries"] = db.execute("SELECT COUNT(DISTINCT country) FROM firm WHERE country IS NOT NULL").fetchone()[0]
    status_counts = dict(db.execute("SELECT status, COUNT(*) FROM company_status WHERE status IS NOT NULL GROUP BY 1"))
    # outside identifiers the graph translates between, e.g. a domain to a SEC filer number
    ids = dict(db.execute("SELECT scheme, COUNT(*) FROM (SELECT scheme FROM company_ref UNION ALL "
                          "SELECT scheme FROM firm_ref) WHERE scheme IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"))
    web_raw = ROOT / "data" / "raw" / "websites" / "results.json"
    web = json.loads(web_raw.read_text()) if web_raw.exists() else {}
    if web:  # the stored results judged under today's rules, as the websites connector's parse does
        from vcgraph.connectors.websites import judge, mail_only
        dom_name = {c["domain"]: c["name"] for c in company.values() if c.get("domain")}
        web = {d: judge(d, r, dom_name.get(d)) for d, r in web.items()}
        web = {d: {**r, "v": "mail"} if mail_only(r) else r for d, r in web.items()}
    web_counts = Counter(r.get("v") for r in web.values())
    web_why = Counter(r.get("why") for r in web.values() if r.get("v") == "dead")
    web_dates = sorted({r.get("checked") for r in web.values() if r.get("checked")})

    # how current the data is: the newest dated deals, and how many fall in each recent window
    today = time.strftime("%Y-%m-%d")
    dated = "length(date) = 10 AND date <= ?"
    through = db.execute(f"SELECT MAX(date) FROM investment WHERE {dated}", (today,)).fetchone()[0]
    windows = {}
    for days in (30, 90, 365):
        # calendar days: a span of seconds shifts a day across a clock change late in the evening
        since = (datetime.date.fromisoformat(today) - datetime.timedelta(days=days)).isoformat()
        windows[str(days)] = db.execute(f"SELECT COUNT(*) FROM investment WHERE {dated} AND date > ?",
                                        (today, since)).fetchone()[0]
    # one row per company and day with all its investors; no investor in more than two rows
    groups: dict[tuple[str, str], list] = {}
    per_firm: Counter = Counter()
    # deals from sources whose terms forbid passing them on are not listed one by one
    hidden = ",".join("?" * len(NOT_REDISTRIBUTED))
    for d, fid, cid, src, amt in db.execute(
            f"SELECT date, firm_id, company_id, source, round_amount_usd FROM investment WHERE {dated} "
            f"AND source NOT IN ({hidden}) ORDER BY date DESC LIMIT 2000", (today, *NOT_REDISTRIBUTED)):
        # startup investors a reader would know from somewhere besides SEC filings
        f = firms.get(fid) or {}
        if fid not in f_index or f.get("type") not in NEWEST_TYPES or \
                not set((f.get("sources") or "").split(",")) - {"sec_form_d", "sec_adv"}:
            continue
        g = groups.get((d, cid))
        if g is None:
            if len(groups) >= NEWEST or per_firm[fid] >= 2:
                continue
            g = groups[(d, cid)] = [d, [], co(cid), src, int(amt) if amt else None]
        if f_index[fid] not in g[1]:
            g[1].append(f_index[fid])
            per_firm[fid] += 1
    newest = list(groups.values())
    year_counts = dict(db.execute(
        "SELECT CAST(substr(date, 1, 4) AS INT) y, COUNT(*) FROM investment WHERE date >= '2000' "
        "AND substr(date, 1, 4) <= ? AND coalesce(round_key, '') <> 'listed:now' GROUP BY y ORDER BY y",
        (today[:4],)))

    doc = {
        "meta": {"built_at": time.strftime("%Y-%m-%d"), "indistinct": indistinct(res), "alpha": {k: _r(v) for k, v in res["alpha"].items()},
                 "fit_pool": res["fit_pool"], "totals": totals, "status_counts": status_counts,
                 "sources": sources, "country_multipliers": res["country_multipliers"],
                 "recent_country_multipliers": res["recent_country_multipliers"],
                 "min_portfolio": MIN_PORTFOLIO, "ids": ids, "trackers": {k: _r(v) for k, v in res["trackers"].items()},
                 "web": {"checked": len(web), "verdicts": dict(web_counts), "dead_why": dict(web_why),
                         "dates": [web_dates[0], web_dates[-1]] if web_dates else None},
                 "yc_batches": {str(y): [batch_n[y], batch_d[y]] for y in sorted(batch_n)},
                 "recent_from": RECENT_FROM, "recent_alpha": {k: _r(v) for k, v in res["recent_alpha"].items()},
                 "recent_fit_pool": res["recent_fit_pool"],
                 "fresh": {"through": through, "deals": windows, "newest": newest,
                           "years": {str(y): n for y, n in year_counts.items()}}},
        "firms": rows, "directory": directory, "companies": co_rows, "graveyard": graveyard,
        "blowups": blowups, "funnel": funnel,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    # written beside the target and renamed over it: a reader (publish, the site) never
    # sees half a file
    part = out.with_name(out.name + ".part")
    part.write_text(json.dumps(doc, separators=(",", ":"), ensure_ascii=False))
    os.replace(part, out)
    db.close()
    return {"firms": len(rows), "directory": len(directory), "companies": len(co_rows), "graveyard": len(graveyard),
            "blowups": len(blowups), "bytes": out.stat().st_size}


if __name__ == "__main__":
    from vcgraph.locks import held
    with held("graph", wait=True):  # the lock the refresh holds while it builds and exports
        print(build())
