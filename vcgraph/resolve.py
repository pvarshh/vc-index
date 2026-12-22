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
import os
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from . import firstseen
from .classify import classify
from .connectors import all_connectors
from .normalize import brands_agree, display_name, domain, firm_stem, firm_strict_key, iso3, name_key
from .records import NOT_REDISTRIBUTED, ROOT, read_staging, staged_sources

DB_PATH = ROOT / "data" / "vcgraph.sqlite"
ALIASES_PATH = ROOT / "data" / "curated" / "firm_aliases.json"
DISTINCT_PATH = ROOT / "data" / "curated" / "firm_distinct.json"
TYPES_PATH = ROOT / "data" / "curated" / "firm_types.json"

# Higher wins when sources disagree on a company's or firm's attributes.
SOURCE_PRIORITY = {"curated": 100, "crunchbase2015": 80, "yc": 75, "wikidata": 60, "websites": 1, "dns_liveness": 1}
DEFAULT_PRIORITY = 50

STRONG_IDS = ("wikidata", "crunchbase", "domain", "sec_cik", "sec_crd", "lei",
              "yc", "uk_companies_house", "permid")
TERMINAL = ("ipo", "acquired", "closed")
MIN_NAME_KEY = 4
MIN_SHORT_NAME = 2   # shorter names ('CRV', '8VC') merge only when written the same
FOUNDED_GAP = 5      # founding years this far apart, under different names: a reused domain


# --- privacy: evidence text quoted from company websites ------------------------

from .privacy import scrub  # noqa: E402  (re-exported: resolve.scrub)


def strip_userinfo(url: str | None) -> str | None:
    """'https://oana@motiveforce.ai' -> 'https://motiveforce.ai': a filed website
    that is really an email address."""
    if not url:
        return url
    return re.sub(r"^((?:[a-z][a-z0-9+.-]*://)?)[^/@\s]+@(?=[^/@\s]+\.[^/@\s]+)", r"\1", url.strip(), flags=re.I)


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


def _home(r: dict) -> str | None:
    c = r.get("country")
    return None if c in _OFFSHORE else c


def _firm_domain(r: dict) -> str | None:
    """A firm record's own domain; none for a social or hosting page ('open.spotify.com')."""
    return domain((r.get("ids") or {}).get("domain")) or domain(strip_userinfo(r.get("website")))


_SLD = frozenset("co com org net ac gov edu or ne go gob".split())


def _site_name(dom: str | None) -> str | None:
    """A domain without its public suffix: one firm's regional sites
    ('healthcap.se', 'healthcap.eu', 'healthcap.ch') are one site name."""
    if not dom:
        return None
    parts = dom.lower().split(".")
    if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in _SLD:
        parts = parts[:-1]
    return parts[-2] if len(parts) > 1 else parts[0]


_INVESTOR_WORDS = re.compile(r"capital|venture|partner|equity|fund|management|managers|advis[eo]r"
                             r"|invest|angels|holdings|asset|\bvc\b")


def _corporate(r: dict) -> bool:
    """A corporation's own record (Crunchbase 2013's company entries, Wikidata's
    businesses), not its venture arm's: other sources type the arm itself
    corporate_vc ('GV', 'M12'). Crunchbase also files many investment firms as
    companies ('Steel Pier Capital', 'Elliott Management'): a name with an
    investor's word in it is not a corporation's. Nor is a Wikidata business
    with assets under management (BlackRock, The Carlyle Group, Schroders)."""
    src = r.get("source")
    if not ((src == "crunchbase2013" and str(r.get("key", "")).startswith("c:"))
            or (src == "wikidata" and r.get("type_hint") == "corporate_vc" and not r.get("aum_usd"))):
        return False
    return not _INVESTOR_WORDS.search((r.get("name") or "").lower())


def firm_names(r: dict) -> list[str]:
    """A firm record's name and the other names its source knows it by (an SEC fund
    family's members: 'Redpoint Omega' is also 'Redpoint Ventures IV'). An alias of
    one word ('Nexus', 'Titan', 'Kindred') is left out: firms merge on these names,
    and a bare word names many firms."""
    aliases = [a for a in r.get("aliases") or [] if len(firm_strict_key(a).split()) >= 2]
    return [n for n in [r.get("name"), *aliases] if n]


@functools.lru_cache(maxsize=1)
def _distinct() -> tuple[list[tuple[str, ...]], dict[str, dict[str, str]]]:
    """The hand-checked list of firms that must stay apart (firm_distinct.json):
    their names as key words, longest first, and each source's bare names."""
    if not DISTINCT_PATH.exists():
        return [], {}
    raw = json.loads(DISTINCT_PATH.read_text())
    names = {tuple(firm_strict_key(n).split()) for group in raw.get("apart", []) for n in group}
    return sorted(names, key=len, reverse=True), raw.get("source_names", {})


def _regional(fclusters: dict[str, list[str]], firms: dict[str, dict],
              firm_id: dict[str, str]) -> tuple[dict[str, dict[str, str]], dict[str, tuple[int, int | None]]]:
    """(global brand's firm id -> {company country: its regional fund's firm id},
    regional fund's firm id -> (the year it began taking the brand's deals, the
    year it stopped or None)), from firm_distinct.json's 'regional',
    'regional_since' and 'regional_until' lists, for the firms the graph has."""
    if not DISTINCT_PATH.exists():
        return {}, {}
    conf = json.loads(DISTINCT_PATH.read_text())
    raw = conf.get("regional", {})
    size: dict[str, int] = {}
    by_name: dict[str, str] = {}
    for nodes in fclusters.values():
        fid = firm_id[nodes[0]]
        for n in nodes:
            k = name_key(firms[n].get("name") or "")
            if k and len(nodes) > size.get(k, 0):
                size[k], by_name[k] = len(nodes), fid
    out: dict[str, dict[str, str]] = {}
    for brand, places in raw.items():
        if not (b := by_name.get(name_key(brand))):
            continue
        for country, fund in places.items():
            if (f := by_name.get(name_key(fund))) and f != b:
                out.setdefault(b, {})[country] = f
    since, until = conf.get("regional_since", {}), conf.get("regional_until", {})
    years = {by_name[name_key(f)]: (since.get(f, 0), until.get(f)) for f in {*since, *until}
             if name_key(f) in by_name}
    return out, years


def _in_years(year: str, span: tuple[int, int | None]) -> bool:
    """A deal's year within a regional fund's years: an undated deal counts only
    for a fund that still takes the brand's deals."""
    since, until = span
    if not year.isdigit():
        return until is None
    return since <= int(year) and (until is None or int(year) < until)


def distinct_tag(name: str | None) -> tuple[str, ...] | None:
    """Which of the firms that must stay apart a name is: the longest listed name
    it starts with ('Matrix Partners India Management' -> Matrix Partners India)."""
    words = tuple(firm_strict_key(name or "").split())
    return next((t for t in _distinct()[0] if words[:len(t)] == t), None)


class Clusters:
    """Each current firm cluster's home countries and domains, and whether it holds
    a corporation's own record, kept up to date as clusters join: merge rules judge
    whole clusters, so a record that says little (no country, no site) can't bridge
    two firms that say a lot."""

    def __init__(self, uf: UnionFind, firms: dict[str, dict]):
        self.uf = uf
        self.c: dict[str, set] = defaultdict(set)
        self.d: dict[str, set] = defaultdict(set)
        self.s: dict[str, set] = defaultdict(set)
        self.corp: set[str] = set()
        self.tag: dict[str, set] = defaultdict(set)
        for n, r in firms.items():
            root = uf.find(n)
            if t := distinct_tag(r.get("name")):
                self.tag[root].add(t)
            if h := _home(r):
                self.c[root].add(h)
            if dm := _firm_domain(r):
                self.d[root].add(dm)
                self.s[root].add(_site_name(dm))
            if _corporate(r):
                self.corp.add(root)

    def attrs(self, n: str) -> tuple[set, set]:
        root = self.uf.find(n)
        return self.c.get(root, set()), self.d.get(root, set())

    def corporate(self, n: str) -> bool:
        return self.uf.find(n) in self.corp

    def join(self, a: str, b: str) -> bool:
        ra, rb = self.uf.find(a), self.uf.find(b)
        if ra == rb:
            return False
        ta, tb = self.tag.get(ra), self.tag.get(rb)
        if ta and tb and ta != tb:
            return False  # listed as different firms (firm_distinct.json)
        self.uf.union(ra, rb)
        r = self.uf.find(ra)
        o = rb if r == ra else ra
        if o in self.tag:
            self.tag[r] |= self.tag.pop(o)
        if o in self.c:
            self.c[r] |= self.c.pop(o)
        if o in self.d:
            self.d[r] |= self.d.pop(o)
            self.s[r] |= self.s.pop(o)
        if o in self.corp:
            self.corp.discard(o)
            self.corp.add(r)
        return True

    def clash(self, a: str, b: str) -> bool:
        """Known home countries, or known site names, that share nothing (one firm's
        regional sites, 'healthcap.se' and 'healthcap.ch', share a site name)."""
        ca, _ = self.attrs(a)
        cb, _ = self.attrs(b)
        sa, sb = self.s.get(self.uf.find(a), set()), self.s.get(self.uf.find(b), set())
        return bool((ca and cb and not ca & cb) or (sa and sb and not sa & sb))


def _groups(items: list, fits, root) -> list[list]:
    """Items into groups whose members all fit one another. An item already in a
    group's cluster joins it; one that fits several groups joins none (it could be
    either firm) and stays on its own."""
    comps: list[list] = []
    for x in items:
        same = [cp for cp in comps if any(root(x) == root(y) for y in cp)]
        if same:
            same[0].append(x)
            continue
        hit = [cp for cp in comps if all(fits(x, y) for y in cp)]
        if len(hit) == 1:
            hit[0].append(x)
        else:
            comps.append([x])
    return comps


