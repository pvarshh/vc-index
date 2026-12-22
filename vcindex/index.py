"""The VC Index: which investors' portfolio companies died more often than
their peers' did.

Unit of analysis: a holding, one (firm, company) pair, dated by the firm's
first round in that company. Each holding's chance of dying is the base rate
of all holdings entered at the same stage in the same year ("cell"), across
every investor in the graph. Summing those chances gives a firm's expected
deaths E; comparing them with its actual deaths O gives its mortality ratio
O/E, which the index reports after empirical-Bayes shrinkage (see stats.py).

Stage and year are adjusted for because they aren't skill: seed deals die
more than Series C deals, and a 2014 deal had less time to die before a 2015
snapshot than a 2008 deal. The company's country is adjusted for too, as a
multiplier, because sources record shutdowns very unevenly by country
(Chinese closures, for instance, rarely reach English-language databases);
the cost is that an investor isn't penalized for its choice of country. A
company with no known country gets the average multiplier: missing data is
no excuse. Sector is not adjusted for: picking sectors is part of the
investor's job.

Each firm is benchmarked against everyone else: its own holdings are left out
of the rates it is compared with (YC is most of the YC-tracked stratum, so it
would otherwise be compared with itself). Rates and country multipliers are
fitted within each period (all years; deals from RECENT_FROM on), and expected
counts are then scaled so that, over the firms the prior is fitted on,
observed equals expected: a ratio of 1.0 is the peer average in every view.

A closure counts only when a source that tracks deaths reports it (see
trackers()): one reported only by a firm's own page or a hand-made list
would land in a stratum that expects almost none. Holdings known only from a
Form D board seat are compared only with each other: the company was alive
and raising when it filed, and the seat is dated by that filing.

Two outcome definitions:
  reported  died = a source reported the company closed (shut down,
            dissolved, bankrupt).
  broad     also counts "presumed_closed" inferences (e.g. the company's
            domain has stopped resolving).
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable

from vcgraph.normalize import name_key, stage_of
from vcgraph.records import NOT_REDISTRIBUTED

from . import stats

MODES = ("reported", "broad")
RECENT_FROM = 2016       # the default view ranks deals from this year on
CELL_PSEUDO = 20.0      # pseudo-holdings pulling sparse cells toward the stage rate
COUNTRY_PSEUDO = 30.0    # pseudo-expected events pulling country multipliers toward 1
COUNTRY_MIN = 300        # holdings a country needs for its own multiplier
MIN_FIT_PORTFOLIO = 10   # firms used to fit the prior
SELF_BENCH = 0.3         # share of its comparison group a firm may make up and still be ranked
# Sources picked by outcome (a list of collapses, of IPOs, of unicorns) or that
# infer rather than report: they say nothing about how completely deaths are seen.
SELECTED_SOURCES = {"curated", "ritter_ipo", "cbinsights_unicorns", "dns_liveness", "portfolios"}
TRACKER_MIN_SHARE = 0.03  # a source "tracks" deaths if this share of its outcomes are closures
TRACKER_MIN_CLOSED = 50
# words a company's re-registered entity adds to its name ("Klarna Group", "Checkr Group")
CORE_DROP = frozenset({"group", "holdings", "holding", "holdco", "global", "inc"})
BOARD_KEYS = ("formd:board",)  # round_key prefix of a Form D board seat
# posterior ratios of the middle 90% of the fitted firms spanning less than this:
# the data can't tell firms apart, so a ranking would be noise
INDISTINCT_SPREAD = 0.1
RANKED_TYPES = ("vc", "corporate_vc", "private_equity", "accelerator", "sovereign",
                "angel_group", "family_office", "hedge_fund", "asset_manager", "unknown")


@dataclass
class Holding:
    company_id: str
    year: int | None
    stage: str
    status: str
    reported_status: str | None
    country: str | None = None
    tracker: str = "untracked"  # which kind of source would have recorded a death
    checkable: bool = False     # our website check reached a verdict on this company
    counted: bool = True        # False when known only from the firm's current website
    on_page: bool = False       # on the firm's own website today
    removed: bool = False       # on an archived copy of the firm's website, gone today
    site_live: bool = False     # our website check found a live site (not a redirect) on one of its domains
    board: bool = False         # counted only through a Form D board seat
    # the same first round, from redistributable sources only: what a page may show
    # beside the company's name (None when only a left-out source dates it)
    open_year: int | None = None
    open_stage: str | None = None


@dataclass
class FirmResult:
    firm_id: str
    holdings: list[Holding] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


def _died(h: Holding, mode: str) -> bool:
    if mode == "reported":
        return h.reported_status == "closed"
    # a live site today outweighs an old closure record
    return (h.status in ("closed", "presumed_closed") and h.reported_status not in ("ipo", "acquired")
            and not h.site_live)


def _exited(h: Holding) -> bool:
    return h.status in ("ipo", "acquired")


def _vintage(y: int | None) -> str:
    if y is None:
        return "undated"
    return "<=1995" if y <= 1995 else str(min(y, 2026))


def trackers(db: sqlite3.Connection) -> dict[str, float]:
    """Source families that report shutdowns, with the share of their outcomes
    that are closures (a rough measure of how completely they see deaths)."""
    share: dict[str, float] = {}
    for src, n, closed in db.execute(
            "SELECT source, count(*), sum(status = 'closed' AND basis = 'reported') FROM outcome GROUP BY source"):
        if src in SELECTED_SOURCES or not n or (closed or 0) < TRACKER_MIN_CLOSED:
            continue
        if closed / n >= TRACKER_MIN_SHARE:
            fam = _family(src)
            share[fam] = max(share.get(fam, 0.0), closed / n)
    return share


def _family(src: str) -> str:
    return "crunchbase" if src.startswith("crunchbase") else src


def company_trackers(db: sqlite3.Connection, share: dict[str, float] | None = None) -> dict[str, str]:
    share = trackers(db) if share is None else share
    best: dict[str, str] = {}
    for cid, src in db.execute("SELECT DISTINCT company_id, source FROM outcome"):
        fam = _family(src)
        if fam in share and share[fam] > share.get(best.get(cid, ""), -1):
            best[cid] = fam
    return best


def page_sources(db: sqlite3.Connection) -> set[str]:
    """Sources that read a firm's own current portfolio listing. Firms drop dead
    companies from their websites, so these list survivors and can't count toward
    mortality. A firm's directory that keeps its dead companies (YC's marks them
    Inactive) is a register, not a listing."""
    closed = {src: c / n for src, n, c in db.execute(
        "SELECT source, count(*), sum(status = 'closed') FROM outcome GROUP BY source") if n}
    out = {"portfolios"}
    for sid, firms in db.execute("SELECT id, firms FROM source"):
        if firms is not None and firms <= 3 and closed.get(sid, 0.0) < 0.10:
            out.add(sid)
    return out


def tracked_status(outs: list[dict], share: dict[str, float],
                   alive: str | None = None) -> tuple[str, str | None]:
    """(status, reported status) from a company's outcomes, counting a reported
    closure only when a source that tracks deaths reports it. A closure only a
    firm's own page or a hand-made list reports stands for nothing; one our website
    check read on the company's own site is an inferred death. `alive`: the
    company's latest sign of life (resolve.sign_of_life), which a closure can't predate."""
    from vcgraph.resolve import resolve_status
    tracked = lambda o: o["source"] == "websites" or _family(o["source"]) in share
    kept = [o for o in outs if not (o["status"] == "closed" and o["basis"] == "reported" and not tracked(o))]
    best = resolve_status(kept, alive)
    s = best["status"] if best else "operating"
    if s == "closed" and _family(best["source"]) not in share:
        s = "presumed_closed"
    rep = resolve_status([o for o in kept if o["basis"] == "reported"
                          and not (o["status"] == "closed" and _family(o["source"]) not in share)], alive)
    return s, rep["status"] if rep else None


def _statuses(db: sqlite3.Connection, share: dict[str, float]) -> dict[str, tuple[str, str | None]]:
    """Each company's (status, reported status), its closures checked by tracked_status."""
    status = {cid: (s, rs) for cid, s, rs in
              db.execute("SELECT company_id, status, reported_status FROM company_status")}
    closers: dict[str, set[str]] = defaultdict(set)
    for cid, src in db.execute("SELECT company_id, source FROM outcome WHERE status = 'closed' AND basis = 'reported'"):
        closers[cid].add(_family(src))
    redo = {cid for cid, fams in closers.items() if not fams & share.keys()}
    from vcgraph.resolve import sign_of_life
    outs: dict[str, list[dict]] = defaultdict(list)
    for cid, src, st, basis, as_of, date, detail in db.execute(
            "SELECT company_id, source, status, basis, as_of, date, detail FROM outcome"):
        if cid in redo:
            outs[cid].append({"source": src, "status": st, "basis": basis, "as_of": as_of or "",
                              "date": date, "detail": detail})
    # the same evidence of later life resolve weighs against a closure
    acts: dict[str, list[tuple]] = defaultdict(list)
    for cid, src, date, rkey, rtype in db.execute(
            "SELECT company_id, source, date, round_key, round_type FROM investment WHERE date IS NOT NULL"):
        if cid in redo:
            acts[cid].append((src, date, rkey, rtype))
    for cid, o in outs.items():
        status[cid] = tracked_status(o, share, sign_of_life(acts.get(cid, []), o))
    return status


