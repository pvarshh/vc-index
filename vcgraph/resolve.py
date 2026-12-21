"""Merge every staged source into one graph: data/vcgraph.sqlite.

Matching. Records from different sources are the same entity when they share
an identifier (domain, Wikidata QID, Crunchbase permalink, SEC CIK/CRD, ...).
An identifier only links records when it is unambiguous: if one source has
two records with the same value (two companies on one domain), that value
links neither of them. Companies without a shared identifier fall back to
normalized name + country, under the same rule. Firms also merge on
normalized name alone (investor names are distinctive and their countries are
often missing), plus the alias table in data/curated/firm_aliases.json.

Outcomes. A company's status is the earliest reported terminal event (ipo,
acquired, closed) across sources; failing that, an inferred
"presumed_closed" unless a later source shows it operating; failing that,
the latest "operating".
"""

from __future__ import annotations

import functools
import hashlib
import re
import json
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from . import firstseen
from .classify import classify
from .connectors import all_connectors
from .normalize import brands_agree, display_name, domain, firm_stem, firm_strict_key, name_key
from .records import ROOT, read_staging, staged_sources

DB_PATH = ROOT / "data" / "vcgraph.sqlite"
ALIASES_PATH = ROOT / "data" / "curated" / "firm_aliases.json"
TYPES_PATH = ROOT / "data" / "curated" / "firm_types.json"

# Higher wins when sources disagree on a company's or firm's attributes.
SOURCE_PRIORITY = {"curated": 100, "crunchbase2015": 80, "yc": 75, "wikidata": 60, "websites": 1, "dns_liveness": 1}
DEFAULT_PRIORITY = 50

STRONG_IDS = ("wikidata", "crunchbase", "domain", "sec_cik", "sec_crd", "lei",
              "yc", "uk_companies_house", "permid")
TERMINAL = ("ipo", "acquired", "closed")
MIN_NAME_KEY = 4


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        p = self.parent.setdefault(x, x)
        while p != self.parent[p]:
            self.parent[p] = self.parent[self.parent[p]]
            p = self.parent[p]
        self.parent[x] = p
        return p

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _node(source: str, key: str) -> str:
    return f"{source}\x1f{key}"


def _link_unambiguous(uf: UnionFind, groups: dict[Any, list[tuple[str, str]]]) -> int:
    """groups: match value -> [(source, node)]. Union across sources where each
    source contributes exactly one node for that value."""
    links = 0
    for members in groups.values():
        by_source: dict[str, list[str]] = defaultdict(list)
        for src, node in members:
            by_source[src].append(node)
        chosen = [nodes[0] for nodes in by_source.values() if len(nodes) == 1]
        for other in chosen[1:]:
            if uf.find(chosen[0]) != uf.find(other):
                uf.union(chosen[0], other)
                links += 1
    return links


# fund domiciles: a Luxembourg or Cayman entity says nothing about where the firm sits
_OFFSHORE = {"LUX", "CYM", "GGY", "JEY", "VGB", "BMU", "GIB", "IMN", "MUS", "LIE"}
MIN_STEM = 5
# words missing from the system dictionary that still name many unrelated firms
_GENERIC = set("""healthcare health tech technology technologies digital global international growth
innovation innovations life sciences bio biotech medtech fintech medical energy clean cleantech impact
social strategic private asia asian china chinese india indian europe european america american pacific
atlantic nordic africa african latam latin first new next one alpha beta gamma delta omega""".split())


@functools.cache
def _dictionary() -> frozenset[str] | None:
    try:
        with open("/usr/share/dict/words", encoding="utf-8", errors="ignore") as f:
            return frozenset(w.strip().lower() for w in f)
    except OSError:
        return None


def _portfolios(sources: list[str], company_id: dict[str, str]) -> dict[str, set[str]]:
    """Firm record -> the companies its investments name (resolved company ids)."""
    out: dict[str, set[str]] = defaultdict(set)
    for s in sources:
        for r in read_staging(s, "investment"):
            cid = company_id.get(_node(s, r["company_key"]))
            if cid:
                out[_node(s, r["firm_key"])].add(cid)
    return out