def _link_stems(uf: UnionFind, firms: dict[str, dict], portfolio: dict[str, set[str]] | None = None,
                cl: Clusters | None = None) -> int:
    """Merge firm records whose names differ only in legal, role and brand words
    ("Gaingels Ventures LLC", "Gaingels Management LLC", "Gaingels"), where nothing
    says they are different firms:
    - brand words: a record joins a group only if its brand words agree with every
      member's ("Signal Ventures" never joins "Signal Capital", and "Delta Partners"
      can't bridge "Delta Capital" and "Delta Ventures");
    - countries and domains: what the two clusters know must agree (fund domiciles
      don't count), and a record that fits two groups joins neither;
    - a record with no brand word joins only when the others agree on one firm;
    - a corporation's own record never joins its venture arm ("Intel" is not Intel
      Capital, nor "Google" Google Capital, though they share a portfolio);
    - a stem made of ordinary words ("Delta", "Asset", "Healthcare") is too common
      for any of that: there, names must match apart from legal and management
      words ("Notion Capital LLC" and "Notion Capital", not "Notion Ventures");
    - and wherever the rules above leave two records of one stem apart, they still
      merge when their brand words and countries agree and their portfolios share
      SHARED_TO_MERGE or more companies ("Blast" and "Blast.club")."""
    cl = cl or Clusters(uf, firms)
    words = _dictionary()
    groups: dict[str, list[tuple[str, frozenset, str]]] = defaultdict(list)
    common = {}
    for n, r in firms.items():
        seen = set()
        for name in firm_names(r):
            stem, brand, core, role = firm_stem(name)
            if len(stem) < MIN_STEM or (stem, brand) in seen:
                continue
            seen.add((stem, brand))
            groups[stem].append((n, brand, name))
            common[stem] = common.get(stem, True) and (words is None or all(w in words or w in _GENERIC for w in core))
    links = 0

    def join(a: str, b: str) -> None:
        nonlocal links
        if cl.join(a, b):
            links += 1

    def fits(x, y) -> bool:
        return brands_agree(x[1], y[1]) and not cl.clash(x[0], y[0]) \
            and cl.corporate(x[0]) == cl.corporate(y[0])

    def co_invest(x, y) -> bool:
        # A shared portfolio outweighs differing sites (a firm moves to a new
        # domain), but not differing countries; and a corporation and its
        # venture arm co-invest, so not for them ("Google", "Google Capital").
        if not brands_agree(x[1], y[1]) or cl.corporate(x[0]) != cl.corporate(y[0]):
            return False
        ca, _ = cl.attrs(x[0])
        cb, _ = cl.attrs(y[0])
        return not (ca and cb and not ca & cb)

    def info(x) -> int:
        c, d = cl.attrs(x[0])
        return -(bool(c) + bool(d))  # records that say more go first

    root = lambda x: uf.find(x[0])
    for stem, g in groups.items():
        if len(g) < 2 or len({name_key(name) for *_, name in g}) > 8:
            continue  # one name, or a stem so common it names many firms
        if portfolio:
            for i, x in enumerate(g):
                px = portfolio.get(x[0])
                if not px or len(px) < SHARED_TO_MERGE:
                    continue
                for y in g[i + 1:]:
                    py = portfolio.get(y[0])
                    if py and co_invest(x, y) and len(px & py) >= SHARED_TO_MERGE:
                        join(x[0], y[0])
        if common[stem]:
            by_key: dict[str, list] = defaultdict(list)
            for x in g:
                by_key[firm_strict_key(x[2])].append(x)
            for members in by_key.values():
                for cp in _groups(sorted(members, key=info), fits, root):
                    for y in cp[1:]:
                        join(cp[0][0], y[0])
            continue
        comps = _groups(sorted((x for x in g if x[1]), key=info), fits, root)
        for cp in comps:
            for y in cp[1:]:
                join(cp[0][0], y[0])
        if len(comps) > 1:
            continue  # bare names could belong to either firm
        bare = [x for x in g if not x[1]]
        anchor = comps[0] if comps else bare[:1]
        for x in sorted(bare, key=info):
            if x is anchor[0] or uf.find(x[0]) == uf.find(anchor[0][0]):
                continue
            if comps and cl.corporate(x[0]) != cl.corporate(anchor[0][0]):
                continue  # the corporation beside its venture arm ("Intel", "Intel Capital")
            if all(not cl.clash(x[0], y[0]) for y in anchor):
                join(anchor[0][0], x[0])
                anchor.append(x)
    return links


def _link_advisers(uf: UnionFind, firms: dict[str, dict], cl: Clusters | None = None) -> int:
    """A registered adviser's legal name is often the firm's brand plus its role
    ('Accel Management Co. L.L.C', 'Sequoia Capital Operations, LLC'), and its
    filed website a social page, so nothing else joins it to the firm. Join each
    adviser record (one with a CRD number) to the firm whose own name is the brand
    alone, when exactly one firm has that name and the two clusters' home countries
    and domains don't disagree."""
    cl = cl or Clusters(uf, firms)
    brand: dict[str, set[str]] = defaultdict(set)
    for n, r in firms.items():
        if not (r.get("ids") or {}).get("sec_crd"):
            for name in firm_names(r):
                brand[firm_strict_key(name)].add(n)
    links = 0
    for n, r in firms.items():
        if not (r.get("ids") or {}).get("sec_crd"):
            continue
        keys = {firm_strict_key(name) for name in firm_names(r)}
        keys = {k for k in keys if len(k.replace(" ", "")) >= MIN_STEM}
        targets = {uf.find(t) for k in keys for t in brand.get(k, ())} - {uf.find(n)}
        if len(targets) != 1:
            continue
        t = targets.pop()
        if cl.clash(n, t):
            continue
        if cl.join(t, n):
            links += 1
    return links


def _homonyms(nodes: list[str], firms: dict[str, dict],
              portfolio: dict[str, set[str]] | None = None, cl: Clusters | None = None) -> list[list[str]]:
    """Split firms sharing a name into the different firms it names: clusters whose
    countries and websites both differ are two firms ('Quest Ventures' of Phoenix,
    qvsw.com, and of Singapore, questventures.com). One differing alone is often
    the same firm recorded two ways, so that still merges, and so do records that
    share portfolio companies (Gobi Partners moved from Shanghai to Kuala Lumpur).
    A cluster that could be either of two firms goes to the one it agrees with
    (same country or site); if it agrees with neither or both, it joins neither."""
    if cl is None:
        uf = UnionFind()
        cl = Clusters(uf, {n: firms[n] for n in nodes})
    units: dict[str, list[str]] = {}
    for n in nodes:
        units.setdefault(cl.uf.find(n), []).append(n)

    def info(root: str) -> int:
        c, d = cl.attrs(root)
        return -(bool(c) + bool(d))

    def place(root: str, groups: list[list]) -> tuple[list | None, bool]:
        """The one group this cluster belongs to, else None and whether that is
        because it fits several equally."""
        c, d = cl.attrs(root)
        fit = [g for g in groups if not (c and d and g[1] and g[2] and not c & g[1] and not d & g[2])]
        if len(fit) > 1 and (informed := [g for g in fit if g[1] or g[2]]):
            fit = informed  # a group that knows nothing is no rival firm
        if len(fit) > 1:
            score = lambda g: bool(c & g[1]) + bool(d & g[2])
            best = max(score(g) for g in fit)
            fit = [g for g in fit if score(g) == best] if best else fit
        return (fit[0], False) if len(fit) == 1 else (None, len(fit) > 1)

    def add(g: list, root: str) -> None:
        c, d = cl.attrs(root)
        g[0].extend(units[root])
        g[1] |= c
        g[2] |= d

    groups: list[list] = []  # [nodes, countries, domains, torn between groups]
    for root in sorted(units, key=info):
        g, torn = place(root, groups)
        if g is None:
            g = [[], set(), set(), torn]
            groups.append(g)
        add(g, root)
    if portfolio and len(groups) > 1:
        held = [set().union(*(portfolio.get(n, set()) for n in g[0])) for g in groups]
        i = 0
        while i < len(groups):
            j = i + 1
            while j < len(groups):
                # a cluster torn between two firms must not bridge them
                if not groups[i][3] and not groups[j][3] and len(held[i] & held[j]) >= SHARED_TO_MERGE:
                    o = groups.pop(j)
                    groups[i][0] += o[0]
                    groups[i][1] |= o[1]
                    groups[i][2] |= o[2]
                    held[i] |= held.pop(j)
                    j = i + 1
                else:
                    j += 1
            i += 1
        # a cluster left out because it fit two groups may fit one now
        for g in [g for g in groups if g[3] and len(g[0]) == len(units[cl.uf.find(g[0][0])])]:
            rest = [h for h in groups if h is not g]
            if (h := place(cl.uf.find(g[0][0]), rest)[0]) is not None:
                h[0] += g[0]
                h[1] |= g[1]
                h[2] |= g[2]
                groups.remove(g)
    return [g[0] for g in groups]


def _one_word(name: str, key: str, words: set[str] | None) -> bool:
    """A single ordinary word, which many unrelated companies are called."""
    return len(re.findall(r"[a-z0-9]+", name.lower())) < 2 and (words is None or key in words)


Span = tuple[str | None, str | None]  # (first sign of the company, its first exit or closure)


def company_eras(sources: list[str], companies: dict[str, dict],
                 active: dict[str, set[str]] | None = None) -> dict[str, Span]:
    """Record -> when its company first shows (founding year, or its earliest
    dated early round: grants and later rounds also go to public companies) and
    when it ended (its earliest dated, reported exit or closure), from the
    staged records. `active`, when given, gets the years of each record's dated
    rounds, grants and events of any kind."""
    began: dict[str, str] = {n: f"{r['founded']:04d}" for n, r in companies.items()
                             if isinstance(r.get("founded"), int) and r["founded"] > 0}
    ended: dict[str, str] = {}
    for s in sources:
        for r in read_staging(s, "investment"):
            d = r.get("date") or ""
            if not d[:4].isdigit() or (r.get("round_key") or "").startswith("listed:"):
                continue
            n = _node(s, r["company_key"])
            if active is not None and n in companies:
                active.setdefault(n, set()).add(d[:4])
            if r.get("round_type") in EARLY_ROUNDS | {"series_a"} and n in companies and d < began.get(n, "9999"):
                began[n] = d
        for o in read_staging(s, "outcome"):
            # an event's own date: a snapshot's ("closed" by Crunchbase's 2015
            # export) says only that it had happened by then
            w = o.get("date") or ""
            if active is not None and w[:4].isdigit() and (n := _node(s, o["company_key"])) in companies:
                active.setdefault(n, set()).add(w[:4])
            if o.get("status") in TERMINAL and o.get("basis") == "reported":
                n = _node(s, o["company_key"])
                if w[:4].isdigit() and n in companies and w < ended.get(n, "9999"):
                    ended[n] = w
    return {n: (began.get(n), ended.get(n)) for n in began.keys() | ended.keys()}


def _spans(uf: UnionFind, eras: dict[str, Span]) -> dict[str, Span]:
    out: dict[str, Span] = {}
    for n, sp in eras.items():
        r = uf.find(n)
        out[r] = _join_span(out.get(r), sp)
    return out


def _join_span(a: Span | None, b: Span | None) -> Span:
    if not a or not b:
        return a or b or (None, None)
    return (min(filter(None, (a[0], b[0])), default=None), min(filter(None, (a[1], b[1])), default=None))


def _apart(a: Span | None, b: Span | None) -> bool:
    """Two eras: one company had exited or closed over a year before the other's
    first round or founding (Branch Media, bought by Facebook in 2014, and Branch
    Insurance, founded 2017, whose site branch.com now forwards to)."""
    for (_, e1), (b2, _) in ((a or (None, None), b or (None, None)), (b or (None, None), a or (None, None))):
        if e1 and b2 and int(e1[:4]) < int(b2[:4]) - 1:
            return True
    return False


