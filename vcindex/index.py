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
the cost is that an investor isn't penalized for its choice of country.
Sector is not adjusted for: picking sectors is part of the investor's job.

Two outcome definitions:
  reported  died = a source reported the company closed (shut down,
            dissolved, bankrupt).
  broad     also counts "presumed_closed" inferences (e.g. the company's
            domain has stopped resolving).
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from vcgraph.normalize import stage_of

from . import stats

MODES = ("reported", "broad")
RECENT_FROM = 2016       # the default view ranks deals from this year on
CELL_PSEUDO = 20.0      # pseudo-holdings pulling sparse cells toward the stage rate
COUNTRY_PSEUDO = 30.0    # pseudo-expected events pulling country multipliers toward 1
COUNTRY_MIN = 300        # holdings a country needs for its own multiplier
MIN_FIT_PORTFOLIO = 10   # firms used to fit the prior
# Sources picked by outcome (a list of collapses, of IPOs, of unicorns) or that
# infer rather than report: they say nothing about how completely deaths are seen.
SELECTED_SOURCES = {"curated", "ritter_ipo", "cbinsights_unicorns", "dns_liveness", "portfolios"}
TRACKER_MIN_SHARE = 0.03  # a source "tracks" deaths if this share of its outcomes are closures
TRACKER_MIN_CLOSED = 50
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
    site_live: bool = False     # our website check found a live site on one of its domains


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


def company_trackers(db: sqlite3.Connection) -> dict[str, str]:
    share = trackers(db)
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


def load_holdings(db: sqlite3.Connection) -> dict[str, list[Holding]]:
    """Every (firm, company) pair, dated by the firm's first round in the company,
    with `counted` False when the only evidence is the firm's current website."""
    status = {cid: (s, rs) for cid, s, rs in
              db.execute("SELECT company_id, status, reported_status FROM company_status")}
    country = dict(db.execute("SELECT id, country FROM company"))
    # companies our own website check reached a verdict on, dead or alive (never
    # chosen by outcome, so they can form a fair comparison group)
    checkable = {cid for (cid,) in db.execute("SELECT DISTINCT company_id FROM outcome WHERE source = 'websites'")}
    live = {cid for (cid,) in db.execute(
        "SELECT DISTINCT company_id FROM outcome WHERE source = 'websites' AND status = 'operating'")}
    tracked = company_trackers(db)
    pages = page_sources(db)
    # a buyout or growth firm's page lists mature businesses, not startup bets
    no_listings = {fid for (fid,) in db.execute("SELECT id FROM firm WHERE type = 'private_equity'")}
    first: dict[tuple[str, str], tuple] = {}
    page_now: set[tuple[str, str]] = set()
    page_then: set[tuple[str, str]] = set()
    stage_rank = {"seed": 0, "series_a": 1, "venture_unlabeled": 2, "series_b": 3,
                  "series_c_plus": 4, "late": 5, "debt": 6, "grant": 7, "other": 8}
    for fid, cid, src, date, rtype, rcode, rkey in db.execute(
            "SELECT firm_id, company_id, source, date, round_type, round_code, round_key FROM investment"):
        st = stage_of(rtype, rcode)
        # a public record of the round beats an archived listing beats today's listing
        archived = rkey in ("listed:archived", "listed:then", "listed:new")
        prov = 2 if src in pages and (not archived or fid in no_listings) else 1 if src in pages else 0
        if src in pages:
            (page_then if rkey == "listed:then" else page_now).add((fid, cid))
        key = (prov, date or "9999", stage_rank.get(st, 9))
        cur = first.get((fid, cid))
        if cur is None or key < cur[0]:
            first[(fid, cid)] = (key, date, st)
    out: dict[str, list[Holding]] = defaultdict(list)
    for (fid, cid), ((prov, _, _), date, st) in first.items():
        s, rs = status.get(cid, ("operating", None))
        year = int(date[:4]) if date else None
        out[fid].append(Holding(cid, year, st, s, rs, country.get(cid),
                                tracked.get(cid, "untracked"), cid in checkable, prov < 2,
                                (fid, cid) in page_now, (fid, cid) in page_then and (fid, cid) not in page_now,
                                cid in live))
    return out


def stratum(h: Holding, mode: str) -> str:
    """Holdings are compared only with holdings whose deaths the same kind of
    source would record: a YC company's death is always reported, a company
    known only from a portfolio page dies unseen. In broad mode a website
    domain also lets a death show up as a dead domain."""
    return h.tracker + ("+checked" if mode == "broad" and h.checkable else "")


def cell(h: Holding, mode: str) -> tuple[str, str, str]:
    return (h.stage, _vintage(h.year), stratum(h, mode))