SHARED_TO_MERGE = 2  # portfolio companies two same-stem records must share to be one firm


def _link_stems(uf: UnionFind, firms: dict[str, dict], portfolio: dict[str, set[str]] | None = None) -> int:
    """Merge firm records whose names differ only in legal, role and brand words
    ("Gaingels Ventures LLC", "Gaingels Management LLC", "Gaingels"), where nothing
    says they are different firms:
    - brand words: a record joins a group only if its brand words agree with every
      member's ("Signal Ventures" never joins "Signal Capital", and "Delta Partners"
      can't bridge "Delta Capital" and "Delta Ventures");
    - countries: two known home countries must agree (fund domiciles don't count);
    - a record with no brand word joins only when the others agree on one firm;
    - a stem made of ordinary words ("Delta", "Asset", "Healthcare") is too common
      for any of that: there, names must match apart from legal and management
      words ("Notion Capital LLC" and "Notion Capital", not "Notion Ventures");
    - and wherever the rules above leave two records of one stem apart, they still
      merge when their brand words and countries agree and their portfolios share
      SHARED_TO_MERGE or more companies ("Blast" and "Blast.club")."""
    words = _dictionary()
    groups: dict[str, list[tuple[str, frozenset, str | None, bool]]] = defaultdict(list)
    common = {}
    for n, r in firms.items():
        stem, brand, core, role = firm_stem(r.get("name") or "")
        if len(stem) < MIN_STEM:
            continue
        c = r.get("country")
        groups[stem].append((n, brand, None if c in _OFFSHORE else c, role))
        common[stem] = words is None or all(w in words or w in _GENERIC for w in core)
    links = 0

    def join(a: str, b: str) -> None:
        nonlocal links
        if uf.find(a) != uf.find(b):
            uf.union(a, b)
            links += 1

    def fits(x, y) -> bool:
        return brands_agree(x[1], y[1]) and (not x[2] or not y[2] or x[2] == y[2])

    for stem, g in groups.items():
        if len(g) < 2 or len({name_key(firms[n]["name"]) for n, *_ in g}) > 8:
            continue  # one name, or a stem so common it names many firms
        if portfolio:
            for i, x in enumerate(g):
                px = portfolio.get(x[0])
                if not px or len(px) < SHARED_TO_MERGE:
                    continue
                for y in g[i + 1:]:
                    py = portfolio.get(y[0])
                    if py and fits(x, y) and len(px & py) >= SHARED_TO_MERGE:
                        join(x[0], y[0])
        if common[stem]:
            by_key: dict[tuple, list] = defaultdict(list)
            for x in g:
                by_key[firm_strict_key(firms[x[0]]["name"])].append(x)
            for members in by_key.values():
                for y in members[1:]:
                    if fits(members[0], y):
                        join(members[0][0], y[0])
            continue
        comps: list[list] = []
        for x in (x for x in g if x[1]):
            hit = [cp for cp in comps if all(fits(x, y) for y in cp)]
            if len(hit) == 1:
                hit[0].append(x)
            elif not hit:
                comps.append([x])
            # agreeing with two groups that disagree with each other: leave it out
        for cp in comps:
            for y in cp[1:]:
                join(cp[0][0], y[0])
        if len(comps) > 1:
            continue  # bare names could belong to either firm
        bare = [x for x in g if not x[1]]
        anchor = comps[0] if comps else bare[:1]
        for x in bare:
            if x is not anchor[0] and all(not x[2] or not y[2] or x[2] == y[2] for y in anchor):
                join(anchor[0][0], x[0])
                anchor.append(x)
    return links