# top-level domains anyone could register only from 2005 or later (.app, .space,
# .inc), and country domains sold as generic ones (.io, .co, .ai)
_OLD_TLD = {"com", "net", "org", "edu", "gov", "mil", "int", "us", "biz", "info", "aero", "coop", "museum", "name", "pro"}
_GENERIC_CC = {"io", "co", "ai", "me", "tv", "ly", "fm", "gg", "so", "to", "sh", "cc", "ws", "la", "vc", "sx"}
_LATE_SITES_BEFORE = 2005
# sources whose record is a company's own, dated in its time (the others date a
# record only by a founding year they give)
_DATING = {"wikidata", "sbir", "sec_form_d", "sec_tickers", "sec_adv"}


def _not_its_site(listing: str, nodes: list[str], companies: dict[str, dict]) -> bool:
    """Whether a listing can't be the company of a cluster by the sites it has: each
    on a top-level domain opened to the public after the listing (alteonenergy.co
    is not Alteon's, listed in 1991; a Wikidata item may name a company's later
    site, as BancFirst's bancfirst.bank), or each on another country's domain when
    no record dates the cluster near the listed company's founding
    (insigniafinancial.com.au, only a firm page knows it, is not the Insignia
    Financial listed in New York in 1993). A record with the listing's ticker is
    the company whatever its site (Grande Group's); a foreign issuer's listing (an
    ADR: MetroGAS of Buenos Aires) expects a site abroad, unless a record places
    the company in another country than its sites."""
    me = companies[listing]
    ipo = int(listing.split("\x1f", 1)[-1][:4])
    others = [companies[m] for m in nodes if companies[m]["source"] != "ritter_ipo"]
    ticker = (me.get("ids") or {}).get("ticker")
    if ticker and any((r.get("ids") or {}).get("ticker") == ticker for r in others):
        return False
    tlds = {r["domain"].lower().rstrip(".").rsplit(".", 1)[-1] for r in others if r.get("domain")}
    if not tlds:
        return False
    late = all(t in _GENERIC_CC or len(t) > 2 and t not in _OLD_TLD for t in tlds)
    if late and ipo < _LATE_SITES_BEFORE and not any(r["source"] == "wikidata" for r in others):
        return True
    if not all(len(t) == 2 and t not in _GENERIC_CC and t != "us" for t in tlds):
        return False
    where = {iso3(t) for t in tlds}
    if me.get("adr") and not any(r.get("country") and r["country"] not in where for r in others):
        return False
    founded = me.get("founded") if isinstance(me.get("founded"), int) and me["founded"] > 1800 else None

    def dates(r: dict) -> bool:
        if r["source"] in _DATING:
            return True
        f = r.get("founded")
        return isinstance(f, int) and f > 1800 and (not founded or abs(f - founded) <= 2)
    return not any(dates(r) for r in others)


def _link_name_only(uf: UnionFind, companies: dict[str, dict], eras: dict[str, Span] | None = None) -> int:
    """Name alone, for distinctive names: joins a firm's portfolio-page record (a
    domain, no country) with a dataset's record of the same company that has no
    domain ('Acopia Networks', acquired, in Crunchbase). Only when exactly one
    record cluster with that name has a domain (one only Wikidata gives doesn't
    count), and no two clusters' known countries are disjoint. A cluster from
    another era than the one with the domain stays out (`_apart`)."""
    words = _dictionary()
    spans = _spans(uf, eras or {})
    # a domain only Wikidata gives (contacts.com for 1-800 Contacts, towerjazz.com
    # for Tower Semiconductor) is no rival: the item is the same notable company
    has_domain = {uf.find(n) for n, r in companies.items() if r.get("domain") and r["source"] != "wikidata"}
    wd_domain = {uf.find(n) for n, r in companies.items() if r.get("domain") and r["source"] == "wikidata"}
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
    members: dict[str, list[str]] | None = None
    for k, m in groups.items():
        roots = {uf.find(n) for _, n in m}
        if len(roots) < 2 or len(roots & has_domain) != 1:
            continue
        # clusters whose known countries never overlap are different companies;
        # one cluster may carry two (WalkMe: USA in Crunchbase, ISR in Wikidata)
        by_root: dict[str, set[str]] = defaultdict(set)
        for _, n in m:
            if c := companies[n].get("country"):
                by_root[uf.find(n)].add(c)
        sets = [v for v in by_root.values() if v]
        if any(not (x & y) for i, x in enumerate(sets) for y in sets[i + 1:]):
            continue
        anchor = (roots & has_domain).pop()
        m = [(s, n) for s, n in m if not _apart(spans.get(uf.find(n)), spans.get(anchor))]
        if any(s == "ritter_ipo" for s, _ in m):  # a listing, by its year
            if members is None:
                members = defaultdict(list)
                for x in companies:
                    members[uf.find(x)].append(x)
            m = [(s, n) for s, n in m if s != "ritter_ipo" or not n.split("\x1f", 1)[-1][:4].isdigit()
                 or not _not_its_site(n, members[anchor], companies)]
        # an item with a site of its own joins only where a country says it is the
        # same company: Civitas the French association (civitas-international.org)
        # is not playcivitas.io's game studio
        m = [(s, n) for s, n in m if uf.find(n) not in wd_domain - has_domain
             or by_root.get(uf.find(n), set()) & by_root.get(anchor, set())]
        if len({uf.find(n) for _, n in m}) >= 2:
            keep[k] = m
    return _link_unambiguous(uf, keep)


_DOMAINISH = re.compile(r"[\w-]+(\.[\w-]+)*\.[a-z]{2,}", re.I)


def _link_moved(uf: UnionFind, companies: dict[str, dict], eras: dict[str, Span] | None = None,
                stats: Counter | None = None) -> int:
    """A site that forwards to another domain is the same company when the
    record holding that domain has the same name: notion.so -> notion.com,
    airnbnb.com -> airbnb.com, lyft.me -> lyft.com. A forward to a different
    name (a sale, a rename), or to a record holding other names too, decides
    nothing here, nor does one to a company of another era: a dead company's
    domain bought by a namesake (`_apart`). A site on a subdomain of another
    record's domain is the same: bj.ganji.com is Ganji's, insights.onavo.com
    Onavo's."""
    spans = _spans(uf, eras or {})
    by_domain: dict[str, set[str]] = defaultdict(set)
    for n, r in companies.items():
        if d := (r.get("domain") or (r.get("ids") or {}).get("domain")):
            by_domain[d.lower()].add(n)
    names: dict[str, set[str]] = defaultdict(set)
    founded: dict[str, set[int]] = defaultdict(set)
    places: dict[str, set[str]] = defaultdict(set)
    for n, r in companies.items():
        nm = r.get("name") or ""
        if nm and not _DOMAINISH.fullmatch(nm.strip()) and len(k := name_key(nm)) >= 3:
            names[uf.find(n)].add(k)
        if isinstance(r.get("founded"), int) and r["founded"] > 1900:
            founded[uf.find(n)].add(r["founded"])
        if r.get("country"):
            places[uf.find(n)].add(r["country"])
    serial = Counter((r.get("moved_to") or r.get("forwards_to") or "").lower() for r in companies.values()
                     if r.get("moved_to") or r.get("forwards_to"))
    renames = 0
    links = 0
    for n, r in companies.items():
        # a forward to a site that doesn't name the company is a sale or a rename:
        # only a rename (below) joins it
        to = (r.get("moved_to") or r.get("forwards_to") or "").lower()
        if not to:
            d = (r.get("domain") or "").lower()
            to = d.split(".", 1)[1] if d.count(".") >= 2 else ""
            if to not in by_domain:
                continue
        a = uf.find(n)
        targets = {uf.find(t) for t in by_domain.get(to, ())}
        if len(targets) != 1:
            continue
        b = targets.pop()
        na, nb = names.get(a, set()), names.get(b, set())
        if a == b or not na or not nb:
            continue
        # every name on one side is on the other: a record that already mixes in
        # a namesake (zoom.com, once ZOOM Technologies) joins nothing. Another name
        # founded the same year, in the same country, is the company renamed
        # (appboy.com to Braze, urbanclap.com to Urban Company), unless the target
        # takes in other companies' sites too (a buyer)
        fa, fb = founded.get(a, set()), founded.get(b, set())
        renamed = (len(fa) == 1 and fa == fb and serial[to] < 3 and (r.get("moved_to") or r.get("forwards_to"))
                   and not (places.get(a) and places.get(b) and not places[a] & places[b]))
        # a site that doesn't name the company is as often its buyer's founded the
        # same year (Truebil's spinny.com, ConvertMedia's taboola.com): there the
        # names must share their start too (UrbanClap, Urban Company; Freshdesk,
        # Freshworks)
        if renamed and not r.get("moved_to"):
            renamed = any(len(os.path.commonprefix([x, y])) >= 5 for x in na for y in nb)
        same = na <= nb or nb <= na
        if not (renamed or same and not r.get("forwards_to")):
            continue
        if _apart(spans.get(a), spans.get(b)):
            continue
        uf.union(a, b)
        root = uf.find(a)
        names[root] = names.pop(a, set()) | names.pop(b, set())
        founded[root] = founded.pop(a, set()) | founded.pop(b, set())
        places[root] = places.pop(a, set()) | places.pop(b, set())
        spans[root] = _join_span(spans.pop(a, None), spans.pop(b, None))
        links += 1
        renames += not same
    if stats is not None:
        stats["company_links_renamed"] = renames
    return links


_LISTING_TAIL = re.compile(r"[\s,]*\(?\b(?:holdings?|group|inc|corp(?:oration)?|co|ltd|limited|plc|n\.?v|s\.?a|"
                           r"cayman)\b\.?\)?\s*$", re.I)


def _listing_name(name: str) -> str:
    """A listed company's name without what the listing entity adds ('Klarna
    Group', 'Netshoes (Cayman)')."""
    prev = None
    while prev != name:
        prev, name = name, _LISTING_TAIL.sub("", name).strip()
    return name


# what a listing's name may lose and still name the company: a legal form or a
# holding entity's word, not "& Company" (HBO & Company was not HBO) or "Group"
# (REV Group is not Rev, ISS Group not ISS A/S)
_LEGAL_FORM = {"inc", "corp", "corporation", "co", "ltd", "limited", "llc", "plc", "nv", "n", "v", "sa", "s", "a",
               "ag", "the", "holding", "holdings", "cayman", "bv", "b", "gmbh", "ab", "as", "asa", "oy", "oyj",
               "spa", "srl", "sarl", "sas", "kk", "pty", "pte", "lp", "llp", "se", "ltda", "bhd", "sdn"}
# words that say what a company does, not which one it is: a grantee named only
# with them ('Open Solutions' of Edmond, 'Integrated Software' of Palm Bay) is no
# listed company of that name
_TRADE_WORDS = {"health", "healthcare", "tech", "digital", "global", "international", "medical", "energy",
                "software", "solutions", "integrated", "technologies", "technology", "systems", "science",
                           "sciences", "state", "of", "the", "and", "art", "open", "applied", "advanced", "general",
                           "national", "data", "computer", "computers", "research", "products", "industries",
                           "services", "engineering", "associates", "laboratories", "labs", "group", "network",
                           "networks", "communications", "electronics", "instruments", "devices", "materials",
                           "automotive", "design", "development", "management", "resources", "information"}