def base_rates(all_holdings: list[Holding], outcome, mode: str) -> dict[tuple[str, str, str], float]:
    """Probability of `outcome` per (stage, vintage, stratum) cell. Sparse cells
    shrink toward their stage within the stratum, and that toward the stratum."""
    n_cell, d_cell = Counter(), Counter()
    n_stage, d_stage = Counter(), Counter()
    n_str, d_str = Counter(), Counter()
    for h in all_holdings:
        c = cell(h, mode)
        hit = outcome(h)
        n_cell[c] += 1
        d_cell[c] += hit
        n_stage[(c[0], c[2])] += 1
        d_stage[(c[0], c[2])] += hit
        n_str[c[2]] += 1
        d_str[c[2]] += hit
    overall = sum(d_str.values()) / max(1, sum(n_str.values()))
    p_str = {s: (d_str[s] + CELL_PSEUDO * overall) / (n_str[s] + CELL_PSEUDO) for s in n_str}
    p_stage = {k: (d_stage[k] + CELL_PSEUDO * p_str[k[1]]) / (n_stage[k] + CELL_PSEUDO) for k in n_stage}
    return {c: (d_cell[c] + CELL_PSEUDO * p_stage[(c[0], c[2])]) / (n_cell[c] + CELL_PSEUDO)
            for c in n_cell}


def country_multipliers(all_holdings: list[Holding], outcome, rates, mode: str) -> dict[str, float]:
    """Observed / expected events per company country, after stage and year."""
    n = Counter(h.country or "unknown" for h in all_holdings)
    bucket = lambda h: (h.country or "unknown") if n[h.country or "unknown"] >= COUNTRY_MIN else "other"
    o, e = Counter(), Counter()
    for h in all_holdings:
        b = bucket(h)
        o[b] += outcome(h)
        e[b] += rates[cell(h, mode)]
    mult = {b: (o[b] + COUNTRY_PSEUDO) / (e[b] + COUNTRY_PSEUDO) for b in e}
    return {"_bucket": bucket, **mult}


def _expected(h: Holding, rates, mult, mode: str) -> float:
    return min(0.999, rates[cell(h, mode)] * mult[mult["_bucket"](h)])


def compute(db: sqlite3.Connection) -> dict:
    all_holdings = load_holdings(db)
    holdings = {f: [h for h in hs if h.counted] for f, hs in all_holdings.items()}
    holdings = {f: hs for f, hs in holdings.items() if hs}
    firm_type = dict(db.execute("SELECT id, type FROM firm"))
    everyone = [h for hs in holdings.values() for h in hs]

    rates = {m: base_rates(everyone, lambda h, m=m: _died(h, m), m) for m in MODES}
    exit_rates = base_rates(everyone, _exited, "reported")
    mults = {m: country_multipliers(everyone, lambda h, m=m: _died(h, m), rates[m], m) for m in MODES}
    exit_mult = country_multipliers(everyone, _exited, exit_rates, "reported")

    def firm_metrics(by_firm: dict[str, list[Holding]]) -> tuple[dict[str, dict], dict, int]:
        per_firm: dict[str, dict] = {}
        for fid, hs in by_firm.items():
            m: dict = {"n": len(hs), "n_dated": sum(h.year is not None for h in hs)}
            for mode in MODES:
                o = sum(_died(h, mode) for h in hs)
                e = sum(_expected(h, rates[mode], mults[mode], mode) for h in hs)
                m[mode] = {"o": o, "e": e}
            ox = sum(_exited(h) for h in hs)
            ex = sum(_expected(h, exit_rates, exit_mult, "reported") for h in hs)
            m["exits"] = {"o": ox, "e": ex}
            per_firm[fid] = m
        pool = [fid for fid, m in per_firm.items()
                if m["n"] >= MIN_FIT_PORTFOLIO and firm_type.get(fid) in RANKED_TYPES]
        alphas = {}
        for key in (*MODES, "exits"):
            alphas[key] = stats.fit_alpha([per_firm[f][key]["o"] for f in pool],
                                          [per_firm[f][key]["e"] for f in pool])
        for m in per_firm.values():
            for key in (*MODES, "exits"):
                m[key].update(stats.posterior(m[key]["o"], m[key]["e"], alphas[key]))
        return per_firm, alphas, len(pool)

    per_firm, alphas, fit_pool = firm_metrics(holdings)
    # the same, on deals from RECENT_FROM on: what the firm has been doing lately
    recent_holdings = {f: rec for f, hs in holdings.items()
                       if (rec := [h for h in hs if h.year is not None and h.year >= RECENT_FROM])}
    recent, recent_alphas, recent_pool = firm_metrics(recent_holdings)

    cells = {mode: {f"{s}|{v}|{t}": round(p, 4) for (s, v, t), p in r.items()}
             for mode, r in rates.items()}
    countries = {mode: {k: round(v, 3) for k, v in m.items() if k != "_bucket"}
                 for mode, m in mults.items()}
    listed = {f: sum(not h.counted for h in hs) for f, hs in all_holdings.items()}
    page_holdings = {f: [h for h in hs if h.on_page or h.removed] for f, hs in all_holdings.items()}
    return {"firms": per_firm, "holdings": holdings, "listed": listed, "page_holdings": page_holdings,
            "alpha": alphas, "recent": recent, "recent_holdings": recent_holdings,
            "recent_alpha": recent_alphas, "recent_fit_pool": recent_pool,
            "fit_pool": fit_pool, "cells": cells, "country_multipliers": countries,
            "trackers": trackers(db),
            "expected": lambda h, mode: _expected(h, rates[mode], mults[mode], mode)}