def _link_advisers(uf: UnionFind, firms: dict[str, dict]) -> int:
    """A registered adviser's legal name is often the firm's brand plus its role
    ('Accel Management Co. L.L.C', 'Sequoia Capital Operations, LLC'), and its
    filed website a social page, so nothing else joins it to the firm. Join each
    adviser record (one with a CRD number) to the firm whose own name is the brand
    alone, when exactly one firm has that name and their home countries agree."""
    def home(n: str) -> str | None:
        c = firms[n].get("country")
        return None if c in _OFFSHORE else c
    brand: dict[str, set[str]] = defaultdict(set)
    for n, r in firms.items():
        if not (r.get("ids") or {}).get("sec_crd"):
            brand[firm_strict_key(r.get("name") or "")].add(uf.find(n))
    countries: dict[str, set[str]] = defaultdict(set)
    for n in firms:
        if home(n):
            countries[uf.find(n)].add(home(n))
    links = 0
    for n, r in firms.items():
        if not (r.get("ids") or {}).get("sec_crd"):
            continue
        key = firm_strict_key(r.get("name") or "")
        targets = {uf.find(t) for t in brand.get(key, ())} - {uf.find(n)}
        if len(key.replace(" ", "")) < MIN_STEM or len(targets) != 1:
            continue
        t = targets.pop()
        if home(n) and countries[t] and home(n) not in countries[t]:
            continue
        merged = countries[uf.find(n)] | countries[t]
        uf.union(t, n)
        countries[uf.find(t)] = merged
        links += 1
    return links


def _homonyms(nodes: list[str], firms: dict[str, dict],
              portfolio: dict[str, set[str]] | None = None) -> list[list[str]]:
    """Split firms sharing a name into the different firms it names: records whose
    country and website both differ are two firms ('Quest Ventures' of Phoenix,
    qvsw.com, and of Singapore, questventures.com). One differing alone is often
    the same firm recorded two ways, so that still merges, and so do records that
    share portfolio companies (Gobi Partners moved from Shanghai to Kuala Lumpur)."""
    def attrs(n):
        r = firms[n]
        d = (r.get("ids") or {}).get("domain") or domain(r.get("website"))
        return r.get("country"), d
    groups: list[tuple[list[str], set, set]] = []
    for n in nodes:
        c, d = attrs(n)
        for g, cs, ds in groups:
            if not (c and d and cs and ds and c not in cs and d not in ds):
                g.append(n)
                if c:
                    cs.add(c)
                if d:
                    ds.add(d)
                break
        else:
            groups.append(([n], {c} - {None, ""}, {d} - {None, ""}))
    out = [g for g, _, _ in groups]
    if portfolio and len(out) > 1:
        held = [set().union(*(portfolio.get(n, set()) for n in g)) for g in out]
        i = 0
        while i < len(out):
            j = i + 1
            while j < len(out):
                if len(held[i] & held[j]) >= SHARED_TO_MERGE:
                    out[i] += out.pop(j)
                    held[i] |= held.pop(j)
                    j = i + 1
                else:
                    j += 1
            i += 1
    return out


def _one_word(name: str, key: str, words: set[str] | None) -> bool:
    """A single ordinary word, which many unrelated companies are called."""
    return len(re.findall(r"[a-z0-9]+", name.lower())) < 2 and (words is None or key in words)


def _link_name_only(uf: UnionFind, companies: dict[str, dict]) -> int:
    """Name alone, for distinctive names: joins a firm's portfolio-page record (a
    domain, no country) with a dataset's record of the same company that has no
    domain ('Acopia Networks', acquired, in Crunchbase). Only when exactly one
    record cluster with that name has a domain, and known countries agree."""
    words = _dictionary()
    has_domain = {uf.find(n) for n, r in companies.items() if r.get("domain")}
    groups: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for n, r in companies.items():
        nm = r.get("name") or ""
        k = name_key(nm)
        if len(k) < 6:
            continue
        if _one_word(nm, k, words):
            continue  # one ordinary word names many companies
        groups[k].append((r["source"], n))
    keep = {}
    for k, m in groups.items():
        roots = {uf.find(n) for _, n in m}
        if len(roots) < 2 or len(roots & has_domain) != 1:
            continue
        if len({companies[n].get("country") for _, n in m} - {None, ""}) > 1:
            continue
        keep[k] = m
    return _link_unambiguous(uf, keep)