def _trade_name(name: str) -> bool:
    toks = [t for t in re.findall(r"[a-z0-9]+", name.lower()) if t not in _LEGAL_FORM]
    return bool(toks) and all(t in _TRADE_WORDS or t.isdigit() for t in toks)


_PAGE_ONLY_BEFORE = 2005  # a cluster only firm pages know takes no listing from before this year
_PAGE_SOURCES = {"portfolios", "websites", "dns_liveness"}


def _link_listed(uf: UnionFind, companies: dict[str, dict], backed: set[str],
                 eras: dict[str, Span] | None = None, active: dict[str, set[str]] | None = None) -> int:
    """A venture-backed US listing (Ritter's: a name, often a ticker, a founding
    year, no site, no country) joins the record cluster of that name: the only
    one, or the only one with a site of its own when the others place nowhere
    else (Uxin's IPO and xin.com's Uxin, Firefly Aerospace's). Never a company of
    another era (`_apart`: StubHub, bought by eBay in 2007, is not the StubHub
    Holdings listed in 2025), by one ordinary word unless the cluster has a site
    (Slack's, not Apogee's) or a coined spelling (PathoGenesis) or the same founding
    year (Interleaf's 1981), by trade words alone ('Automotive Industries') unless
    founded the same year, or by a short key the name lost more than its legal
    form to reach. A cluster only firm pages know (a name and a site) takes no
    listing from before 2005: the pages are recent, and their Inference is
    inference.ai, not the Inference listed in 1995. A grantee (an SBIR record: a name and a city, no start, no
    site) joins only by a name that says more than its trade, and only when a
    grant of its falls from two years before the listed company's founding to
    twelve after its listing: a 1989 company's IPO is no grantee's of 1986. Any
    grant, not the first: old awards carry stray years (Genaissance, founded in
    1992, has one dated 1985)."""
    words = _dictionary()
    spans = _spans(uf, eras or {})
    seen: dict[str, set[str]] = defaultdict(set)  # cluster -> years it was active
    for n, ys in (active or {}).items():
        seen[uf.find(n)] |= ys
    has_domain = {uf.find(n) for n, r in companies.items() if r.get("domain") and r["source"] != "wikidata"}
    by_key: dict[str, set[str]] = defaultdict(set)
    members: dict[str, list[str]] = defaultdict(list)
    for n, r in companies.items():
        members[uf.find(n)].append(n)
        if n not in backed and (k := name_key(r.get("name") or "")):
            by_key[k].add(n)
    listed: dict[str, set[str]] = defaultdict(set)  # cluster -> years its listings name
    for n in backed:
        if n in companies and (y := n.split("\x1f", 1)[-1][:4]).isdigit():
            listed[uf.find(n)].add(y)
    links = 0
    for n in sorted(backed):
        r = companies.get(n)
        if not r:
            continue
        me = uf.find(n)
        name = r.get("name") or ""
        ipo = n.split("\x1f", 1)[-1][:4]
        if not ipo.isdigit():
            continue
        founded = r["founded"] if isinstance(r.get("founded"), int) and r["founded"] > 1800 else None
        rest = "".join(t for t in re.findall(r"[a-z0-9]+", name.lower()) if t not in _LEGAL_FORM)
        for k in dict.fromkeys([name_key(name), name_key(_listing_name(name))]):
            if len(k) < 3 or k not in by_key or len(k) < 6 and k != rest:
                continue
            roots = {uf.find(m) for m in by_key[k]} - {me}
            if not roots:
                continue
            if len(roots) > 1:
                sited = roots & has_domain
                countries = {frozenset({companies[m].get("country") for m in by_key[k] if uf.find(m) == root} - {None})
                             for root in roots}
                if len(sited) != 1 or len(countries - {frozenset()}) > 1:
                    break  # a name several companies share
                roots = sited
            anchor = next(iter(roots))
            began = (spans.get(anchor) or (None, None))[0]
            # a short name must have a start we know, before the listing (CBT's
            # 1995 IPO is not an SBIR grantee's of 2010), and no company lists twice
            # years apart
            short = len(k) < 6 and not (began and began[:4] <= ipo)
            twice = any(abs(int(y) - int(ipo)) > 1 for y in listed.get(anchor, ()))
            plain = _one_word(name, k, words) and anchor not in has_domain and not (
                re.search(r"[a-z][A-Z]", name) or founded and began and began[:4] == f"{founded:04d}")
            grantee = not began and anchor not in has_domain and all(
                companies[m]["source"] == "sbir" for m in by_key[k] if uf.find(m) == anchor)
            lo, hi = (founded or int(ipo) - 15) - 2, int(ipo) + 12
            unplaced = grantee and (_trade_name(name) or not any(
                y.isdigit() and lo <= int(y) <= hi for y in seen.get(anchor, ())))
            # a firm's page names Inference (inference.ai), not the Inference listed in 1995
            paged = not began and int(ipo) < _PAGE_ONLY_BEFORE and all(
                companies[m]["source"] in _PAGE_SOURCES for m in members.get(anchor, ()))
            # 'Automotive Industries' of 1961 is not Israel's of 1966
            trade = _trade_name(name) and not (founded and began and abs(int(began[:4]) - founded) <= 1)
            # the listing shows the company was there that year at least
            mine = spans.get(me) or (None, None)
            mine = (mine[0] or n.split("\x1f", 1)[-1][:10], mine[1])
            if not (short or twice or plain or unplaced or trade or paged or _apart(mine, spans.get(anchor))
                    or _not_its_site(n, members.get(anchor, []), companies)):
                uf.union(me, anchor)
                root = uf.find(me)
                spans[root] = _join_span(spans.pop(me, None), spans.pop(anchor, None))
                listed[root] = listed.pop(anchor, set()) | listed.pop(me, set()) | {ipo}
                if anchor in has_domain or me in has_domain:
                    has_domain.add(root)
                seen[root] = seen.pop(anchor, set()) | seen.pop(me, set())
                members[root] = members.pop(anchor, []) + members.pop(me, [])
                links += 1
            break
    return links


def _names_domain(name: str | None, d: str) -> bool:
    """A record's name agrees with its domain's label: 'Dealer Dot Com' with
    dealer.com, 'Notion' with notion.so; 'Krux' with salesforce.com doesn't."""
    nk = name_key(name or "")
    label = re.sub(r"[^a-z0-9]", "", d.split(".")[0].lower())
    label = re.sub(r"^(get|try|use|go|join|hello|the)(?=[a-z0-9]{3})", "", label)
    return bool(nk and label) and (nk in label or label in nk or nk[:4] == label[:4])


_BUYER = re.compile(r"acquired by:?\s+([^,.;()]{2,40}?)(?=,|\.|;|\(| in \d| for | is |$)|\bM&A:\s*([^,;()]{2,40})", re.I)


def page_buyers(sources: set[str]) -> dict[str, str]:
    """Firm page record -> the buyer its page names ("Acquired by Salesforce",
    "M&A: Blackberry")."""
    out: dict[str, str] = {}
    for s in sources:
        for o in read_staging(s, "outcome"):
            if o.get("status") == "acquired" and (m := _BUYER.search(o.get("detail") or "")):
                out[_node(s, o["company_key"])] = (m.group(1) or m.group(2)).strip()
    return out


def borrowed_domains(companies: dict[str, dict], buyers: dict[str, str]) -> int:
    """A firm page's record whose link now lands on its buyer's site carries the
    buyer's domain (Accel's Krux on salesforce.com, Khosla's Cylance on
    blackberry.com, GV's Cognosys on cohere.com): when the page names a buyer the
    domain fits and the record's own name doesn't, the record keeps its name and
    gives up the domain. Returns how many records did."""
    out = 0
    for n, buyer in buyers.items():
        r = companies.get(n)
        d = r and r.get("domain")
        if d and _names_domain(buyer, d) and not _names_domain(r.get("name"), d):
            ids = {k: v for k, v in (r.get("ids") or {}).items() if k != "domain"}
            companies[n] = {**r, "domain": None, "ids": ids}
            out += 1
    return out


def _priority(source: str) -> int:
    return SOURCE_PRIORITY.get(source, DEFAULT_PRIORITY)


def _stable_id(prefix: str, nodes: list[str]) -> str:
    """ID from the highest-priority member, for a cluster the last build didn't have."""
    best = min(nodes, key=lambda n: (-_priority(n.split("\x1f", 1)[0]), n))
    return prefix + hashlib.sha1(best.encode()).hexdigest()[:12]


def _previous_ids(db_path: Path) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """The last build's record -> id maps (firms, companies) and its redirects, so a
    cluster keeps its id when a new source record joins it."""
    if not db_path.exists():
        return {}, {}, {}
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}, {}, {}
    try:
        firms = {_node(s, k): i for i, s, k in db.execute(
            "SELECT firm_id, source, key FROM firm_ref WHERE scheme IS NULL")}
        cos = {_node(s, k): i for i, s, k in db.execute(
            "SELECT company_id, source, key FROM company_ref WHERE scheme IS NULL")}
        try:
            redirects = dict(db.execute("SELECT old_id, new_id FROM id_redirect"))
        except sqlite3.Error:
            redirects = {}
        return firms, cos, redirects
    except sqlite3.Error:
        return {}, {}, {}
    finally:
        db.close()


def assign_ids(prefix: str, clusters: dict[str, list[str]], prev: dict[str, str],
               prev_redirects: dict[str, str] | None = None) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """An id for each cluster (root -> id): the last build's id that most of its
    records had, unless a cluster holding more of those records claims it; else a
    new one from its highest-priority record. Returns the ids and redirects from
    every retired id (this build's and earlier ones) to where its records went."""
    claims = []
    for root, nodes in clusters.items():
        for old, k in Counter(prev[n] for n in nodes if n in prev).items():
            if old.startswith(prefix):
                claims.append((-k, old, root))
    claims.sort()
    ids: dict[str, str] = {}
    taken: set[str] = set()
    for _, old, root in claims:
        if root not in ids and old not in taken:
            ids[root] = old
            taken.add(old)
    for root, nodes in clusters.items():
        if root in ids:
            continue
        ranked = sorted(nodes, key=lambda n: (-_priority(n.split("\x1f", 1)[0]), n))
        new = _stable_id(prefix, nodes)
        for n in ranked[1:]:
            if new not in taken:
                break
            new = prefix + hashlib.sha1(n.encode()).hexdigest()[:12]
        if new in taken:  # every member's hash is in use: salt the best one
            new = prefix + hashlib.sha1((ranked[0] + "\x1e").encode()).hexdigest()[:12]
        ids[root] = new
        taken.add(new)
    landed: dict[str, Counter] = defaultdict(Counter)
    for root, nodes in clusters.items():
        for n in nodes:
            if n in prev:
                landed[prev[n]][ids[root]] += 1
    moved = {old: c.most_common(1)[0][0] for old, c in landed.items() if old not in taken}
    for old, to in (prev_redirects or {}).items():
        if old.startswith(prefix) and old not in taken and old not in moved:
            to = to if to in taken else moved.get(to)
            if to:
                moved[old] = to
    return ids, sorted(moved.items())