def core_name(name: str | None) -> str:
    """A company's name without the words a re-registered entity adds."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return name_key(" ".join(w for w in re.findall(r"[a-z0-9]+", s) if w not in CORE_DROP))


def _after_exit(exit_year: int, dealt: str, seated: str, seen: str) -> bool:
    """A holding the firm took up after the company listed or was sold: its first
    round after the exit; with no round, a board seat over a year after it (no
    company files a Form D for a sold or listed business) or a page listing
    first seen over three years after it (a firm adds a company to its page
    late, not a decade on: BoxGroup's "Salesforce"). A firm's founding year
    can't say: a renamed firm's (Peak XV, 2023) is its new name's."""
    def year(d: str) -> int | None:
        return int(d[:4]) if d[:4].isdigit() else None
    if (y := year(dealt)) is not None:
        return y > exit_year
    if (y := year(seated)) is not None:
        return y > exit_year + 1
    return (y := year(seen)) is not None and y > exit_year + 3


def load_holdings(db: sqlite3.Connection) -> dict[str, list[Holding]]:
    """Every (firm, company) pair, dated by the firm's first round in the company,
    with `counted` False when the only evidence is the firm's current website."""
    share = trackers(db)
    status = _statuses(db, share)
    # a firm that first bought in after the company went public or was sold
    # bought a listed share or a subsidiary's, not a startup: no holding
    exited = {cid: int(d[:4]) for cid, d in db.execute(
        "SELECT company_id, date FROM company_status WHERE status IN ('ipo', 'acquired') AND date IS NOT NULL")
        if d and d[:4].isdigit()}
    country = dict(db.execute("SELECT id, country FROM company"))
    names = dict(db.execute("SELECT id, name FROM company"))
    founded = dict(db.execute("SELECT id, founded FROM company WHERE founded IS NOT NULL"))
    in_yc = {cid for (cid,) in db.execute("SELECT DISTINCT company_id FROM company_ref WHERE source = 'yc'")}
    # companies our own website check reached a verdict on, dead or alive (never
    # chosen by outcome, so they can form a fair comparison group)
    checkable = {cid for (cid,) in db.execute("SELECT DISTINCT company_id FROM outcome WHERE source = 'websites'")}
    # a redirect to another domain is a move, not proof of life: squatters and
    # buyers' sites answer for many dead companies
    live = {cid for (cid,) in db.execute(
        "SELECT DISTINCT company_id FROM outcome WHERE source = 'websites' AND status = 'operating' "
        "AND (detail IS NULL OR detail NOT LIKE 'website check: redirects%')")}
    tracked = company_trackers(db, share)
    pages = page_sources(db)
    # a buyout or growth firm's page lists mature businesses, not startup bets
    no_listings = {fid for (fid,) in db.execute("SELECT id FROM firm WHERE type = 'private_equity'")}
    first: dict[tuple[str, str], tuple] = {}
    first_open: dict[tuple[str, str], tuple] = {}  # the same, from redistributable sources
    counted_ev: dict[tuple[str, str], set[bool]] = defaultdict(set)  # is each counted row a board seat?
    page_now: set[tuple[str, str]] = set()
    page_then: set[tuple[str, str]] = set()
    # the firm's earliest dated round: a page's listing or a Form D board seat is
    # dated when someone first saw it, which can be years after the deal
    dealt: dict[tuple[str, str], str] = {}
    seated: dict[tuple[str, str], str] = {}  # the earliest board seat
    # the holding's year is the earliest date any source gives, whichever kind of
    # source decides whether it is counted
    since: dict[tuple[str, str], str] = {}
    since_open: dict[tuple[str, str], str] = {}
    stage_rank = {"seed": 0, "series_a": 1, "venture_unlabeled": 2, "series_b": 3,
                  "series_c_plus": 4, "late": 5, "debt": 6, "grant": 7, "other": 8}
    for fid, cid, src, date, rtype, rcode, rkey in db.execute(
            "SELECT firm_id, company_id, source, date, round_type, round_code, round_key FROM investment"):
        if src == "curated":
            continue  # a list of collapses: its holdings were picked because they failed
        st = stage_of(rtype, rcode)
        # a public record of the round beats an archived listing beats today's listing
        archived = rkey in ("listed:archived", "listed:then", "listed:new")
        prov = 2 if src in pages and (not archived or fid in no_listings) else 1 if src in pages else 0
        if src in pages:
            (page_then if rkey == "listed:then" else page_now).add((fid, cid))
        if prov < 2:
            counted_ev[(fid, cid)].add(bool(rkey) and rkey.startswith(BOARD_KEYS))
        if date and not (rkey and rkey.startswith(("listed:", *BOARD_KEYS))):
            dealt[(fid, cid)] = min(date, dealt.get((fid, cid), date))
        elif date and rkey and rkey.startswith(BOARD_KEYS):
            seated[(fid, cid)] = min(date, seated.get((fid, cid), date))
        if date:
            since[(fid, cid)] = min(date, since.get((fid, cid), date))
            if src not in NOT_REDISTRIBUTED:
                since_open[(fid, cid)] = min(date, since_open.get((fid, cid), date))
        key = (prov, date or "9999", stage_rank.get(st, 9))
        cur = first.get((fid, cid))
        if cur is None or key < cur[0]:
            first[(fid, cid)] = (key, date, st)
        if src not in NOT_REDISTRIBUTED:
            cur = first_open.get((fid, cid))
            if cur is None or key < cur[0]:
                first_open[(fid, cid)] = (key, date, st)
    board_only = {p for p, ev in counted_ev.items() if ev == {True}}
    # a board seat on a re-registered entity ("Klarna Group") of a company the firm
    # already holds ("Klarna") is the old deal again, not a new one
    twins: dict[tuple[str, str], list[str]] = defaultdict(list)
    for fid, cid in first:
        core = core_name(names.get(cid))
        if len(core) >= 3:
            twins[(fid, core)].append(cid)
    drop: set[tuple[str, str]] = set()
    for (fid, _), cids in twins.items():
        if len(cids) < 2:
            continue
        # keep a counted holding over one known only from today's page, then a
        # public round over a board seat, then the earliest
        keep = min(cids, key=lambda c: (first[(fid, c)][0][0] == 2, (fid, c) in board_only,
                                        first[(fid, c)][1] or "9999", c))
        drop |= {(fid, c) for c in cids if c != keep and (fid, c) in board_only}
        # one company under its old and new domain (skyd.io, skydio.com): the
        # record whose site lives or that exited is the firm's company, and the
        # other's dead domain is no death. Only a presumed death, of a record
        # that could be the same company (no other founding year or country; not
        # two companies Y Combinator lists apart: its Alex and Ohm are two each)
        fine = [c for c in cids if status.get(c, ("operating",))[0] in ("ipo", "acquired")
                or c in live and status.get(c, ("operating",))[0] not in ("closed", "presumed_closed")]
        for c in cids:
            if c in fine or status.get(c, ("operating",))[0] != "presumed_closed":
                continue
            if any(not (founded.get(c) and founded.get(f) and founded[c] != founded[f])
                   and not (country.get(c) and country.get(f) and country[c] != country[f])
                   and not (c in in_yc and f in in_yc) for f in fine):
                drop.add((fid, c))
    out: dict[str, list[Holding]] = defaultdict(list)
    for (fid, cid), ((prov, _, _), date, st) in first.items():
        if (fid, cid) in drop:
            continue
        s, rs = status.get(cid, ("operating", None))
        date = since.get((fid, cid), date)
        year = int(date[:4]) if date else None
        if cid in exited and s in ("ipo", "acquired") and _after_exit(
                exited[cid], dealt.get((fid, cid), ""), seated.get((fid, cid), ""),
                since.get((fid, cid), "")):
            continue
        _, odate, ost = first_open.get((fid, cid), (None, None, None))
        odate = since_open.get((fid, cid), odate)
        out[fid].append(Holding(cid, year, st, s, rs, country.get(cid),
                                tracked.get(cid, "untracked"), cid in checkable, prov < 2,
                                (fid, cid) in page_now, (fid, cid) in page_then and (fid, cid) not in page_now,
                                cid in live, prov < 2 and (fid, cid) in board_only,
                                int(odate[:4]) if odate else None, ost))
    return out


def stratum(h: Holding, mode: str) -> str:
    """Holdings are compared only with holdings whose deaths the same kind of
    source would record: a YC company's death is always reported, a company
    known only from a portfolio page dies unseen. In broad mode a website
    domain also lets a death show up as a dead domain. A holding known only
    from a board seat is compared with other board seats."""
    return (h.tracker + ("+checked" if mode == "broad" and h.checkable else "")
            + ("+board" if h.board else ""))


def cell(h: Holding, mode: str) -> tuple[str, str, str]:
    return (h.stage, _vintage(h.year), stratum(h, mode))


class Rates:
    """Probability of an outcome per (stage, vintage, stratum) cell. Sparse cells
    shrink toward their stage within the stratum, and that toward the stratum.
    rate(h, own) leaves a firm's own holdings (own = counts(its holdings)) out, so
    each firm is compared with everyone else."""

    def __init__(self, holdings: list[Holding], outcome: Callable[[Holding], bool], mode: str) -> None:
        self.mode, self.outcome = mode, outcome
        self.n, self.d, self.N, self.D = self.counts(holdings)

    def _keys(self, h: Holding) -> tuple:
        c = cell(h, self.mode)
        return c, (c[0], c[2]), c[2]

    def counts(self, holdings: list[Holding]) -> tuple:
        n = (Counter(), Counter(), Counter())
        d = (Counter(), Counter(), Counter())
        N = D = 0
        for h in holdings:
            hit = 1 if self.outcome(h) else 0
            for lvl, k in enumerate(self._keys(h)):
                n[lvl][k] += 1
                d[lvl][k] += hit
            N += 1
            D += hit
        return n, d, N, D

    def rate(self, h: Holding, own: tuple | None = None) -> float:
        c, s, t = self._keys(h)
        n, d = self.n, self.d
        if own is None:
            on = od = ({}, {}, {})
            oN = oD = 0
        else:
            on, od, oN, oD = own
        rest = self.N - oN
        overall = (self.D - oD) / rest if rest > 0 else (self.D / self.N if self.N else 0.0)
        p_t = (d[2][t] - od[2].get(t, 0) + CELL_PSEUDO * overall) / (n[2][t] - on[2].get(t, 0) + CELL_PSEUDO)
        p_s = (d[1][s] - od[1].get(s, 0) + CELL_PSEUDO * p_t) / (n[1][s] - on[1].get(s, 0) + CELL_PSEUDO)
        return (d[0][c] - od[0].get(c, 0) + CELL_PSEUDO * p_s) / (n[0][c] - on[0].get(c, 0) + CELL_PSEUDO)

    def table(self) -> dict[tuple[str, str, str], float]:
        """Every cell's rate over all holdings (nobody left out)."""
        return {c: self._cell_rate(c) for c in self.n[0]}

    def _cell_rate(self, c: tuple[str, str, str]) -> float:
        n, d = self.n, self.d
        overall = self.D / self.N if self.N else 0.0
        t, s = c[2], (c[0], c[2])
        p_t = (d[2][t] + CELL_PSEUDO * overall) / (n[2][t] + CELL_PSEUDO)
        p_s = (d[1][s] + CELL_PSEUDO * p_t) / (n[1][s] + CELL_PSEUDO)
        return (d[0][c] + CELL_PSEUDO * p_s) / (n[0][c] + CELL_PSEUDO)


def base_rates(all_holdings: list[Holding], outcome, mode: str) -> dict[tuple[str, str, str], float]:
    """Probability of `outcome` per (stage, vintage, stratum) cell (see Rates)."""
    return Rates(all_holdings, outcome, mode).table()


def country_multipliers(all_holdings: list[Holding], outcome, rate, mode: str) -> dict[str, float]:
    """Observed / expected events per company country, after stage and year.
    `rate` is a cell table or a function of a holding. Holdings with no known
    country get the expected-weighted average of the known countries' multipliers."""
    rate_of = rate if callable(rate) else (lambda h: rate[cell(h, mode)])
    n = Counter(h.country or "unknown" for h in all_holdings)

    def bucket(h: Holding) -> str:
        c = h.country or "unknown"
        return c if c == "unknown" or n[c] >= COUNTRY_MIN else "other"
    o, e = Counter(), Counter()
    for h in all_holdings:
        b = bucket(h)
        o[b] += outcome(h)
        e[b] += rate_of(h)
    mult = {b: (o[b] + COUNTRY_PSEUDO) / (e[b] + COUNTRY_PSEUDO) for b in e}
    known = [b for b in e if b != "unknown"]
    weight = sum(e[b] for b in known)
    mult["unknown"] = sum(e[b] * mult[b] for b in known) / weight if weight else 1.0
    return {"_bucket": bucket, **mult}


def _expected(h: Holding, rates, mult, mode: str) -> float:
    rate = rates.rate(h) if isinstance(rates, Rates) else rates[cell(h, mode)]
    return min(0.999, rate * mult[mult["_bucket"](h)])


# what each metric counts, and the stratum mode its benchmark uses
OUTCOMES: dict[str, tuple[Callable[[Holding], bool], str]] = {
    "reported": (lambda h: _died(h, "reported"), "reported"),
    "broad": (lambda h: _died(h, "broad"), "broad"),
    "exits": (_exited, "reported"),
}


def fit_period(by_firm: dict[str, list[Holding]], firm_type: dict[str, str]) -> dict:
    """Each firm's observed and expected counts over one period's holdings, with
    rates and country multipliers fitted on that period, each firm left out of
    its own benchmark, expected counts scaled so observed = expected over the
    fitting pool, and the empirical-Bayes posterior."""
    everyone = [h for hs in by_firm.values() for h in hs]
    # a firm that makes up most of its own comparison group has no independent peers:
    # with itself in, it is compared with itself; left out, with investors who picked
    # among its companies later (YC against the seed funds that chose YC companies)
    group = Counter(stratum(h, "reported") for h in everyone)
    self_share = {}
    for fid, hs in by_firm.items():
        own = Counter(stratum(h, "reported") for h in hs)
        self_share[fid] = sum(own[stratum(h, "reported")] / group[stratum(h, "reported")] for h in hs) / len(hs)
    pool = [fid for fid, hs in by_firm.items()
            if len(hs) >= MIN_FIT_PORTFOLIO and firm_type.get(fid) in RANKED_TYPES
            and self_share[fid] < SELF_BENCH]
    per_firm: dict[str, dict] = {fid: {"n": len(hs), "n_dated": sum(h.year is not None for h in hs),
                                       "self_share": round(self_share[fid], 3),
                                       "selfbench": self_share[fid] >= SELF_BENCH}
                                 for fid, hs in by_firm.items()}
    alphas, calibration, indistinct, fitted = {}, {}, {}, {}
    for key, (outcome, smode) in OUTCOMES.items():
        rates = Rates(everyone, outcome, smode)
        mult = country_multipliers(everyone, outcome, rates.rate, smode)
        bucket = mult["_bucket"]
        raw: dict[str, tuple[int, float]] = {}
        for fid, hs in by_firm.items():
            own = rates.counts(hs)
            raw[fid] = (sum(1 for h in hs if outcome(h)),
                        sum(min(0.999, rates.rate(h, own) * mult[bucket(h)]) for h in hs))
        # the scale calibrates the benchmark itself (everyone in), so one firm's gap
        # from the rest (YC's, say) doesn't move every other firm's expected count
        o_pool = sum(raw[f][0] for f in pool)
        e_pool = sum(min(0.999, rates.rate(h) * mult[bucket(h)]) for f in pool for h in by_firm[f])
        scale = o_pool / e_pool if e_pool and o_pool else 1.0
        for fid, (o, e) in raw.items():
            per_firm[fid][key] = {"o": o, "e": e * scale}
        alphas[key] = stats.fit_alpha([per_firm[f][key]["o"] for f in pool],
                                      [per_firm[f][key]["e"] for f in pool])
        for m in per_firm.values():
            m[key].update(stats.posterior(m[key]["o"], m[key]["e"], alphas[key]))
        means = sorted(per_firm[f][key]["mean"] for f in pool)
        spread = (means[int(0.95 * (len(means) - 1))] - means[int(0.05 * (len(means) - 1))]) if means else 0.0
        indistinct[key] = spread < INDISTINCT_SPREAD
        e_loo = sum(per_firm[f][key]["e"] for f in pool)
        calibration[key] = {"o_e_before_scaling": round(o_pool / e_pool, 4) if e_pool else None,
                            "scale": round(scale, 4),
                            "o_e_firms_left_out": round(o_pool / e_loo, 4) if e_loo else None,
                            "spread_p5_p95": round(spread, 4)}
        fitted[key] = (rates, mult, scale)
    return {"firms": per_firm, "alpha": alphas, "fit_pool": len(pool), "calibration": calibration,
            "indistinct": indistinct, "fitted": fitted}


def compute(db: sqlite3.Connection) -> dict:
    all_holdings = load_holdings(db)
    holdings = {f: [h for h in hs if h.counted] for f, hs in all_holdings.items()}
    holdings = {f: hs for f, hs in holdings.items() if hs}
    firm_type = dict(db.execute("SELECT id, type FROM firm"))

    whole = fit_period(holdings, firm_type)
    # the same, on deals from RECENT_FROM on: what the firm has been doing lately
    recent_holdings = {f: rec for f, hs in holdings.items()
                       if (rec := [h for h in hs if h.year is not None and h.year >= RECENT_FROM])}
    recent = fit_period(recent_holdings, firm_type)

    def expected_fn(fit: dict):
        def expected(h: Holding, mode: str) -> float:
            rates, mult, scale = fit["fitted"][mode]
            return min(0.999, rates.rate(h) * mult[mult["_bucket"](h)] * scale)
        return expected

    cells = {mode: {f"{s}|{v}|{t}": round(p, 4) for (s, v, t), p in whole["fitted"][mode][0].table().items()}
             for mode in MODES}
    countries = {mode: {k: round(v, 3) for k, v in whole["fitted"][mode][1].items() if k != "_bucket"}
                 for mode in MODES}
    recent_countries = {mode: {k: round(v, 3) for k, v in recent["fitted"][mode][1].items() if k != "_bucket"}
                        for mode in MODES}
    listed = {f: sum(not h.counted for h in hs) for f, hs in all_holdings.items()}
    page_holdings = {f: [h for h in hs if h.on_page or h.removed] for f, hs in all_holdings.items()}
    return {"firms": whole["firms"], "holdings": holdings, "listed": listed, "page_holdings": page_holdings,
            "alpha": whole["alpha"], "recent": recent["firms"], "recent_holdings": recent_holdings,
            "recent_alpha": recent["alpha"], "recent_fit_pool": recent["fit_pool"],
            "fit_pool": whole["fit_pool"], "cells": cells, "country_multipliers": countries,
            "recent_country_multipliers": recent_countries,
            "calibration": whole["calibration"], "recent_calibration": recent["calibration"],
            "indistinct": whole["indistinct"], "recent_indistinct": recent["indistinct"],
            "trackers": trackers(db),
            "expected": expected_fn(whole), "recent_expected": expected_fn(recent)}