def _priority(source: str) -> int:
    return SOURCE_PRIORITY.get(source, DEFAULT_PRIORITY)


def _stable_id(prefix: str, nodes: list[str]) -> str:
    """ID from the highest-priority member, so it survives rebuilds."""
    best = min(nodes, key=lambda n: (-_priority(n.split("\x1f", 1)[0]), n))
    return prefix + hashlib.sha1(best.encode()).hexdigest()[:12]


def _merge_attrs(recs: list[dict], fields: tuple[str, ...]) -> dict:
    out: dict[str, Any] = {}
    for r in sorted(recs, key=lambda r: -_priority(r["source"])):
        for f in fields:
            if out.get(f) in (None, "") and r.get(f) not in (None, ""):
                out[f] = r[f]
    return out


SCHEMA = """
CREATE TABLE source (id TEXT PRIMARY KEY, name TEXT, url TEXT, license TEXT, as_of TEXT,
                     firms INT, companies INT, investments INT, outcomes INT, funds INT);
CREATE TABLE firm (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT, country TEXT, city TEXT,
                   website TEXT, founded INT, aum_usd REAL, sources TEXT);
CREATE TABLE firm_ref (firm_id TEXT, source TEXT, key TEXT, name TEXT, scheme TEXT, value TEXT);
CREATE TABLE company (id TEXT PRIMARY KEY, name TEXT NOT NULL, domain TEXT, country TEXT,
                      city TEXT, category TEXT, founded INT, funding_total_usd REAL, sources TEXT);
CREATE TABLE company_ref (company_id TEXT, source TEXT, key TEXT, scheme TEXT, value TEXT);
CREATE TABLE investment (firm_id TEXT, company_id TEXT, source TEXT, date TEXT, round_type TEXT,
                         round_code TEXT, round_amount_usd REAL, round_key TEXT, lead INT);
CREATE TABLE outcome (company_id TEXT, source TEXT, status TEXT, basis TEXT, as_of TEXT,
                      date TEXT, detail TEXT, url TEXT);
CREATE TABLE company_status (company_id TEXT PRIMARY KEY, status TEXT, basis TEXT, as_of TEXT,
                             date TEXT, source TEXT, reported_status TEXT);
CREATE TABLE fund (id TEXT PRIMARY KEY, firm_id TEXT, name TEXT, vintage INT, size_usd REAL,
                   fund_type TEXT, source TEXT, sources TEXT);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
"""
INDEXES = """
CREATE INDEX ix_inv_firm ON investment(firm_id);
CREATE INDEX ix_inv_co ON investment(company_id);
CREATE INDEX ix_out_co ON outcome(company_id);
CREATE INDEX ix_fref ON firm_ref(firm_id);
CREATE INDEX ix_fref_v ON firm_ref(scheme, value);
CREATE INDEX ix_cref ON company_ref(company_id);
CREATE INDEX ix_cref_v ON company_ref(scheme, value);
CREATE INDEX ix_fund_firm ON fund(firm_id);
CREATE INDEX ix_firm_name ON firm(name);
CREATE INDEX ix_co_name ON company(name);
"""