def _merge_attrs(recs: list[dict], fields: tuple[str, ...]) -> dict:
    out: dict[str, Any] = {}
    for r in sorted(recs, key=lambda r: -_priority(r["source"])):
        for f in fields:
            if out.get(f) in (None, "") and r.get(f) not in (None, ""):
                out[f] = r[f]
    return out


def _reused_domain(members: list[tuple[str, str]], companies: dict[str, dict],
                   dom: str = "") -> list[list[tuple[str, str]]]:
    """A domain passes to a new company when the old one is gone ('current.com':
    Current TV, founded 2005, then the fintech Current, 2015), and an acquired
    company's records point at its buyer's ('ibm.com': BuildForge). Records whose
    founding years lie FOUNDED_GAP or more apart, under names that differ, are
    different companies. A record with no founding year goes with the era whose
    name it has (a record named for the domain, with the domain's namesake), else
    with the domain's namesake, else with the newest era."""
    years = {n: companies[n].get("founded") for _, n in members}
    ys = sorted({y for y in years.values() if isinstance(y, int)})
    if len(ys) < 2 or ys[-1] - ys[0] < FOUNDED_GAP:
        return [members]
    eras = [[ys[0]]]
    for y in ys[1:]:
        if y - eras[-1][-1] >= FOUNDED_GAP:
            eras.append([y])
        else:
            eras[-1].append(y)
    era_of = {y: i for i, e in enumerate(eras) for y in e}
    names: list[set[str]] = [set() for _ in eras]
    for _, n in members:
        if isinstance(years[n], int):
            names[era_of[years[n]]].add(name_key(companies[n].get("name") or ""))
    if any(names[i] & names[j] for i in range(len(eras)) for j in range(i + 1, len(eras))):
        return [members]  # one company whose sources disagree on its founding year
    label = name_key(_site_name(dom) or "")
    namesake = [i for i, ns in enumerate(names) if label and label in ns]
    out: list[list] = [[] for _ in eras]
    for src, n in members:
        if isinstance(years[n], int):
            out[era_of[years[n]]].append((src, n))
            continue
        name = (companies[n].get("name") or "").strip().lower()
        k = label if dom and name == dom.lower() else name_key(name)
        hit = [i for i, ns in enumerate(names) if k in ns]
        if len(hit) != 1:
            hit = namesake if len(namesake) == 1 else [len(eras) - 1]
        out[hit[0]].append((src, n))
    return [p for p in out if p]


def _open(recs: list[dict]) -> list[dict]:
    """The records of sources whose terms let us pass their data on."""
    return [r for r in recs if r["source"] not in NOT_REDISTRIBUTED]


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
-- What may leave this machine: each entity as the sources outside NOT_REDISTRIBUTED
-- describe it, where that differs from the row above (release_copy and the export use these).
CREATE TABLE firm_open (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT, country TEXT, city TEXT,
                        website TEXT, founded INT, aum_usd REAL, sources TEXT);
CREATE TABLE company_open (id TEXT PRIMARY KEY, name TEXT NOT NULL, domain TEXT, country TEXT,
                           city TEXT, category TEXT, founded INT, funding_total_usd REAL, sources TEXT);
CREATE TABLE status_open (company_id TEXT PRIMARY KEY, status TEXT, basis TEXT, as_of TEXT,
                          date TEXT, source TEXT, reported_status TEXT);
CREATE TABLE release_drop (kind TEXT, id TEXT, PRIMARY KEY (kind, id));
-- ids an earlier build used, and the id their records carry now
CREATE TABLE id_redirect (old_id TEXT PRIMARY KEY, new_id TEXT);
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


@functools.cache
def _listings() -> frozenset[str]:
    """Sources that read a firm's own portfolio listing, which keeps companies after they die."""
    try:
        return frozenset(firstseen.tracked_sources())
    except Exception:  # noqa: BLE001 - a partial checkout: the generic crawl at least
        return frozenset({"portfolios"})


def _when(o: dict) -> str | None:
    """When a terminal event happened: its date, or for a snapshot (Crunchbase's
    exports) the snapshot's date, by which it had happened. None: undated."""
    return o.get("date") or (o.get("as_of") if (o.get("source") or "").startswith("crunchbase") else None)


def _redirect(o: dict) -> bool:
    return (o.get("detail") or "").startswith("website check: redirects")


def _year_before(d: str) -> str:
    return f"{int(d[:4]) - 1:04d}{d[4:]}"


# records that show money moved, not that the company still runs: a lender's
# drawdown or a secondary sale can follow a shutdown
NOT_LIFE = frozenset({"debt", "post_ipo_debt", "secondary", "non_equity_assistance"})
ACQUISITION_SLACK = 6   # months after an acquisition in which a dated round may still be its own
LIFE_AFTER_ACQUISITION = 2  # dated rounds after that which show the company stayed its own


class Life(str):
    """The latest date a company was certainly alive (compares as that date);
    `dated` holds every such (date, source); `early` the first early-stage round.
    """
    dated: tuple[tuple[str, str], ...] = ()
    early: str | None = None


# rounds a company raises before it goes public or is sold, never after
EARLY_ROUNDS = frozenset({"pre_seed", "seed", "angel", "accelerator"})


def sign_of_life(investments: list[tuple], outcomes: list[dict]) -> Life | None:
    """When a company was certainly alive, from dated public records: an equity
    round or grant (not a firm's listing, a loan or a secondary sale), and a Form
    D a year before it was filed (a filing can follow a shutdown by months).
    Investments are (source, date, round_key[, round_type]). A unicorn list is no
    evidence: it carried Greensill four years after its collapse."""
    dated: set[tuple[str, str]] = set()
    early: list[str] = []
    for src, date, rkey, *rest in investments:
        rtype = rest[0] if rest else None
        if not date or len(date) < 7 or src == "curated" or (rkey or "").startswith("listed:") \
                or (rtype or "") in NOT_LIFE:
            continue
        dated.add((_year_before(date) if src == "sec_form_d" else date, src))
        # fliar joins namesakes' seed rounds by name; a firm's own page labels its
        # stake by its fund ("seed" for a16z's 2022 stake in CCP Games), save for
        # an accelerator's batch
        if rtype in EARLY_ROUNDS and src != "fliar" and (src not in _listings() or rtype == "accelerator"):
            early.append(date)
    for o in outcomes:
        if o["status"] == "operating" and o["basis"] == "reported" and o.get("as_of") \
                and o.get("source") == "sec_form_d":
            dated.add((_year_before(o["as_of"]), "sec_form_d"))
        elif o.get("source") == "sec_tickers" and o.get("as_of"):
            dated.add((o["as_of"], "sec_tickers"))  # trading on an exchange that day
    if not dated:
        return None
    life = Life(max(d for d, _ in dated))
    life.dated = tuple(sorted(dated))
    life.early = min(early) if early else None
    return life


def _end(d: str) -> str:
    """The last day a partial date can mean: '2022' -> '2022-12-31'."""
    return d + "-12-31" if len(d) == 4 else d + "-31" if len(d) == 7 else d


def _months_after(d: str, n: int) -> str:
    y, m = int(d[:4]), int(d[5:7]) + n
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}{d[7:]}"


def superseded(o: dict, outs: list[dict], life: str | None) -> bool:
    """A reported closure or acquisition that later records show didn't end the
    company: a closure it outlived (an equity round or filing after the end of
    the period its date names), or an acquisition followed by an IPO, a place on
    a unicorn list (which drops companies when they're bought), or two rounds
    more than six months on (an announced deal that fell through, a stake
    recorded as a purchase, a spin-out) from a source that also recorded the
    company before it: rounds that only start years later are a namesake's."""
    w = _when(o) or (o.get("as_of") if o["status"] == "closed" else None)
    if not w and o["status"] == "acquired" and "(no start date)" in (o.get("detail") or ""):
        # Wikidata's owner with no date: a unicorn list or an exchange carries the
        # company as its own today (The Boring Company "owned by" SpaceX)
        return any(x.get("source") == "cbinsights_unicorns" and x["status"] == "operating"
                   or x.get("source") == "sec_tickers" for x in outs)
    if not w and o["status"] == "acquired" and o.get("detail") == "Exited":
        # a firm's undated "Exited" may mean it sold its stake (Balderton's Zopa):
        # the unicorn list still carried the company within two years of the
        # page, or it trades under its own SEC number (Graphcore left the list
        # in 2022, two years before SoftBank bought it)
        since = _months_after((o.get("as_of") or "")[:7] or "0000-01", -24)
        return any(x.get("source") == "cbinsights_unicorns" and x["status"] == "operating"
                   and (x.get("as_of") or "") >= since or x.get("source") == "sec_tickers" for x in outs)
    if not w or o["basis"] != "reported" or len(w) < 4:
        return False
    end = _end(w)
    if o["status"] == "closed":
        return bool(life) and life > end
    if o["status"] != "acquired":
        return False
    lim = _months_after(end, ACQUISITION_SLACK)
    dated = getattr(life, "dated", ())
    before = {src for d, src in dated if d <= end}
    later = {d[:7] for d, src in dated if d > lim and src in before}
    if len(later) >= LIFE_AFTER_ACQUISITION:
        return True
    if any(x["status"] == "ipo" and x["basis"] == "reported" and (_when(x) or "") > end for x in outs):
        return True
    # on a unicorn list, or trading under its own SEC number, well after the deal
    return any((x.get("source") == "cbinsights_unicorns" and x["status"] == "operating"
                or x.get("source") == "sec_tickers") and (x.get("as_of") or "") > lim for x in outs)


_PRICE = re.compile(r"\bfor ([\d,]+(?:\.\d+)?) USD\b")
_VALUED = re.compile(r"valued \$([\d.]+)([BM])")


def before_start(o: dict, life: str | None) -> bool:
    """An IPO or sale dated more than a year before the company's first seed,
    angel or accelerator round: no company raises one after its exit, so the
    exit is a namesake's that a shared name brought in (a 1983 IPO on a 2023 Y
    Combinator company)."""
    early = getattr(life, "early", None)
    d = o.get("date") or ""
    return bool(o["status"] in ("ipo", "acquired") and early and d[:4].isdigit()
                and int(early[:4]) > int(d[:4]) + 1)


def unconfirmed_stake(o: dict, outs: list[dict]) -> bool:
    """A fliar acquisition of a unicorn that no other source records and whose
    price, if fliar gives one, is under half the company's listed valuation.
    fliar files minority stakes and namesakes' deals as acquisitions: an audit of
    27 unicorns it called acquired found 17 wrong (Revolut: NVIDIA's stake;
    Rapido: $236M of a $1B+ company)."""
    if o.get("source") != "fliar" or o["status"] != "acquired":
        return False
    values = [float(m.group(1)) * (1e9 if m.group(2) == "B" else 1e6)
              for x in outs if x.get("source") == "cbinsights_unicorns"
              if (m := _VALUED.search(x.get("detail") or ""))]
    if not values and not any(x.get("source") == "cbinsights_unicorns" for x in outs):
        return False
    if any(x["status"] == "acquired" and x.get("source") != "fliar" for x in outs):
        return False
    price = _PRICE.search(o.get("detail") or "")
    return not (price and values and float(price.group(1).replace(",", "")) >= max(values) / 2)


# a merger with a blank-check company: how the company listed, not a sale
_SPAC = re.compile(r"^merger by [^()]*(?:\bacquisition\b|hedosophia|\bmerger (?:[ivx]+ corp|corp(?:oration)?\.? (?:[ivx]+|\d)\b)|"
                   r"\b(?:ii|iii|iv|v|vi|\d)\s+holdings\b|\b(?:ii|iii|iv|vi)\b(?:\s+(?:corp|inc|ltd)\.?)?\s*(?:for|\())"
                   r"|special purpose acquisition|\bspac\b", re.I)


def spac_pending(o: dict, outs: list[dict]) -> bool:
    """A blank-check merger announced within 9 months of the record and not yet
    seen completed: still pending (Mobilewalla's), and it may be called off. An
    older one fliar never updated mostly closed (Nuvation Bio, DocGo, Allurion,
    Terra Innovatum), though some were called off (RealWear's, Linqto's). A
    listing any source records completes it."""
    d = o.get("detail") or ""
    when, as_of = o.get("date") or "", (o.get("as_of") or "")[:7]
    return (o["status"] == "acquired" and "(announced)" in d and bool(_SPAC.search(d))
            and len(when) >= 7 and len(as_of) == 7 and when[:7] >= _months_after(as_of, -9)
            and not any(x["status"] == "ipo" or x["status"] == "acquired" and _SPAC.search(x.get("detail") or "")
                        and "(announced)" not in (x.get("detail") or "") for x in outs))


def _first_exit(dated: list[dict], terminal: list[dict]) -> dict:
    """The earliest dated terminal event, read with what the dates can't say.
    - A year-only date shares its year with a full one: "2013" is no earlier
      than "2013-07-18", so there an exit outranks a closure.
    - A SPAC merger is the company's listing.
    - A listing no source dates came before a closure (a company doesn't list
      after it shuts down: 23andMe), before a merger (ChargePoint's with
      Switchback), and before a sale only fliar records, which files stake
      purchases in listed companies as acquisitions (SpiceJet).
    - A closure Crunchbase's export gives no date of its own loses to any sale
      or listing a source records.
    - A closure that is a product's discontinuation followed a sale no source
      dates (Musical.ly, bought by ByteDance, its app retired a year later).
    - A deal fliar only saw announced, with a reported closure after it and no
      other source recording the sale, never completed (Builder.ai)."""
    first = min(dated, key=lambda o: (_when(o), TERMINAL.index(o["status"])))
    w = _when(first)
    for o in sorted(dated, key=lambda o: (TERMINAL.index(o["status"]), _when(o))):
        wo = _when(o)
        if TERMINAL.index(o["status"]) < TERMINAL.index(first["status"]) and (wo.startswith(w) or w.startswith(wo)):
            first, w = o, wo
            break
    detail = first.get("detail") or ""
    if first["status"] == "acquired" and _SPAC.search(detail):
        return {**first, "status": "ipo"}
    undated = [o for o in terminal if not _when(o)]
    listed = [o for o in undated if o["status"] == "ipo"]
    # a sale only fliar dates: an undated label elsewhere ("acquired" on a firm's
    # page) doesn't say when, so it can't place the sale before the listing (Afterpay)
    fliar_only = first["status"] == "acquired" and first.get("source") == "fliar" and not any(
        o["status"] == "acquired" and o.get("source") != "fliar" and _when(o) for o in terminal)
    if listed and (first["status"] == "closed" or detail.startswith("merger by") or fliar_only):
        return min(listed, key=lambda o: o.get("as_of") or "")
    # a closure Crunchbase's export marks with no date of its own says only that
    # its record read "closed" then: any sale or listing a source records beats
    # it (Divshot, bought by Google; Kinduct, by Movella in 2020)
    if first["status"] == "closed" and not first.get("date") and (first.get("source") or "").startswith("crunchbase"):
        exits = [o for o in terminal if o["status"] in ("ipo", "acquired")]
        if exits:
            return min(exits, key=lambda o: (_when(o) or "9999", TERMINAL.index(o["status"])))
    sold = [o for o in undated if o["status"] == "acquired"]
    if first["status"] == "closed" and "discontinued (P2669)" in detail and sold:
        return min(sold, key=lambda o: o.get("as_of") or "")
    if first["status"] == "acquired" and first.get("source") == "fliar" and "(announced)" in detail \
            and not any(o["status"] == "acquired" and o.get("source") != "fliar" for o in terminal):
        later = [o for o in dated if o["status"] == "closed" and _when(o) > w]
        if later:
            return min(later, key=_when)
    return first


_SEEN_SINCE = str(int(time.strftime("%Y")) - 5)  # the oldest year that still shows a company running


def resolve_status(outs: list[dict], alive_after: str | None = None,
                   listings: frozenset[str] | set[str] | None = None) -> dict | None:
    """Pick one status for a company from all its outcome records.
    - A closure or acquisition that later records refute is set aside (see
      `superseded`; `alive_after` comes from sign_of_life), as is a unicorn's
      acquisition only fliar records (`unconfirmed_stake`), and an exit dated
      before the company's first seed round (`before_start`).
    - Reported terminal events (ipo, acquired, closed) win. Dated events go by
      date, earliest first (see `_first_exit` for what the dates can't say); a
      dated event outranks an undated one; among undated ones an exit outranks a
      closure notice (a site that says "we have shut down" after an acquisition).
    - Otherwise a presumed death (our website check, the DNS check) stands unless
      a live site on any of its domains, or later evidence that isn't a firm's own
      listing, says otherwise. A redirect is no verdict either way.
    - Operating only on evidence from the last five years (a record read then, or
      a dated round); older, no status."""
    # a merger with a SPAC announced lately is no exit yet, but the company was running then
    pending = [{**o, "status": "operating", "as_of": o.get("date") or o["as_of"]} for o in outs if spac_pending(o, outs)]
    outs = [o for o in outs if not (o["status"] in ("closed", "acquired") and superseded(o, outs, alive_after))
            and not unconfirmed_stake(o, outs) and not before_start(o, alive_after)
            and not spac_pending(o, outs)] + pending
    if not outs:
        return None
    terminal = [o for o in outs if o["status"] in TERMINAL and o["basis"] == "reported"]
    if terminal:
        dated = [o for o in terminal if _when(o)]
        if dated:
            return _first_exit(dated, terminal)
        return min(terminal, key=lambda o: (TERMINAL.index(o["status"]), o.get("as_of") or ""))
    listings = _listings() if listings is None else listings
    operating = [o for o in outs if o["status"] == "operating"]
    traded = [o for o in operating if o.get("source") == "sec_tickers"]
    if traded:
        return max(traded, key=lambda o: o["as_of"])  # trading today, whatever its old domain says
    site_live = any(o.get("source") == "websites" and not _redirect(o) for o in operating)
    inferred = [o for o in outs if o["basis"] == "inferred" and o["status"] != "operating"]
    if inferred and not site_live:
        # a site forwarding to its buyer says more than another domain gone dead
        inf = max(inferred, key=lambda o: (o["status"] == "acquired", o["as_of"]))
        latest_op = max((o["as_of"] for o in operating
                         if o.get("source") not in listings and o.get("source") != "websites"), default="")
        if inf["as_of"] >= latest_op:
            return inf
    if operating:
        last = max(operating, key=lambda o: o["as_of"])
        # a company last seen running in a decade-old snapshot is unknown now: in a
        # hand-checked sample, 12 of 15 that only Crunchbase 2013/2015 called
        # operating had been sold or had gone
        return last if max(last["as_of"] or "", alive_after or "")[:4] >= _SEEN_SINCE else None
    return max(outs, key=lambda o: o["as_of"])


_GENERIC_TAILS = {"systems", "software", "health", "energy", "media", "group", "games", "network",
                  "networks", "solutions", "technologies", "technology", "therapeutics", "sciences",
                  "robotics", "security", "capital", "partners", "studios", "digital", "mobile", "pharma",
                  "medical", "foods", "learning", "analytics", "biosciences", "bio", "labs", "works"}


# listed buyers on hosts the matcher leaves out, so no record of ours has their
# domain: Looker's site forwards to cloud.google.com, Chomp's to apple.com
_SHARED_HOST_BUYERS = {"google.com", "apple.com"}


def forwards(fwd: list[tuple[str, str, str, str]], dom_cids: dict[str, set[str]],
             co: dict[str, tuple[str, int | None]], rounds: dict[str, list[tuple[str, str | None]]],
             firm_doms: dict[str, set[str]], outs: dict[str, list[dict]]) -> dict[str, dict]:
    """Companies whose website now forwards to another company's site: bought by
    it (looker.com to Google Cloud, prelert.com to Elastic, cloudpassage.com to
    Fidelis). fwd: (company id, its domain, the domain it forwards to, date
    checked); co: company id -> (name, founded); rounds: company id -> [(firm id,
    date)]; firm_doms: firm id -> its site's domains.

    The buyer must be listed, older than the company, or the forwarding target
    of three or more companies (a serial buyer): a new name is often a younger
    record or one founded the same year (Kudi became Nomba, Mint Labs QMENTA).
    Not a sale: a site of its own still live on another domain; a target that is
    one of its own investors (a studio's site); a target that only began after
    the company's last round, or that raised from the same firms after the
    company began (its new name: Learnerator became Albert, Sunshine Dazzle); a
    name that shares its start or end with the target's (Fuelpanda, FleetPanda);
    a unicorn list that still carries the company. A forward to a domain no
    record of ours names says nothing either way, except Google's and Apple's,
    which the matcher leaves out as shared hosts."""
    from .connectors.websites import _related
    found: dict[str, dict] = {}
    serial = Counter(to for _, _, to, _ in {(c, "", t, "") for c, _, t, _ in fwd})
    listed = {cid for cid, os_ in outs.items()
              if any(o["status"] == "ipo" and o["basis"] == "reported" or o.get("source") == "sec_tickers"
                     for o in os_)}
    for cid, d, to, checked in sorted(fwd):
        if cid in found:
            continue
        cands = sorted(dom_cids.get(to, set()) - {cid})
        big = to in _SHARED_HOST_BUYERS
        mine = outs.get(cid, [])
        if not (cands or big) or any(o.get("source") == "websites" and o["status"] == "operating" and not _redirect(o)
                            or o.get("source") == "cbinsights_unicorns" and o["status"] == "operating"
                            for o in mine):
            continue
        name, founded = co.get(cid, (None, None))
        label = to.split(".")[0]
        # a new home under a longer or shorter form of the name (Floreotech, floreovr.com)
        nk, lk = name_key(name or ""), name_key(label)
        tail = os.path.commonprefix([nk[::-1], lk[::-1]])[::-1]
        if _related(d, name, to) or len(os.path.commonprefix([nk, lk])) >= 5 \
                or len(tail) >= 5 and tail not in _GENERIC_TAILS:
            continue
        backers = {f for f, _ in rounds.get(cid, ())}
        if any(to in firm_doms.get(f, ()) for f in backers):
            continue
        years = [int(dt[:4]) for _, dt in rounds.get(cid, ()) if dt and dt[:4].isdigit()]
        began = founded or (min(years) if years else None)
        last = max(years + ([founded] if founded else []), default=None)
        renamed = False
        known = big or serial[to] >= 3 or any(t in listed for t in cands)
        older = any((tf := co.get(t, (None, None))[1]) and began and tf < began - (0 if founded else 1)
                    for t in cands)
        if not (known or older):
            continue
        for t in cands:
            t_founded = co.get(t, (None, None))[1]
            if t_founded and last and t_founded > last and not known:
                renamed = True  # a serial or listed buyer can be younger (Redwire, 2020)
            if t_founded and founded and t_founded == founded and t not in listed:
                renamed = True  # the same founding year: one company (Drillinginfo, Enverus)
            for f, dt in rounds.get(t, ()):
                if f not in backers:
                    continue
                if dt and dt[:4].isdigit():
                    renamed |= not began or int(dt[:4]) >= began
                else:  # undated: an older company's backer from before this one began
                    renamed |= not t_founded or not began or t_founded >= began
        if renamed:
            continue
        # the domain only: a buyer's name in the graph may come from a source we
        # don't pass on
        found[cid] = {"status": "acquired", "basis": "inferred", "as_of": checked, "date": None,
                      "source": "websites", "url": f"https://{d}/",
                      "detail": f"website check: {d} forwards to {to}, another company's site"}
    return found