def resolve_status(outs: list[dict]) -> dict | None:
    """Pick one status for a company from all its outcome records."""
    if not outs:
        return None
    reported_terminal = [o for o in outs if o["status"] in TERMINAL and o["basis"] == "reported"]
    if reported_terminal:
        best = min(reported_terminal,
                   key=lambda o: (o.get("date") or o["as_of"], TERMINAL.index(o["status"])))
        return best
    operating = [o for o in outs if o["status"] == "operating"]
    latest_op = max((o["as_of"] for o in operating), default="")
    # a company with several domains is alive if any of its sites is: a dead old domain
    # next to a live current one is a move, not a death
    site_live = max((o["as_of"] for o in operating if o.get("source") == "websites"), default="")
    inferred = [o for o in outs if o["basis"] == "inferred" and o["status"] != "operating"]
    if inferred:
        inf = max(inferred, key=lambda o: o["as_of"])
        if inf["as_of"] >= latest_op and site_live < inf["as_of"]:  # a same-day check beats a firm still listing the company
            return inf
    if operating:
        return max(operating, key=lambda o: o["as_of"])
    return max(outs, key=lambda o: o["as_of"])


def build(db_path: Path = DB_PATH) -> dict[str, int]:
    t0 = time.time()
    sources = staged_sources()
    metas = {k: m.META for k, m in all_connectors().items()}
    aliases = {}
    if ALIASES_PATH.exists():
        raw = json.loads(ALIASES_PATH.read_text())
        aliases = {name_key(a): name_key(c) for a, c in raw.items() if not a.startswith("_")}
    type_overrides = {}
    if TYPES_PATH.exists():
        raw = json.loads(TYPES_PATH.read_text())
        type_overrides = {name_key(n): t for n, t in raw.items() if not n.startswith("_")}

    # ---- companies -------------------------------------------------------
    companies: dict[str, dict] = {}
    for s in sources:
        for r in read_staging(s, "company"):
            companies[_node(s, r["key"])] = r
    cuf = UnionFind()
    for n in companies:
        cuf.find(n)
    stats: Counter = Counter()
    for scheme in STRONG_IDS:
        groups: dict[str, list] = defaultdict(list)
        for n, r in companies.items():
            v = (r.get("ids") or {}).get(scheme)
            if scheme == "domain" and not v:
                v = r.get("domain")
            if v:
                groups[str(v).lower()].append((r["source"], n))
        stats[f"company_links_{scheme}"] = _link_unambiguous(cuf, groups)
    # name + country fallback, only for clusters that have no domain yet
    has_domain = {cuf.find(n) for n, r in companies.items() if r.get("domain")}
    groups = defaultdict(list)
    words = _dictionary()
    for n, r in companies.items():
        k = name_key(r["name"])
        if len(k) >= MIN_NAME_KEY and r.get("country"):
            key = (k, r["country"])
            # One ordinary word ("Olive") names many companies in a country: there
            # the city must agree too, so Columbus's Olive stays apart from San Francisco's.
            if _one_word(r["name"], k, words):
                key += ((r.get("city") or "").strip().lower(),)
            groups[key].append((r["source"], n))
    # Two different domained companies sharing a name make the name ambiguous.
    groups = {k: m for k, m in groups.items()
              if len({cuf.find(n) for _, n in m if cuf.find(n) in has_domain}) <= 1}
    stats["company_links_name"] = _link_unambiguous(cuf, groups)
    stats["company_links_name_only"] = _link_name_only(cuf, companies)

    clusters: dict[str, list[str]] = defaultdict(list)
    for n in companies:
        clusters[cuf.find(n)].append(n)
    company_id: dict[str, str] = {}
    company_rows = []
    company_refs = []
    for root, nodes in clusters.items():
        cid = _stable_id("c_", nodes)
        recs = [companies[n] for n in nodes]
        a = _merge_attrs(recs, ("name", "domain", "country", "city", "category",
                                "founded", "funding_total_usd"))
        a["name"] = display_name([r.get("name") for r in sorted(recs, key=lambda r: -_priority(r["source"]))])
        company_rows.append((cid, a.get("name"), a.get("domain"), a.get("country"),
                             a.get("city"), a.get("category"), a.get("founded"),
                             a.get("funding_total_usd"),
                             ",".join(sorted({r["source"] for r in recs}))))
        for n in nodes:
            company_id[n] = cid
            r = companies[n]
            company_refs.append((cid, r["source"], r["key"], None, None))
            for sch, v in (r.get("ids") or {}).items():
                company_refs.append((cid, r["source"], r["key"], sch, str(v)))
    del companies

    # ---- firms -----------------------------------------------------------
    firms: dict[str, dict] = {}
    for s in sources:
        for r in read_staging(s, "firm"):
            firms[_node(s, r["key"])] = r
    fuf = UnionFind()
    for n in firms:
        fuf.find(n)
    for scheme in STRONG_IDS:
        groups = defaultdict(list)
        for n, r in firms.items():
            v = (r.get("ids") or {}).get(scheme)
            if v:
                groups[str(v).lower()].append((r["source"], n))
        stats[f"firm_links_{scheme}"] = _link_unambiguous(fuf, groups)
    # Firms merge on name alone, within and across sources.
    by_name: dict[str, list[str]] = defaultdict(list)
    for n, r in firms.items():
        k = name_key(r["name"])
        k = aliases.get(k, k)
        if len(k) >= MIN_NAME_KEY:
            by_name[k].append(n)
    portfolio = _portfolios(sources, company_id)
    for nodes in by_name.values():
        groups = _homonyms(nodes, firms, portfolio)
        for group in groups:
            for other in group[1:]:
                if fuf.find(group[0]) != fuf.find(other):
                    fuf.union(group[0], other)
                    stats["firm_links_name"] += 1
        stats["firm_homonyms_kept_apart"] += len(groups) - 1

    stats["firm_links_adviser"] = _link_advisers(fuf, firms)
    stats["firm_links_stem"] = _link_stems(fuf, firms, portfolio)

    fclusters: dict[str, list[str]] = defaultdict(list)
    for n in firms:
        fclusters[fuf.find(n)].append(n)
    firm_id: dict[str, str] = {}
    for root, nodes in fclusters.items():
        fid = _stable_id("f_", nodes)
        for n in nodes:
            firm_id[n] = fid

    # ---- investments -----------------------------------------------------
    investments = []
    round_mix: dict[str, Counter] = defaultdict(Counter)
    missing = Counter()
    seen = firstseen.Register()
    track = firstseen.tracked_sources()
    for s in sources:
        rows = list(read_staging(s, "investment"))
        if s in track:
            seen.update(s, rows)
            rows = [seen.mark(s, r) for r in rows]
            stats[f"listed_new_{s}"] = sum(r.get("round_key") == "listed:new" for r in rows)
        for r in rows:
            fid = firm_id.get(_node(s, r["firm_key"]))
            cid = company_id.get(_node(s, r["company_key"]))
            if not fid or not cid:
                missing[s] += 1
                continue
            investments.append((fid, cid, s, r.get("date"), r.get("round_type"),
                                r.get("round_code"), r.get("round_amount_usd"),
                                r.get("round_key"), 1 if r.get("lead") else None))
            round_mix[fid][r.get("round_type") or "unknown"] += 1
    stats["investments_unlinked"] = sum(missing.values())
    seen.save()
    stats.update(seen.stats)

    firm_rows = []
    firm_refs = []
    for root, nodes in fclusters.items():
        fid = firm_id[nodes[0]]
        recs = [firms[n] for n in nodes]
        a = _merge_attrs(recs, ("name", "country", "city", "website", "founded", "aum_usd"))
        a["name"] = display_name([r.get("name") for r in sorted(recs, key=lambda r: -_priority(r["source"]))],
                                 firm=True)
        hints = [(r["source"], r.get("type_hint")) for r in sorted(recs, key=lambda r: -_priority(r["source"]))]
        override = next((type_overrides[name_key(r["name"])] for r in recs
                         if name_key(r["name"]) in type_overrides), None)
        ftype = override or classify(a["name"], [h for h in hints if h[1]],
                                     round_mix.get(fid, Counter()))
        firm_rows.append((fid, a["name"], ftype, a.get("country"), a.get("city"),
                          a.get("website"), a.get("founded"), a.get("aum_usd"),
                          ",".join(sorted({r["source"] for r in recs}))))
        for n in nodes:
            r = firms[n]
            firm_refs.append((fid, r["source"], r["key"], r["name"], None, None))
            for sch, v in (r.get("ids") or {}).items():
                firm_refs.append((fid, r["source"], r["key"], r["name"], sch, str(v)))
    del firms

    # ---- outcomes --------------------------------------------------------
    outcome_rows = []
    per_company: dict[str, list[dict]] = defaultdict(list)
    for s in sources:
        for r in read_staging(s, "outcome"):
            cid = company_id.get(_node(s, r["company_key"]))
            if not cid:
                continue
            o = {"status": r["status"], "basis": r["basis"], "as_of": r["as_of"],
                 "date": r.get("date"), "source": s, "detail": r.get("detail"),
                 "url": r.get("url")}
            per_company[cid].append(o)
            outcome_rows.append((cid, s, o["status"], o["basis"], o["as_of"], o["date"],
                                 o["detail"], o["url"]))
    status_rows = []
    for cid, outs in per_company.items():
        best = resolve_status(outs)
        rep = resolve_status([o for o in outs if o["basis"] == "reported"])
        status_rows.append((cid, best["status"], best["basis"], best["as_of"], best.get("date"),
                            best["source"], rep["status"] if rep else None))

    # ---- funds -----------------------------------------------------------
    fund_rows = []
    for s in sources:
        for r in read_staging(s, "fund"):
            fid = firm_id.get(_node(s, r["firm_key"])) if r.get("firm_key") else None
            fund_rows.append(("u_" + hashlib.sha1(_node(s, r["key"]).encode()).hexdigest()[:12],
                              fid, r["name"], r.get("vintage"), r.get("size_usd"),
                              r.get("fund_type"), s, s))

    # ---- write -----------------------------------------------------------
    tmp = db_path.with_suffix(".sqlite.tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.execute("PRAGMA temp_store = MEMORY")  # index sorts in memory: no second copy on disk
    db.execute("PRAGMA journal_mode = OFF")   # a fresh file, replaced only when complete
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO company VALUES (?,?,?,?,?,?,?,?,?)", company_rows)
    db.executemany("INSERT INTO company_ref VALUES (?,?,?,?,?)", company_refs)
    db.executemany("INSERT INTO firm VALUES (?,?,?,?,?,?,?,?,?)", firm_rows)
    db.executemany("INSERT INTO firm_ref VALUES (?,?,?,?,?,?)", firm_refs)
    db.executemany("INSERT INTO investment VALUES (?,?,?,?,?,?,?,?,?)", investments)
    db.executemany("INSERT INTO outcome VALUES (?,?,?,?,?,?,?,?)", outcome_rows)
    db.executemany("INSERT INTO company_status VALUES (?,?,?,?,?,?,?)", status_rows)
    db.executemany("INSERT OR IGNORE INTO fund VALUES (?,?,?,?,?,?,?,?)", fund_rows)
    for s in sources:
        counts = json.loads((ROOT / "data" / "staging" / s / "_counts.json").read_text()) \
            if (ROOT / "data" / "staging" / s / "_counts.json").exists() else {}
        m = metas.get(s, {})
        db.execute("INSERT INTO source VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (s, m.get("name", s), m.get("url"), m.get("license"), m.get("as_of"),
                    counts.get("firm", 0), counts.get("company", 0),
                    counts.get("investment", 0), counts.get("outcome", 0),
                    counts.get("fund", 0)))
    db.executescript(INDEXES)
    db.execute("INSERT INTO meta VALUES ('built_at', ?)", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),))
    db.commit()
    db.close()
    tmp.replace(db_path)

    stats.update({"sources": len(sources), "firms": len(firm_rows), "companies": len(company_rows),
                  "investments": len(investments), "outcomes": len(outcome_rows),
                  "funds": len(fund_rows), "seconds": round(time.time() - t0)})
    return dict(stats)