def _status_row(cid: str, outs: list[dict], alive: str | None) -> tuple:
    best = resolve_status(outs, alive)
    if best is None:
        return (cid, None, None, None, None, None, None)
    rep = resolve_status([o for o in outs if o["basis"] == "reported"], alive)
    return (cid, best["status"], best["basis"], best["as_of"], best.get("date"),
            best["source"], rep["status"] if rep else None)


def _short_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower())


def link_firms(firms: dict[str, dict], portfolio: dict[str, set[str]],
               aliases: dict[str, str] | None = None, stats: Counter | None = None) -> UnionFind:
    """Every firm-merging rule in order: shared ids, then names (with homonyms kept
    apart), registered advisers, name stems."""
    stats = stats if stats is not None else Counter()
    aliases = aliases or {}
    fuf = UnionFind()
    for n in firms:
        fuf.find(n)
    for scheme in STRONG_IDS:
        groups: dict[str, list] = defaultdict(list)
        for n, r in firms.items():
            v = (r.get("ids") or {}).get(scheme)
            if scheme == "domain" and v:
                v = _firm_domain(r)  # not a shared social page
            if v:
                groups[str(v).lower()].append((r["source"], n))
        for v, members in groups.items():
            tags = Counter(t for _, m in members if (t := distinct_tag(firms[m].get("name"))))
            if len(tags) > 1:  # a listed firm's id on another's record: the fewer are wrong
                keep = tags.most_common(1)[0][0]
                groups[v] = [(src, m) for src, m in members if distinct_tag(firms[m].get("name")) in (None, keep)]
        stats[f"firm_links_{scheme}"] = _link_unambiguous(fuf, groups)
    cl = Clusters(fuf, firms)
    # Firms merge on name alone, within and across sources. A short name ('CRV',
    # '8VC') merges only with the same letters, legal words and all.
    by_name: dict[Any, list[str]] = defaultdict(list)
    for n, r in firms.items():
        keys = set()
        for name in firm_names(r):
            k = name_key(name)
            k = aliases.get(k, k)
            if len(k) >= MIN_NAME_KEY:
                keys.add(k)
            elif len(raw := _short_key(name)) >= MIN_SHORT_NAME:
                keys.add(("short", raw))
        for k in keys:
            by_name[k].append(n)
    for nodes in by_name.values():
        if len(nodes) < 2:
            continue
        groups = _homonyms(nodes, firms, portfolio, cl)
        for group in groups:
            for other in group[1:]:
                if cl.join(group[0], other):
                    stats["firm_links_name"] += 1
        stats["firm_homonyms_kept_apart"] += len(groups) - 1
    stats["firm_links_adviser"] = _link_advisers(fuf, firms, cl)
    stats["firm_links_stem"] = _link_stems(fuf, firms, portfolio, cl)
    return fuf


_STATE_TAIL = re.compile(r"/\s*[A-Za-z]{2,3}/?\s*$")


def _city(c: str | None) -> str:
    """'New York City' and 'New York', 'Saint Louis' and 'St. Louis', 'Montréal,
    Québec' and 'Montreal' alike."""
    c = re.split(r"[,/]", unicodedata.normalize("NFKD", c or ""))[0]
    c = re.sub(r"[^a-z ]", "", c.lower())
    c = re.sub(r"\s+city$", "", re.sub(r"\bsaint\b", "st", c).strip())
    return c.replace(" ", "")


def _same_era(uf: UnionFind, members: list[tuple[str, str]], companies: dict[str, dict],
              has_domain: set[str]) -> list[tuple[str, str]]:
    """A name's records, less a cluster every one of whose dated places (founding
    year, city) is over ten years and a city away from every one of the sited
    cluster's: Visio of Seattle (1989), bought by Microsoft, is not Austin's Visio
    lender of 2011. With no site to go by, two such clusters make the name
    ambiguous. A Form D's or the unicorn list's year decides nothing: a filer's is
    its incorporation, often a new holding company's."""
    places: dict[str, set[tuple[int, str]]] = defaultdict(set)
    for s, n in members:
        f, c = companies[n].get("founded"), _city(companies[n].get("city"))
        if isinstance(f, int) and f > 1800 and c and s not in ("sec_form_d", "cbinsights_unicorns"):
            places[uf.find(n)].add((f, c))

    def apart(a: str, b: str) -> bool:
        return bool(places.get(a) and places.get(b)) and all(
            abs(f1 - f2) > 10 and c1 != c2 for f1, c1 in places[a] for f2, c2 in places[b])
    roots = list(dict.fromkeys(uf.find(n) for _, n in members))
    sited = [r for r in roots if r in has_domain]
    if len(sited) == 1:
        return [(s, n) for s, n in members if not apart(uf.find(n), sited[0])]
    if any(apart(x, y) for i, x in enumerate(roots) for y in roots[i + 1:]):
        return []
    return members


def _plain_filer(members: list[tuple[str, str]], companies: dict[str, dict]) -> list[tuple[str, str]]:
    """One source's several records under one name are ambiguous, except an SEC
    filer that reincorporated: 'MedicaMetrix, Inc.' and 'MedicaMetrix, Inc/DE'.
    There the plain name stands for the company."""
    by_source: dict[str, list[str]] = defaultdict(list)
    for src, n in members:
        by_source[src].append(n)
    out = []
    for src, nodes in by_source.items():
        if len(nodes) > 1:
            plain = [n for n in nodes if not _STATE_TAIL.search(companies[n].get("name") or "")]
            if len(plain) == 1:
                nodes = plain
        out += [(src, n) for n in nodes]
    return out


def link_companies(companies: dict[str, dict], stats: Counter | None = None,
                   eras: dict[str, Span] | None = None, backed: set[str] | None = None,
                   active: dict[str, set[str]] | None = None) -> UnionFind:
    """Every company-merging rule in order: shared ids (a domain passed on to a new
    company excepted), then name and country, then name alone."""
    stats = stats if stats is not None else Counter()
    cuf = UnionFind()
    for n in companies:
        cuf.find(n)
    for scheme in STRONG_IDS:
        groups: dict[Any, list] = defaultdict(list)
        for n, r in companies.items():
            v = (r.get("ids") or {}).get(scheme)
            if scheme == "domain" and not v:
                v = r.get("domain")
            if v:
                groups[str(v).lower()].append((r["source"], n))
        if scheme == "domain":
            split: dict[Any, list] = {}
            for v, members in groups.items():
                parts = _reused_domain(members, companies, v) if len(members) > 1 else [members]
                stats["company_domains_reused"] += len(parts) > 1
                for i, part in enumerate(parts):
                    split[(v, i)] = part
            groups = split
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
                key += (_city(r.get("city")),)
            groups[key].append((r["source"], n))
    # Two different domained companies sharing a name make the name ambiguous.
    groups = {k: _same_era(cuf, _plain_filer(m, companies), companies, has_domain)
              for k, m in groups.items() if len({cuf.find(n) for _, n in m if cuf.find(n) in has_domain}) <= 1}
    stats["company_links_name"] = _link_unambiguous(cuf, groups)
    stats["company_links_name_only"] = _link_name_only(cuf, companies, eras)
    stats["company_links_moved"] = _link_moved(cuf, companies, eras, stats)
    stats["company_links_listed"] = _link_listed(cuf, companies, backed or set(), eras, active)

    return cuf


_HOST = re.compile(r"[a-z0-9.-]+")


def _clean_domains(r: dict) -> dict:
    """A record whose source wrote its domain as found (" flettexchange.com",
    "airsage.com%20"), with the domain normalized."""
    d, ids = r.get("domain"), r.get("ids") or {}
    bad_id = isinstance(ids.get("domain"), str) and not _HOST.fullmatch(ids["domain"])
    if (isinstance(d, str) and not _HOST.fullmatch(d)) or bad_id:
        r = {**r}
        if isinstance(d, str) and not _HOST.fullmatch(d):
            r["domain"] = domain(d)
        if bad_id:
            r["ids"] = {**ids, "domain": domain(ids["domain"])}
            if not r["ids"]["domain"]:
                del r["ids"]["domain"]
    return r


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
    prev_firm, prev_company, prev_redirects = _previous_ids(db_path)

    # ---- companies -------------------------------------------------------
    companies: dict[str, dict] = {}
    for s in sources:
        for r in read_staging(s, "company"):
            companies[_node(s, r["key"])] = _clean_domains(r)
    stats: Counter = Counter()
    stats["company_domains_borrowed"] = borrowed_domains(
        companies, page_buyers(firstseen.tracked_sources() & set(sources)))
    # venture-backed US listings, which join their company by name alone
    backed = set()
    for o in read_staging("ritter_ipo", "outcome") if "ritter_ipo" in sources else ():
        n = _node("ritter_ipo", o["company_key"])
        if re.match(r"U\.S\. IPO; (?:VC|growth-capital)-backed", o.get("detail") or ""):
            backed.add(n)
        if "; ADR;" in (o.get("detail") or "") and n in companies:
            companies[n] = {**companies[n], "adr": True}  # a foreign issuer's depositary shares
    active: dict[str, set[str]] = {}
    eras = company_eras(sources, companies, active)
    cuf = link_companies(companies, stats, eras, backed, active)
    clusters: dict[str, list[str]] = defaultdict(list)
    for n in companies:
        clusters[cuf.find(n)].append(n)
    cids, company_redirects = assign_ids("c_", clusters, prev_company, prev_redirects)
    was = set(prev_company.values())
    stats["company_ids_kept"] = sum(1 for i in cids.values() if i in was)
    company_id: dict[str, str] = {}
    company_rows, company_open, release_drop = [], [], []
    company_refs = []
    fwd: list[tuple[str, str, str, str]] = []
    co_fields = ("name", "domain", "country", "city", "category", "founded", "funding_total_usd")

    def company_row(cid: str, recs: list[dict]) -> tuple:
        a = _merge_attrs(recs, co_fields)
        name = display_name([r.get("name") for r in sorted(recs, key=lambda r: -_priority(r["source"]))])
        return (cid, name, a.get("domain"), a.get("country"), a.get("city"), a.get("category"),
                a.get("founded"), a.get("funding_total_usd"), ",".join(sorted({r["source"] for r in recs})))
    for root, nodes in clusters.items():
        cid = cids[root]
        recs = [companies[n] for n in nodes]
        row = company_row(cid, recs)
        company_rows.append(row)
        opened = _open(recs)
        if not opened:
            release_drop.append(("c", cid))
        elif len(opened) < len(recs) and (orow := company_row(cid, opened)) != row:
            company_open.append(orow if orow[1] else (cid, row[1], *orow[2:]))
        for n in nodes:
            company_id[n] = cid
            r = companies[n]
            if r.get("forwards_to"):
                fwd.append((cid, r["key"], r["forwards_to"], r.get("checked") or ""))
            company_refs.append((cid, r["source"], r["key"], None, None))
            for sch, v in (r.get("ids") or {}).items():
                company_refs.append((cid, r["source"], r["key"], sch, str(v)))
    # a company some record places in the brand's home country (uShip: Austin in
    # Crunchbase's 2013 export, Amsterdam in its 2015 one) may have taken the
    # deal there: only a company no record places in the US is the regional fund's
    # a company most of whose sources place it in the US keeps a global brand's own
    # deal (uShip of Austin); one US office record (London's mySupermarket, Gurgaon's
    # iYogi in Crunchbase 2013 as New York) doesn't make a foreign company American
    # a record whose city every other record naming it places in another country
    # places its company nowhere (a failures list's Bolt: India, but Tallinn)
    by_city: dict[str, Counter] = defaultdict(Counter)
    for r in companies.values():
        if r.get("country") and (c := _city(r.get("city"))):
            by_city[c][r["country"]] += 1

    def placed(r: dict) -> bool:
        votes = by_city.get(_city(r.get("city")))
        if not votes or sum(votes.values()) < 20:
            return True
        top, k = votes.most_common(1)[0]
        return top == r["country"] or k < 0.9 * sum(votes.values())
    us_votes: Counter = Counter()
    placed_in: dict[str, set[str]] = defaultdict(set)
    for n, r in companies.items():
        if r.get("country") and n in company_id and placed(r):
            us_votes[company_id[n]] += 1 if r["country"] == "USA" else -1
            placed_in[company_id[n]].add(r["country"])
    us_records = {cid for cid, v in us_votes.items() if v > 0}
    del companies

    # ---- firms -----------------------------------------------------------
    firms: dict[str, dict] = {}
    for s in sources:
        renames = _distinct()[1].get(s, {})
        for r in read_staging(s, "firm"):
            if r.get("name") in renames:
                r = {**r, "name": renames[r["name"]]}
            firms[_node(s, r["key"])] = r
    portfolio = _portfolios(sources, company_id)
    fuf = link_firms(firms, portfolio, aliases, stats)
    fclusters: dict[str, list[str]] = defaultdict(list)
    for n in firms:
        fclusters[fuf.find(n)].append(n)
    fids, firm_redirects = assign_ids("f_", fclusters, prev_firm, prev_redirects)
    was = set(prev_firm.values())
    stats["firm_ids_kept"] = sum(1 for i in fids.values() if i in was)
    firm_id: dict[str, str] = {}
    for root, nodes in fclusters.items():
        for n in nodes:
            firm_id[n] = fids[root]

    # ---- investments -----------------------------------------------------
    investments = []
    round_mix: dict[str, Counter] = defaultdict(Counter)
    round_mix_open: dict[str, Counter] = defaultdict(Counter)  # the same, from sources we may share
    missing = Counter()
    seen = firstseen.Register()
    track = firstseen.tracked_sources()
    # dated public records of each company's activity, for sign_of_life
    activity: dict[str, list[tuple]] = defaultdict(list)
    regional, regional_since = _regional(fclusters, firms, firm_id)
    co_country = {row[0]: row[3] for row in company_rows}
    kept = set(json.loads(DISTINCT_PATH.read_text()).get("regional_not", [])) if DISTINCT_PATH.exists() else set()
    brand_kept = {row[0] for row in company_rows if row[2] in kept}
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
            # Sequoia Capital's name on a Chinese company: Sequoia China's deal, once
            # there was a Sequoia China (a list of failures names its own firm)
            if (s != "curated" and fid in regional and cid not in us_records and cid not in brand_kept
                    and co_country.get(cid) in placed_in.get(cid, ())
                    and (local := regional[fid].get(co_country.get(cid)))
                    and _in_years((r.get("date") or "")[:4], regional_since.get(local, (0, None)))):
                fid = local
                stats["investments_regional"] += 1
            investments.append((fid, cid, s, r.get("date"), r.get("round_type"),
                                r.get("round_code"), r.get("round_amount_usd"),
                                r.get("round_key"), 1 if r.get("lead") else None))
            if r.get("date"):
                activity[cid].append((s, r.get("date"), r.get("round_key"), r.get("round_type")))
            round_mix[fid][r.get("round_type") or "unknown"] += 1
            if s not in NOT_REDISTRIBUTED:
                round_mix_open[fid][r.get("round_type") or "unknown"] += 1
    stats["investments_unlinked"] = sum(missing.values())
    seen.save()
    stats.update(seen.stats)

    firm_rows, firm_open = [], []
    firm_refs = []
    firm_fields = ("name", "country", "city", "website", "founded", "aum_usd")
    for root, nodes in fclusters.items():
        fid = firm_id[nodes[0]]
        recs = [firms[n] for n in nodes]

        def attrs(recs: list[dict]) -> dict:
            a = _merge_attrs(recs, firm_fields)
            a["website"] = strip_userinfo(a.get("website"))
            a["name"] = display_name([r.get("name") for r in sorted(recs, key=lambda r: -_priority(r["source"]))],
                                     firm=True)
            return a
        a = attrs(recs)
        hints = [(r["source"], r.get("type_hint")) for r in sorted(recs, key=lambda r: -_priority(r["source"]))]
        override = next((type_overrides[name_key(r["name"])] for r in recs
                         if name_key(r["name"]) in type_overrides), None)
        ftype = override or classify(a["name"], [h for h in hints if h[1]],
                                     round_mix.get(fid, Counter()))
        row = (fid, a["name"], ftype, a.get("country"), a.get("city"), a.get("website"), a.get("founded"),
               a.get("aum_usd"), ",".join(sorted({r["source"] for r in recs})))
        firm_rows.append(row)
        opened = _open(recs)
        if not opened:
            release_drop.append(("f", fid))
        elif len(opened) < len(recs):
            o = attrs(opened)
            ohints = [(r["source"], r.get("type_hint")) for r in sorted(opened, key=lambda r: -_priority(r["source"]))]
            otype = override or classify(o["name"] or a["name"], [h for h in ohints if h[1]],
                                         round_mix_open.get(fid, Counter()))
            orow = (fid, o["name"] or a["name"], otype, o.get("country"), o.get("city"), o.get("website"),
                    o.get("founded"), o.get("aum_usd"), ",".join(sorted({r["source"] for r in opened})))
            if orow != row:
                firm_open.append(orow)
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
                 "date": r.get("date"), "source": s, "detail": scrub(r.get("detail")),
                 "url": r.get("url")}
            per_company[cid].append(o)
            outcome_rows.append((cid, s, o["status"], o["basis"], o["as_of"], o["date"],
                                 o["detail"], o["url"]))
    dom_cids: dict[str, set[str]] = defaultdict(set)
    for cid, _, _, sch, v in company_refs:
        if sch == "domain":
            dom_cids[v].add(cid)
    rounds: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
    for fid, cid, s, d, *_rest in investments:
        # a page's listing names a backer but its date is only when we saw it
        rounds[cid].append((fid, None if (_rest[3] or "").startswith("listed:") else d))
    firm_doms: dict[str, set[str]] = defaultdict(set)
    for row in firm_rows:
        if row[5] and (fd := domain(row[5])):
            firm_doms[row[0]].add(fd)
    co = {row[0]: (row[1], row[6]) for row in company_rows}
    for cid, o in forwards(fwd, dom_cids, co, rounds, firm_doms, per_company).items():
        per_company[cid].append(o)
        outcome_rows.append((cid, o["source"], o["status"], o["basis"], o["as_of"], None, o["detail"], o["url"]))
        stats["status_forwarded_to_buyer"] += 1
    del dom_cids, rounds
    status_rows, status_open = [], []
    for cid, outs in per_company.items():
        acts = activity.get(cid, [])
        row = _status_row(cid, outs, sign_of_life(acts, outs))
        status_rows.append(row)
        if any(o["source"] in NOT_REDISTRIBUTED for o in outs) or \
                any(a[0] in NOT_REDISTRIBUTED for a in acts):
            open_outs = [o for o in outs if o["source"] not in NOT_REDISTRIBUTED]
            open_acts = [a for a in acts if a[0] not in NOT_REDISTRIBUTED]
            orow = _status_row(cid, open_outs, sign_of_life(open_acts, open_outs))
            if orow != row:
                status_open.append(orow)
    stats["status_closure_outlived"] = sum(
        1 for r in status_rows if r[1] != "closed"
        and any(o["status"] == "closed" and o["basis"] == "reported" for o in per_company[r[0]]))
    del activity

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
    db.executemany("INSERT INTO firm_open VALUES (?,?,?,?,?,?,?,?,?)", firm_open)
    db.executemany("INSERT INTO company_open VALUES (?,?,?,?,?,?,?,?,?)", company_open)
    db.executemany("INSERT INTO status_open VALUES (?,?,?,?,?,?,?)", status_open)
    db.executemany("INSERT OR IGNORE INTO release_drop VALUES (?,?)", release_drop)
    db.executemany("INSERT OR REPLACE INTO id_redirect VALUES (?,?)", firm_redirects + company_redirects)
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
                  "funds": len(fund_rows), "firm_open": len(firm_open), "company_open": len(company_open),
                  "status_open": len(status_open), "release_drop": len(release_drop),
                  "id_redirects": len(firm_redirects) + len(company_redirects),
                  "seconds": round(time.time() - t0)})
    return dict(stats)
