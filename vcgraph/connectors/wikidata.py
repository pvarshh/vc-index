"""Wikidata: investor firms, ``investor`` (P1951) links, and company outcomes.

Three pulls, all over SPARQL (query.wikidata.org, with the QLever Wikidata
endpoint as fallback), cached as gzipped CSV under ``data/raw/wikidata/``:

1. Firm universe: items that are an instance of (a subclass of) an investor
   class (venture capital firm, private equity firm, accelerator, incubator,
   sovereign wealth fund, family office, hedge fund, asset manager, investment
   company, development bank, ...) or whose industry (P452) / legal form
   (P1454) is one of those.
2. Investment links: every ``?company p:P1951 ?investor`` statement, dated by
   its P585 / P580 qualifier. Human investors are left out (the graph tracks
   institutions), as are subjects that are not companies or products
   (infrastructure loans modelled as "project" items, buildings, artworks).
3. Outcomes: companies and organizations with an official website (P856, any
   rank) or a Crunchbase ID (P2088) that were dissolved (P576), went bankrupt
   or into liquidation (P793), merged into another company (P7888), changed
   hands (P127 / P749 with a start date, or without one when a person founded
   the company and the owner is older; P793 takeover), or are listed on a
   stock exchange (P414). A product another organization makes is left out
   (Gmail), unless it has a Crunchbase ID and an owner from a dated start:
   Wikidata keeps some startups as their app (Trello, Shazam, Ele.me). One
   outcome per company, the first exit, with conservative rules (see
   ``_outcome``). ``as_of`` is the fetch date.

License: CC0 1.0 (Wikidata).
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import http.client
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
from collections import defaultdict
from datetime import date as _date_cls
from typing import Any, Iterator
from urllib.parse import urlsplit

from ..http import request
from ..normalize import domain as _domain, iso3, name_key
from ..records import RAW_DIR, StagingWriter

SOURCE = "wikidata"
_RAW = RAW_DIR / SOURCE
_MANIFEST = _RAW / "manifest.json"


def _fetched_on() -> str:
    try:
        return json.loads(_MANIFEST.read_text())["as_of"]
    except (OSError, ValueError, KeyError):
        return _date_cls.today().isoformat()


META = {
    "name": "Wikidata",
    "url": "https://www.wikidata.org/",
    "license": "CC0 1.0",
    "as_of": _fetched_on(),
}

# --------------------------------------------------------------------------
# Vocabulary (QIDs)

# Investor classes -> type_hint. "tree": instances of the class or any
# subclass (P31/P279*); "direct": instances of exactly that class (its
# subclass tree is too broad, e.g. investment fund -> ETFs, mutual funds).
_FIRM_CLASSES: dict[str, tuple[str, str]] = {
    "Q3487908": ("vc", "tree"),                 # venture capital firm
    "Q219409": ("vc", "direct"),                # venture capital (misused as class)
    "Q5172437": ("corporate_vc", "tree"),       # corporate venture capital
    "Q5418962": ("private_equity", "tree"),     # private equity firm
    "Q476115": ("private_equity", "direct"),    # private equity (misused as class)
    "Q5978114": ("private_equity", "tree"),     # private equity fund
    "Q7258078": ("private_equity", "tree"),     # publicly traded private equity
    "Q5001711": ("private_equity", "tree"),     # business development company
    "Q4086495": ("accelerator", "tree"),        # startup accelerator
    "Q1132207": ("accelerator", "tree"),        # business incubator
    "Q778274": ("angel_group", "direct"),       # angel investor (on organizations)
    "Q1061648": ("sovereign", "tree"),          # sovereign wealth fund
    "Q751314": ("family_office", "tree"),       # family office
    "Q105611": ("hedge_fund", "tree"),          # hedge fund
    "Q131922919": ("hedge_fund", "tree"),       # hedge fund firm
    "Q4230006": ("asset_manager", "tree"),      # asset management company
    "Q2563546": ("asset_manager", "tree"),      # investment firm
    "Q182103": ("asset_manager", "tree"),       # pension fund
    "Q1752459": ("unknown", "tree"),            # investment company
    "Q4201895": ("unknown", "direct"),          # investment fund
    "Q16969721": ("unknown", "direct"),         # investment trust
    "Q5266746": ("government", "direct"),       # development bank
    "Q6972269": ("government", "direct"),       # national development bank
    "Q105758271": ("government", "direct"),     # multilateral development bank
    "Q139792508": ("government", "direct"),     # development finance agency
    "Q117246429": ("government", "direct"),     # investment agency
}
# Industry (P452) / legal form (P1454) values that mark an investor.
_FIRM_INDUSTRIES: dict[str, str] = {
    "Q219409": "vc", "Q3487908": "vc", "Q5172437": "corporate_vc",
    "Q476115": "private_equity", "Q5418962": "private_equity",
    "Q4086495": "accelerator", "Q1132207": "accelerator",
    "Q1061648": "sovereign", "Q751314": "family_office", "Q105611": "hedge_fund",
    "Q14864997": "asset_manager", "Q4230006": "asset_manager",
    "Q1752459": "unknown", "Q4201895": "unknown",
}
# Most specific first when an item carries several hints.
_TYPE_ORDER = ("accelerator", "corporate_vc", "vc", "angel_group", "private_equity",
               "sovereign", "family_office", "hedge_fund", "government", "university",
               "bank", "asset_manager", "unknown")

# Significant events (P793).
_CLOSED_EVENTS = {
    "Q152074": "bankruptcy", "Q474341": "bankruptcy", "Q12679345": "corporate bankruptcy",
    "Q117193662": "Chapter 11 bankruptcy", "Q117193663": "Chapter 7 bankruptcy",
    "Q11073493": "involuntary bankruptcy", "Q6087041": "bankruptcy proceedings",
    "Q11587613": "bankruptcy declaration", "Q11587616": "bankruptcy proceedings",
    "Q54086246": "bankruptcy", "Q759652": "administration", "Q4683408": "administration",
    "Q757382": "insolvency", "Q4856009": "bank failure", "Q885621": "liquidation",
    "Q1462418": "voluntary liquidation", "Q109020428": "company dissolution",
    "Q5282797": "dissolution",
}
_ACQ_EVENTS = {
    "Q1416898": "takeover", "Q1501578": "management buyout", "Q462717": "hostile takeover",
    "Q4674764": "acqui-hire", "Q5001818": "acquisition", "Q731112": "merger/acquisition",
    "Q452440": "merger", "Q1363768": "amalgamation", "Q14903979": "change of ownership",
}
_IPO_EVENTS = {"Q185142": "initial public offering", "Q1020015": "reverse takeover"}
_DEFUNCT_CLASS = "Q55097243"  # defunct organization

# Class roots resolved through P279* for every class seen.
_R_HUMAN, _R_BUSINESS, _R_ORG = "Q5", "Q4830453", "Q43229"
_R_PROJECT = "Q170584"
# Not companies, even when the class tree also reaches business/organization
# (Japanese schools do, through some path).
_EXCLUDE_ROOTS = {
    "Q5": "human", "Q7278": "political party", "Q2385804": "educational institution",
    "Q215380": "musical group", "Q2088357": "musical ensemble", "Q847017": "sports club",
    "Q12973014": "sports team", "Q623109": "sports league", "Q327333": "government agency",
    "Q2659904": "government organization", "Q56061": "administrative territorial entity",
    "Q2221906": "geographic location", "Q811979": "architectural structure",
    "Q1656682": "event", "Q170584": "project", "Q838948": "work of art",
    "Q1002697": "periodical", "Q1530022": "religious organization",
    "Q33506": "museum", "Q7075": "library", "Q16917": "hospital",
    "Q41487": "court", "Q176799": "military unit", "Q11204": "legislature",
    "Q4167410": "disambiguation page",
}
# Subjects of P1951 that are not companies or products.
_NONCOMPANY_ROOTS = {"Q5", "Q170584", "Q811979", "Q838948", "Q2221906", "Q56061",
                     "Q1656682", "Q4167410", "Q41176"}
# Products that stand in for a startup (a defunct website, an app) when no
# other organization owns, operates, makes or publishes them.
_PRODUCT_ROOTS = {"Q35127", "Q19967801", "Q7397", "Q620615", "Q189210", "Q1668024",
                  "Q3220391"}
# Direct classes that always count as a company, whatever else the tree says.
_CORE_BUSINESS = {
    "Q4830453", "Q783794", "Q6881511", "Q891723", "Q1589009", "Q129238", "Q658255",
    "Q167037", "Q161726", "Q219577", "Q1194970", "Q18388277", "Q1058914",
    "Q2401749", "Q3487908", "Q46970", "Q786820", "Q210167", "Q1137109",
}
# Investor-ish owners: a minority stake is not an acquisition.
_INVESTOR_TYPES = {"vc", "corporate_vc", "accelerator", "angel_group", "sovereign",
                   "family_office", "hedge_fund", "asset_manager", "unknown"}
_OTHER_TYPE_ROOTS = {
    "Q22687": "bank", "Q3918": "university", "Q38723": "university",
    "Q327333": "government", "Q2659904": "government", "Q7188": "government",
    "Q56061": "government", "Q1345691": "government", "Q7275": "government",
}
_ROOTS = sorted({_R_HUMAN, _R_BUSINESS, _R_ORG, *_EXCLUDE_ROOTS, *_NONCOMPANY_ROOTS,
                 *_PRODUCT_ROOTS, *_OTHER_TYPE_ROOTS,
                 *(q for q, (_, mode) in _FIRM_CLASSES.items() if mode == "tree")})

_ID_PROPS = {"P2088": "crunchbase", "P1278": "lei", "P5531": "sec_cik",
             "P3347": "permid", "P2622": "uk_companies_house"}

# --------------------------------------------------------------------------
# SPARQL plumbing

_ENDPOINTS = {
    "wdqs": "https://query.wikidata.org/sparql",
    "qlever": "https://qlever.dev/api/wikidata",
}
_PREFIXES = """PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX p: <http://www.wikidata.org/prop/>
PREFIX ps: <http://www.wikidata.org/prop/statement/>
PREFIX psv: <http://www.wikidata.org/prop/statement/value/>
PREFIX pq: <http://www.wikidata.org/prop/qualifier/>
PREFIX pqv: <http://www.wikidata.org/prop/qualifier/value/>
PREFIX wikibase: <http://wikiba.se/ontology#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
"""
_BATCH = 1500
_last_call = {"wdqs": 0.0, "qlever": 0.0}
_stats: dict[str, int] = defaultdict(int)


class _QueryFailed(RuntimeError):
    pass


def _log(msg: str) -> None:
    print(f"  [wikidata] {msg}", file=sys.stderr, flush=True)


def _post(endpoint: str, query: str) -> bytes:
    gap = 1.0 if endpoint == "wdqs" else 2.0  # politeness between calls
    wait = _last_call[endpoint] + gap - time.time()
    if wait > 0:
        time.sleep(wait)
    try:
        return request(
            _ENDPOINTS[endpoint],
            data=urllib.parse.urlencode({"query": _PREFIXES + query}).encode(),
            headers={"Accept": "text/csv",
                     "Content-Type": "application/x-www-form-urlencoded"},
            retries=0, timeout=90 if endpoint == "wdqs" else 300)
    finally:
        _last_call[endpoint] = time.time()


def _run(query: str, prefer: str = "wdqs", rounds: int = 4) -> tuple[bytes, str]:
    """Run a query, falling back to the other endpoint on timeouts, rate
    limits and network errors. Returns (CSV body, endpoint used)."""
    order = [prefer] + [e for e in _ENDPOINTS if e != prefer]
    errors: list[str] = []
    for rnd in range(rounds):
        for ep in order:
            for _ in range(3):
                try:
                    body = _post(ep, query)
                except urllib.error.HTTPError as e:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    errors.append(f"{ep} HTTP {e.code}")
                    _stats[f"{ep}_http_{e.code}"] += 1
                    _log(f"{ep} HTTP {e.code} (retry-after {ra})")
                    if e.code == 429 and ra and ra.isdigit() and int(ra) <= 75:
                        time.sleep(int(ra) + 1)
                        continue  # same endpoint once the budget refills
                    if e.code in (400, 414):
                        raise _QueryFailed(f"{ep} rejected query: HTTP {e.code}") from e
                    break  # timeout (500), overload, long ban: try the other endpoint
                except (urllib.error.URLError, TimeoutError, OSError,
                        http.client.HTTPException) as e:  # incl. IncompleteRead
                    errors.append(f"{ep} {type(e).__name__}")
                    _stats[f"{ep}_neterr"] += 1
                    _log(f"{ep} {type(e).__name__}: {e}")
                    break
                tail = body[-2000:]
                if b"TimeoutException" in tail or b"java.util.concurrent" in tail \
                        or b"QueryTimeoutException" in tail:
                    errors.append(f"{ep} truncated")  # WDQS streams then fails
                    _stats[f"{ep}_truncated"] += 1
                    _log(f"{ep} returned a truncated result")
                    break
                _stats[f"{ep}_ok"] += 1
                return body, ep
        if rnd + 1 < rounds:
            time.sleep(20 * (rnd + 1))
    raise _QueryFailed("; ".join(errors[-6:]))


def _write_gz(path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    with gzip.open(tmp, "wb", compresslevel=6) as f:
        f.write(body)
    tmp.replace(path)


def _qkey(query: str) -> str:
    return hashlib.sha1(query.encode()).hexdigest()[:16]


def _fresh(rel: str, query: str, manifest: dict) -> bool:
    """A cached file answers this exact query: the same items and the same
    question. A file is reused by name, so a seed set or query that changed
    since (a new seed signal shifts every batch) must not reuse it."""
    return (_RAW / rel).exists() and manifest["files"].get(rel, {}).get("q") == _qkey(query)


def _cached(rel: str, query: str, *, prefer: str = "wdqs", manifest: dict,
            rounds: int = 4) -> None:
    path = _RAW / rel
    if _fresh(rel, query, manifest):
        return
    t = time.time()
    body, ep = _run(query, prefer, rounds)
    _write_gz(path, body)
    rows = body.count(b"\n") - 1
    manifest["files"][rel] = {"endpoint": ep, "rows": rows, "q": _qkey(query),
                              "seconds": round(time.time() - t, 1)}
    _save_manifest(manifest)
    _log(f"{rel}: {rows} rows via {ep} in {time.time() - t:.1f}s")


def _save_manifest(manifest: dict) -> None:
    manifest["stats"] = dict(_stats)
    tmp = _MANIFEST.with_suffix(".json.part")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    tmp.replace(_MANIFEST)


def _batched(rel_dir: str, qids: list[str], template, *, manifest: dict,
             size: int = _BATCH, live: set[str] | None = None) -> None:
    """Run ``template(values)`` over ``qids`` in batches; halve a batch that
    keeps failing on both endpoints. Files under ``rel_dir`` that this run
    did not produce or reuse (a batch from an older, different item list) are
    removed, so nothing stale is read back."""
    top = live is None
    live = set() if top else live
    for n, start in enumerate(range(0, len(qids), size)):
        chunk = qids[start:start + size]
        rel = f"{rel_dir}/b{size}_{n:04d}.csv.gz"
        query = template(_values(chunk))
        rec = manifest["files"].get(rel, {})
        if not (rec.get("split") and rec.get("q") == _qkey(query)):
            try:
                # Big batches fail fast and get split; small ones retry harder.
                _cached(rel, query, manifest=manifest, rounds=1 if len(chunk) > 200 else 4)
                live.add(rel)
                continue
            except _QueryFailed:
                if len(chunk) <= 50:
                    raise
                _log(f"{rel} failed; splitting")
                manifest["files"][rel] = {"split": True, "q": _qkey(query)}
                _save_manifest(manifest)
        # the halves as batches 0 and 1 of a sub-folder (each half once had
        # the same file name, so the second was never read)
        _batched(f"{rel_dir}/b{size}_{n:04d}", chunk, template,
                 manifest=manifest, size=-(-len(chunk) // 2), live=live)
    if top:
        for path in (_RAW / rel_dir).rglob("*.csv.gz"):
            rel = path.relative_to(_RAW).as_posix()
            if rel not in live:
                path.unlink()
                manifest["files"].pop(rel, None)
        _save_manifest(manifest)


def _values(qids: list[str]) -> str:
    return " ".join(f"wd:{q}" for q in qids)


def _rows(rel_glob: str) -> Iterator[dict[str, str]]:
    for path in sorted(_RAW.glob(rel_glob)):
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                yield {k: _term(v) for k, v in r.items() if k}


_ENTITY = re.compile(r"^<?http://www\.wikidata\.org/entity/(Q\d+)>?$")
_LITERAL = re.compile(r'^"(.*)"(?:@[\w-]+|\^\^<[^>]+>)?$', re.S)


def _term(v: str | None) -> str:
    """CSV cell -> plain value: entity IRIs become QIDs (tolerating the
    bracketed/quoted forms some endpoints emit)."""
    if not v:
        return ""
    m = _ENTITY.match(v)
    if m:
        return m.group(1)
    if v.startswith("<") and v.endswith(">"):
        return v[1:-1]
    m = _LITERAL.match(v)
    if m and v.startswith('"'):
        return m.group(1)
    return v


def _qnum(q: str) -> int:
    return int(q[1:]) if q[1:].isdigit() else 0


# --------------------------------------------------------------------------
# Queries

def _q_firm_class(qid: str, mode: str) -> str:
    path = "wdt:P31/wdt:P279*" if mode == "tree" else "wdt:P31"
    return f"SELECT DISTINCT ?i WHERE {{ ?i {path} wd:{qid} . }}"


def _q_firm_industry() -> str:
    vals = " ".join(f"wd:{q}" for q in _FIRM_INDUSTRIES)
    return ("SELECT DISTINCT ?i ?v WHERE { VALUES ?v { " + vals + " } "
            "{ ?i wdt:P452 ?v } UNION { ?i wdt:P1454 ?v } }")


_Q_INVESTMENTS = """
SELECT ?c ?inv ?rank ?t585 ?pr585 ?t580 ?pr580 WHERE {
  ?c p:P1951 ?s . ?s ps:P1951 ?inv ; wikibase:rank ?rank .
  OPTIONAL { ?s pqv:P585 ?n1 . ?n1 wikibase:timeValue ?t585 ; wikibase:timePrecision ?pr585 }
  OPTIONAL { ?s pqv:P580 ?n2 . ?n2 wikibase:timeValue ?t580 ; wikibase:timePrecision ?pr580 }
}"""

# Outcome seeds: (signal) x (matching key: website any rank, or Crunchbase ID).
_SIGNALS = {
    "dissolved": "?i wdt:P576 ?x .",
    "listed": "?i wdt:P414 ?x .",
    "merged": "?i wdt:P7888 ?x .",
    "owned_since": "?i p:P127 ?s . ?s pq:P580 ?x .",
    "parent_since": "?i p:P749 ?s . ?s pq:P580 ?x .",
    # owned with no start date, by a company people founded (Looker, Postmates)
    "owned_founded": "?i wdt:P127 ?x . ?i wdt:P112 ?f . ?f wdt:P31 wd:Q5 .",
    "parent_founded": "?i wdt:P749 ?x . ?i wdt:P112 ?f . ?f wdt:P31 wd:Q5 .",
    "discontinued": "?i wdt:P2669 ?x .",
    "defunct_class": f"?i wdt:P31 wd:{_DEFUNCT_CLASS} .",
    "events": "VALUES ?e { %s } ?i wdt:P793 ?e ." % " ".join(
        f"wd:{q}" for q in (*_CLOSED_EVENTS, *_ACQ_EVENTS, *_IPO_EVENTS)),
}
_KEYS = {"web": "?i p:P856 ?w .", "cb": "?i wdt:P2088 ?cb ."}


def _q_seed(signal: str, key: str) -> str:
    return f"SELECT DISTINCT ?i WHERE {{ {_SIGNALS[signal]} {_KEYS[key]} }}"


def _time_branch(prop: str) -> str:
    return (f"{{ ?i p:{prop} ?s . ?s wikibase:rank ?x . ?s psv:{prop} ?vn . "
            f"?vn wikibase:timeValue ?t ; wikibase:timePrecision ?pr . "
            f'BIND("{prop}" AS ?p) }}')


# English label, else the language-neutral "mul" label, in one label scan.
_LABEL_BRANCH = ('{ ?i rdfs:label ?v . FILTER(LANG(?v) IN ("en", "mul")) '
                 'BIND(IF(LANG(?v) = "en", "label", "label_mul") AS ?p) }')


def _q_facts(values: str) -> str:
    """Everything parse() needs about an item, one row per fact."""
    ev = " ".join(f"wd:{q}" for q in (*_CLOSED_EVENTS, *_ACQ_EVENTS, *_IPO_EVENTS))
    ids = " ".join(f"wdt:{p}" for p in _ID_PROPS)
    branches = [
        _LABEL_BRANCH,
        '{ ?i wdt:P31 ?v . BIND("P31" AS ?p) }',
        '{ ?i p:P856 ?s . ?s ps:P856 ?v ; wikibase:rank ?x . '
        'OPTIONAL { ?s pq:P582 ?t } BIND("P856" AS ?p) }',
        '{ ?i wdt:P17 ?c . ?c wdt:P298 ?v . BIND("P17" AS ?p) }',
        '{ ?i wdt:P159 ?h . ?h rdfs:label ?v . FILTER(LANG(?v) = "en") BIND("P159" AS ?p) }',
        '{ ?i wdt:P452 ?ind . ?ind rdfs:label ?v . FILTER(LANG(?v) = "en") BIND("P452" AS ?p) }',
        '{ ?i wdt:P452|wdt:P1454 ?v . BIND("industry" AS ?p) }',
        _time_branch("P571"), _time_branch("P576"), _time_branch("P2669"),
        # P576 with an unknown value has no time node; this catches it.
        '{ ?i wdt:P576 ?v . FILTER(!isLiteral(?v)) BIND("P576_unknown" AS ?p) }',
        '{ ?i p:P414 ?s . ?s ps:P414 ?v ; wikibase:rank ?rk . '
        'FILTER(?rk != wikibase:DeprecatedRank) '
        'OPTIONAL { ?s pqv:P580 ?vn . ?vn wikibase:timeValue ?t ; wikibase:timePrecision ?pr } '
        'OPTIONAL { ?s pq:P249 ?x } BIND("P414" AS ?p) }',
        '{ ?i p:P793 ?s . ?s ps:P793 ?v . VALUES ?v { ' + ev + ' } '
        'OPTIONAL { ?s pqv:P585 ?vn . ?vn wikibase:timeValue ?t ; wikibase:timePrecision ?pr } '
        'BIND("P793" AS ?p) }',
        '{ ?i p:P7888 ?s . ?s ps:P7888 ?v . '
        'OPTIONAL { ?s pqv:P585 ?vn . ?vn wikibase:timeValue ?t ; wikibase:timePrecision ?pr } '
        'BIND("P7888" AS ?p) }',
        '{ ?i wdt:P1366|wdt:P156 ?v . BIND("successor" AS ?p) }',
        # a person among the founders: a startup, not a unit its parent set up
        '{ ?i wdt:P112 ?v . ?v wdt:P31 wd:Q5 . BIND("founder_human" AS ?p) }',
        '{ ?i wdt:P178|wdt:P176|wdt:P123|wdt:P137 ?v . BIND("maker" AS ?p) }',
        '{ ?i p:P127 ?s . ?s ps:P127 ?v ; wikibase:rank ?rk . '
        'FILTER(?rk != wikibase:DeprecatedRank) '
        'OPTIONAL { ?s pqv:P580 ?vn . ?vn wikibase:timeValue ?t ; wikibase:timePrecision ?pr } '
        'OPTIONAL { ?s pq:P1107 ?x } BIND("P127" AS ?p) }',
        '{ ?i p:P749 ?s . ?s ps:P749 ?v ; wikibase:rank ?rk . '
        'FILTER(?rk != wikibase:DeprecatedRank) '
        'OPTIONAL { ?s pqv:P580 ?vn . ?vn wikibase:timeValue ?t ; wikibase:timePrecision ?pr } '
        'OPTIONAL { ?s pq:P1107 ?x } BIND("P749" AS ?p) }',
        '{ VALUES ?idp { ' + ids + ' } ?i ?idp ?v . '
        'BIND(STRAFTER(STR(?idp), "direct/") AS ?p) }',
        '{ ?i p:P4103 ?s . ?s psv:P4103 ?vn . ?vn wikibase:quantityAmount ?v ; '
        'wikibase:quantityUnit ?x . OPTIONAL { ?s pq:P585 ?t } BIND("P4103" AS ?p) }',
    ]
    return ("SELECT ?i ?p ?v ?t ?pr ?x WHERE { VALUES ?i { " + values + " }\n"
            + "\nUNION ".join(branches) + "\n}")


def _q_targets(values: str) -> str:
    """Light facts for owners, parents, successors and exchanges."""
    branches = [
        _LABEL_BRANCH,
        '{ ?i wdt:P31 ?v . BIND("P31" AS ?p) }',
        '{ ?i p:P856 ?s . ?s ps:P856 ?v ; wikibase:rank ?x . '
        'OPTIONAL { ?s pq:P582 ?t } BIND("P856" AS ?p) }',
        '{ ?i wdt:P452|wdt:P1454 ?v . BIND("industry" AS ?p) }',
        _time_branch("P571"),
    ]
    return ("SELECT ?i ?p ?v ?t ?pr ?x WHERE { VALUES ?i { " + values + " }\n"
            + "\nUNION ".join(branches) + "\n}")


def _q_any_label(values: str) -> str:
    return ("SELECT ?i (SAMPLE(?l) AS ?v) WHERE { VALUES ?i { " + values + " } "
            "?i rdfs:label ?l . } GROUP BY ?i")


def _q_classes(values: str) -> str:
    roots = " ".join(f"wd:{q}" for q in _ROOTS)
    return ("SELECT DISTINCT ?c ?root WHERE { VALUES ?c { " + values + " } "
            "VALUES ?root { " + roots + " } ?c wdt:P279* ?root . }")


# --------------------------------------------------------------------------
# fetch

def fetch(refresh: bool = False) -> None:
    if refresh and _RAW.exists():
        shutil.rmtree(_RAW)
    _RAW.mkdir(parents=True, exist_ok=True)
    try:
        manifest = json.loads(_MANIFEST.read_text())
    except (OSError, ValueError):
        manifest = {}
    manifest.setdefault("as_of", _date_cls.today().isoformat())
    manifest.setdefault("files", {})
    _save_manifest(manifest)
    manifest.pop("complete", None)
    t0 = time.time()
    try:
        _fetch_all(manifest)
        manifest["complete"] = _date_cls.today().isoformat()
    finally:
        _save_manifest(manifest)
    _log(f"fetch complete in {time.time() - t0:.0f}s; endpoint stats {dict(_stats)}")


def incomplete() -> bool:
    """True when the last pull stopped before its last batch: the next refresh
    resumes it rather than waiting for the monthly one (a pull cut short on
    2026-12-09 left two thirds of the companies' outcomes unread for weeks)."""
    try:
        return not json.loads(_MANIFEST.read_text()).get("complete")
    except (OSError, ValueError):
        return True


def _fetch_all(manifest: dict) -> None:
    # 1. seeds
    for qid, (_, mode) in _FIRM_CLASSES.items():
        _cached(f"seeds/firm_{qid}.csv.gz", _q_firm_class(qid, mode), manifest=manifest)
    _cached("seeds/firm_industry.csv.gz", _q_firm_industry(), manifest=manifest)
    _cached("seeds/investments.csv.gz", _Q_INVESTMENTS, manifest=manifest)
    for signal in _SIGNALS:
        for key in _KEYS:
            _cached(f"seeds/outcome_{signal}_{key}.csv.gz", _q_seed(signal, key),
                    manifest=manifest)

    # 2. facts about every seed
    items = sorted(_seed_items()[0], key=_qnum)
    _log(f"{len(items)} seed items")
    _batched("facts", items, _q_facts, manifest=manifest)

    # 3. targets: owners, parents, successors, exchanges, mergers
    facts = _load_facts("facts/**/*.csv.gz")
    targets: set[str] = set()
    for f in facts.values():
        for key in ("P127", "P749", "P7888", "successor", "maker"):
            targets.update(s["v"] for s in f.get(key, ()) if s["v"].startswith("Q"))
        targets.update(s["v"] for s in f.get("P414", ()) if s["v"].startswith("Q"))
    targets -= set(facts)
    _log(f"{len(targets)} related items")
    _batched("targets", sorted(targets, key=_qnum), _q_targets, manifest=manifest)

    # 4. any-language label for items without an English/mul one
    facts.update(_load_facts("targets/**/*.csv.gz"))
    unlabeled = sorted((q for q, f in facts.items() if not f.get("label")
                        and not f.get("label_mul")), key=_qnum)
    _log(f"{len(unlabeled)} items need a fallback label")
    _batched("labels", unlabeled, _q_any_label, manifest=manifest, size=3000)

    # 5. class tree roots for every class seen
    classes = sorted({s["v"] for f in facts.values() for s in f.get("P31", ())
                      if s["v"].startswith("Q")}, key=_qnum)
    _log(f"{len(classes)} classes to place in the class tree")
    _batched("classes", classes, _q_classes, manifest=manifest, size=400)


def _seed_items() -> tuple[set[str], dict[str, set[str]], dict[str, set[str]]]:
    """All seed QIDs; firm seeds with their hints; outcome seeds with signals."""
    firm: dict[str, set[str]] = defaultdict(set)
    for qid in _FIRM_CLASSES:
        for r in _rows(f"seeds/firm_{qid}.csv.gz"):
            firm[r["i"]].add(qid)
    for r in _rows("seeds/firm_industry.csv.gz"):
        firm[r["i"]].add("industry:" + r["v"])
    out: dict[str, set[str]] = defaultdict(set)
    for signal in _SIGNALS:
        for key in _KEYS:
            for r in _rows(f"seeds/outcome_{signal}_{key}.csv.gz"):
                out[r["i"]].add(signal)
    items = set(firm) | set(out)
    for r in _rows("seeds/investments.csv.gz"):
        items.add(r["c"])
        items.add(r["inv"])
    items = {q for q in items if q.startswith("Q")}
    return items, firm, out


def _load_facts(rel_glob: str) -> dict[str, dict[str, list[dict[str, str]]]]:
    """item -> fact key -> [{"v", "t", "pr", "x"}] (empty fields left out)."""
    facts: dict[str, dict[str, list[dict[str, str]]]] = defaultdict(lambda: defaultdict(list))
    for r in _rows(rel_glob):
        row = {k: sys.intern(r[k]) if k in ("x", "pr") else r[k]
               for k in ("v", "t", "pr", "x") if r.get(k)}
        lst = facts[r["i"]][sys.intern(r["p"])]
        if row not in lst:
            lst.append(row)
    return facts


# --------------------------------------------------------------------------
# parse helpers

_TIME = re.compile(r"^\+?(\d{4})-(\d{2})-(\d{2})")


def _time(t: str | None, pr: str | None) -> str | None:
    """Wikidata time + precision -> YYYY / YYYY-MM / YYYY-MM-DD (None for
    decade/century precision, BCE or 5-digit years)."""
    m = _TIME.match(t or "")
    if not m:
        return None
    y, mo, d = m.groups()
    p = int(pr) if (pr or "").isdigit() else 11
    if not 1000 <= int(y) <= 2100:
        return None
    if p >= 11 and d != "00":
        return f"{y}-{mo}-{d}"
    if p >= 10 and mo != "00":
        return f"{y}-{mo}"
    if p >= 9:
        return y
    return None


def _not_deprecated(s: dict[str, str]) -> bool:
    return not s.get("x", "").endswith("DeprecatedRank")


def _earliest(dates) -> str | None:
    ds = sorted(d for d in dates if d)
    return ds[0] if ds else None


def _year(d: str | None) -> int | None:
    return int(d[:4]) if d else None


def _later(a: str, b: str) -> bool:
    """Is date ``a`` strictly after date ``b``, at the precision both have?"""
    n = min(len(a), len(b))
    return a[:n] > b[:n]


_ROOTLIKE = re.compile(r"^/?(index\.\w+|default\.\w+|home/?|[a-z]{2}([-_][a-z]{2})?/?)?$", re.I)


def _root_domain(url: str | None) -> str | None:
    """Domain for matching, only when the URL is a site's home page. A path
    (``ibm.com/ventures``) means a division or product sharing the parent's
    domain, which would merge two entities."""
    if not url:
        return None
    try:
        parts = urlsplit(url if "://" in url else "http://" + url)
    except ValueError:
        return None
    if parts.query or not _ROOTLIKE.match(parts.path or ""):
        return None
    d = _domain(url)
    if d and (d.endswith(".onion") or d.replace(".", "").isdigit()):
        return None
    return d


def _website(f: dict) -> str | None:
    """Best official website: preferred rank, then current, then any."""
    stmts = [s for s in f.get("P856", ()) if s.get("v")]
    if not stmts:
        return None

    def rank(s: dict[str, str]) -> tuple:
        x = s.get("x", "")
        return (0 if x.endswith("PreferredRank") else 1 if x.endswith("NormalRank") else 2,
                1 if s.get("t") else 0,
                0 if _root_domain(s["v"]) else 1,
                0 if s["v"].startswith("https") else 1)
    return sorted(stmts, key=rank)[0]["v"]


def _site_domain(f: dict) -> str | None:
    """Domain of the best home-page-like website; a language edition
    (de.smartsheet.com) gives way to the site it belongs to (smartsheet.com)."""
    roots = {_root_domain(s.get("v")) for s in f.get("P856", ())} - {None}
    stmts = sorted((s for s in f.get("P856", ()) if _root_domain(s.get("v"))),
                   key=lambda s: (any(_root_domain(s["v"]).endswith("." + r) for r in roots),
                                  s.get("x", "").endswith("DeprecatedRank"),
                                  not s.get("x", "").endswith("PreferredRank"),
                                  bool(s.get("t"))))
    if not stmts:
        return None
    d = _root_domain(stmts[0]["v"])
    head, _, rest = d.partition(".")
    # the only listed site is a language edition: the company's own domain
    return rest if (head in _LANG_HOSTS and rest.count(".") >= 1
                    and rest.split(".")[0] not in ("com", "org", "net", "co", "gov", "edu", "ac", "or", "ne")) else d


_LANG_HOSTS = frozenset("de fr es it ja jp nl pt ru zh cn ko kr pl sv da fi nb tr ar he cs hu el ro".split())


def _all_domains(f: dict) -> set[str]:
    return {d for s in f.get("P856", ()) if (d := _domain(s.get("v")))}


def _label(qid: str, f: dict, any_label: dict[str, str]) -> str:
    for key in ("label", "label_mul"):
        for s in f.get(key, ()):
            if s.get("v", "").strip():
                return s["v"].strip()
    return any_label.get(qid) or qid


def _founded(f: dict) -> int | None:
    years = [int(d[:4]) for s in f.get("P571", ())
             if _not_deprecated(s) and (d := _time(s.get("t"), s.get("pr")))]
    years = [y for y in years if 1600 <= y <= 2100]
    return min(years) if years else None


def _inception(f: dict) -> str | None:
    return _earliest(_time(s.get("t"), s.get("pr")) for s in f.get("P571", ())
                     if _not_deprecated(s))


def _country(f: dict) -> str | None:
    for s in f.get("P17", ()):
        c = iso3(s.get("v"))
        if c and re.fullmatch(r"[A-Z]{3}", c):
            return c
    return None


def _first(f: dict, key: str) -> str | None:
    for s in f.get(key, ()):
        if s.get("v", "").strip():
            return s["v"].strip()
    return None


def _crunchbase(f: dict, name: str) -> str | None:
    slugs = sorted({s["v"].strip().lower() for s in f.get("P2088", ()) if s.get("v", "").strip()})
    if not slugs:
        return None
    nk = name_key(name)
    best = next((s for s in slugs if name_key(s.replace("-", " ")) == nk),
                min(slugs, key=len))
    # Same form as the crunchbase2015 connector's keys.
    return "/organization/" + best


def _ids(qid: str, f: dict, name: str, dom: str | None) -> dict[str, str]:
    ids = {"wikidata": qid}
    if dom:
        ids["domain"] = dom
    cb = _crunchbase(f, name)
    if cb:
        ids["crunchbase"] = cb
    for prop, scheme in _ID_PROPS.items():
        if scheme == "crunchbase":
            continue
        v = _first(f, prop)
        if not v:
            continue
        if scheme == "sec_cik":
            v = v.lstrip("0").zfill(10) if v.isdigit() else None
        elif scheme == "uk_companies_house":
            v = v.upper()
        if v:
            ids[scheme] = v
    return ids


def _aum_usd(f: dict) -> float | None:
    best: tuple[str, float] | None = None
    for s in f.get("P4103", ()):
        if s.get("x") != "Q4917":  # US dollar
            continue
        try:
            amt = float(s["v"])
        except (KeyError, ValueError):
            continue
        when = s.get("t", "") or ""
        if amt >= 0 and (best is None or when > best[0]):
            best = (when, amt)
    if best is None:
        return None
    return int(best[1]) if best[1].is_integer() else best[1]


# --------------------------------------------------------------------------
# classification

class _Classes:
    def __init__(self) -> None:
        self.roots: dict[str, set[str]] = defaultdict(set)
        for r in _rows("classes/**/*.csv.gz"):
            self.roots[r["c"]].add(r["root"])

    def of(self, f: dict) -> tuple[set[str], set[str]]:
        direct = {s["v"] for s in f.get("P31", ()) if s.get("v")}
        reached: set[str] = set(direct)
        for c in direct:
            reached |= self.roots.get(c, set())
        return direct, reached

    def firm_type(self, f: dict, seed_hints: set[str] = frozenset()) -> str | None:
        direct, reached = self.of(f)
        hints: set[str] = set()
        for qid, (hint, mode) in _FIRM_CLASSES.items():
            if (mode == "tree" and qid in reached) or (mode == "direct" and qid in direct):
                hints.add(hint)
        for s in f.get("industry", ()):
            if s.get("v") in _FIRM_INDUSTRIES:
                hints.add(_FIRM_INDUSTRIES[s["v"]])
        for h in seed_hints:
            if h.startswith("industry:") and h[9:] in _FIRM_INDUSTRIES:
                hints.add(_FIRM_INDUSTRIES[h[9:]])
            elif h in _FIRM_CLASSES:
                hints.add(_FIRM_CLASSES[h][0])
        for root, hint in _OTHER_TYPE_ROOTS.items():
            if root in reached:
                hints.add(hint)
        for t in _TYPE_ORDER:
            if t in hints:
                return t
        return None

    def is_human(self, f: dict) -> bool:
        return _R_HUMAN in self.of(f)[0]

    def company_kind(self, f: dict) -> str | None:
        """'business' / 'org' / 'product' for things that can be companies,
        None for schools, parties, places, people and the like."""
        direct, reached = self.of(f)
        if not direct:
            return None
        core = bool(direct & _CORE_BUSINESS)
        if not core and reached & set(_EXCLUDE_ROOTS):
            return None
        if core or _R_BUSINESS in reached:
            return "business"
        if _R_ORG in reached:
            return "org"
        if reached & _PRODUCT_ROOTS:
            return "product"
        return None

    def is_noncompany(self, f: dict) -> bool:
        """P1951 subjects that are not companies (loans to projects, buildings,
        artworks, places, people)."""
        direct, reached = self.of(f)
        if direct & _CORE_BUSINESS:
            return False
        if _R_PROJECT in direct:
            return True
        return bool(reached & _NONCOMPANY_ROOTS) and _R_BUSINESS not in reached


# --------------------------------------------------------------------------
# outcomes

def _share(x: str | None) -> float | None:
    try:
        v = float(x) if x else None
    except ValueError:
        return None
    if v is not None and v > 1:
        v /= 100.0
    return v


def _first_word(name: str) -> str:
    w = re.findall(r"[a-z0-9]+", name.lower())
    return w[0] if w else ""


def _outcome(qid: str, f: dict, facts: dict, cls: _Classes, as_of: str,
             names: dict[str, str], kind: str | None) -> tuple[dict | None, str]:
    """Decide one status for a company. Returns (outcome fields or None, reason).

    closed:   bankruptcy / insolvency / liquidation (P793); or dissolved (P576)
              or an instance of "defunct organization" with no successor and
              no business owner (a dissolved subsidiary may have been an
              acquired startup, so it gets no outcome); or an orphan product
              that was discontinued (P2669).
    acquired: takeover / merger events (P793), merged into (P7888), or an
              owner / parent organization (P127 / P749) whose start date is
              after the company's founding (or, undated, of a company a person
              founded, by an owner older than it), held by an organization that
              existed before then, is not a government, a person, the
              company's own legal entity (a name one starts with the other's,
              unless an older owner took over a company people founded two or
              more years after its start and renamed it: Google DeepMind), or
              (without a >= 50% share) a
              financial investor or one of several co-owners.
    ipo:      listed on a stock exchange (P414) or an IPO event. It comes before
              a closure, and before an acquisition unless the acquisition's
              date is earlier: the first exit counts.
    """
    inception = _inception(f)
    name = names.get(qid, qid)

    def ok(d: str | None) -> bool:  # an event date we can believe
        if not d:
            return True
        if d > as_of[:len(d)]:
            return False
        return not inception or int(d[:4]) >= int(inception[:4])

    def tlabel(q: str) -> str:
        return names.get(q) or q

    closed_events = []
    acq: list[tuple[str | None, str]] = []
    ipo_dates: list[str | None] = []
    for s in f.get("P793", ()):
        d = _time(s.get("t"), s.get("pr"))
        if not ok(d):
            continue
        if s["v"] in _CLOSED_EVENTS:
            closed_events.append((d, _CLOSED_EVENTS[s["v"]]))
        elif s["v"] in _ACQ_EVENTS:
            acq.append((d, _ACQ_EVENTS[s["v"]] + " (P793)"))
        elif s["v"] in _IPO_EVENTS:
            ipo_dates.append(d)

    p576 = [_time(s.get("t"), s.get("pr")) for s in f.get("P576", ()) if _not_deprecated(s)]
    good = [d for d in p576 if d and ok(d)]
    dissolved = min(good) if good else None
    # Dissolved if some statement has a believable or imprecise date; a
    # dissolution only dated in the future or before founding is ignored.
    has_dissolved = bool(good) or any(d is None for d in p576) or bool(f.get("P576_unknown"))

    for s in f.get("P7888", ()):
        d = _time(s.get("t"), s.get("pr")) or dissolved
        if ok(d) and s["v"] != qid:
            acq.append((d, f"merged into {tlabel(s['v'])} ({s['v']}, P7888)"))

    # Ownership changes: owned by / parent organization with a start date
    # after the company was founded, by an organization that already existed.
    owners = [(p, s) for p in ("P127", "P749") for s in f.get(p, ()) if s.get("v", "").startswith("Q")]
    owner_targets = {s["v"] for _, s in owners}
    undated_holders = {s["v"] for p, s in owners if p == "P127" and not _time(s.get("t"), s.get("pr"))}
    founders = {s.get("v") for s in f.get("founder_human", ())}
    for p, s in owners:
        tq = s["v"]
        tf = facts.get(tq, {})
        start = _time(s.get("t"), s.get("pr"))
        if tq == qid or not inception:
            continue
        if start:
            if not ok(start) or not (_year(start) > _year(inception) or
                                     (_year(start) == _year(inception) and len(start) >= 7
                                      and len(inception) >= 7 and _later(start, inception))):
                continue
        else:
            # no start date: an acquisition only when people founded the company
            # and the owner existed first (Looker under Google; not AWS, which
            # Amazon set up, nor Calico under the younger Alphabet)
            o_inc = _inception(tf)
            if not f.get("founder_human") or not o_inc or _year(o_inc) >= _year(inception):
                continue
            # several owners and no dates: shareholders (Magic Leap's Alibaba and
            # Google), not a parent organization. The founder's other company (The
            # Boring Company under SpaceX, DeepSeek under High-Flyer) or a group's
            # own unit (Bajaj Auto under Bajaj Holdings) bought nothing either
            if (p == "P127" and len(undated_holders) > 1) or \
                    founders & {x.get("v") for x in tf.get("founder_human", ())}:
                continue
            if _first_word(tlabel(tq)) == _first_word(name):
                continue
        if cls.is_human(tf):
            continue
        ttype = cls.firm_type(tf)
        if ttype == "government":
            continue
        t_inc = _inception(tf)
        if start and t_inc and _year(t_inc) >= _year(start):
            continue  # holding company created for a restructuring (Alphabet/Google)
        tk, nk = name_key(tlabel(tq)), name_key(name)
        # the same business's own legal entity; but a company people founded that an
        # older owner took over years later and renamed after itself was bought
        # (Google DeepMind, founded 2010, Google's since 2014)
        renamed = bool(start and f.get("founder_human") and _inception(tf)
                       and _year(_inception(tf)) < _year(inception) and _year(start) >= _year(inception) + 2
                       and not founders & {x.get("v") for x in tf.get("founder_human", ())})
        if tk and nk and (tk.startswith(nk) or nk.startswith(tk)) and not renamed:
            continue
        share = _share(s.get("x"))
        if share is not None and share < 0.5:
            continue
        if share is None and p == "P127":
            if ttype in _INVESTOR_TYPES or ttype == "private_equity" and len(owner_targets) > 1:
                continue  # investors listed as owners hold minority stakes
            same_time = [o for o2, o in owners if o2 == "P127" and _time(o.get("t"), o.get("pr")) == start]
            if len(same_time) > 1:
                continue  # several co-owners at once: a consortium or a round
        acq.append((start, f"{'owned by' if p == 'P127' else 'parent organization'} "
                           f"{tlabel(tq)} ({tq}, {p}) " + (f"since {start}" if start else "(no start date)")))

    listed = [s for s in f.get("P414", ()) if s.get("v")]
    if listed or ipo_dates:
        starts = [_time(s.get("t"), s.get("pr")) for s in listed]
        if starts and all(starts):
            ipo_dates.extend(starts)

    url = f"https://www.wikidata.org/wiki/{qid}"
    base = {"as_of": as_of, "basis": "reported", "url": url}

    def ipo(later: str = "") -> dict:
        d = _earliest(ipo_dates)
        ex = sorted({tlabel(s["v"]) + (f" as {s['x']}" if s.get("x") else "") for s in listed})
        detail = ("listed on " + ", ".join(ex[:3]) + " (P414)") if ex else "initial public offering (P793)"
        return {**base, "status": "ipo", "date": d, "detail": detail + (f"; later {later}" if later else "")}

    # the first exit counts: a company listed on an exchange was listed before it
    # went bankrupt or dissolved, and before a sale, unless the dates say otherwise
    first_listed = _earliest(ipo_dates)
    if (listed or ipo_dates) and (closed_events or (has_dissolved and not acq)):
        return ipo("closed"), "listed"
    if (listed or ipo_dates) and acq:
        dated_acq = [a for a, _ in acq if a]
        if not (first_listed and dated_acq and min(dated_acq) < first_listed):
            return ipo("acquired"), "listed"

    if closed_events:
        d = _earliest([*(d for d, _ in closed_events), dissolved])
        kinds = sorted({k for _, k in closed_events})
        return ({**base, "status": "closed", "date": d,
                 "detail": "; ".join(kinds) + " (P793)"
                 + (f"; dissolved {dissolved} (P576)" if dissolved else "")}, "event")
    if acq:
        dated = [a for a in acq if a[0]]
        d, why = min(dated) if dated else acq[0]
        extra = f"; dissolved {dissolved} (P576)" if has_dissolved and dissolved else ""
        return {**base, "status": "acquired", "date": d, "detail": why + extra}, "acquired"
    defunct = _DEFUNCT_CLASS in {s.get("v") for s in f.get("P31", ())}
    if has_dissolved or defunct:
        succ = [s["v"] for s in f.get("successor", ()) if s.get("v", "").startswith("Q")
                and not cls.is_human(facts.get(s["v"], {}))]
        if succ:
            return None, "dissolved_with_successor"
        biz_owner = [q for q in owner_targets if not cls.is_human(facts.get(q, {}))
                     and cls.firm_type(facts.get(q, {})) != "government"]
        if biz_owner:
            return None, "dissolved_owned"  # absorbed subsidiary or acquired startup: unknown
        why = f"dissolved {dissolved} (P576)" if has_dissolved else "instance of defunct organization"
        return {**base, "status": "closed", "date": dissolved, "detail": why}, "dissolved"
    if kind == "product" and f.get("P2669") and not (f.get("maker") or owner_targets):
        ds = [_time(s.get("t"), s.get("pr")) for s in f["P2669"] if _not_deprecated(s)]
        good = [d for d in ds if d and ok(d)]
        if good or any(d is None for d in ds):
            return {**base, "status": "closed", "date": min(good) if good else None,
                    "detail": "discontinued (P2669)"}, "discontinued"
    if listed or ipo_dates:
        return ipo(), "listed"
    return None, "no_signal"


# --------------------------------------------------------------------------
# parse

def parse() -> dict[str, int]:
    as_of = _fetched_on()
    _, firm_seeds, outcome_seeds = _seed_items()
    facts = _load_facts("facts/**/*.csv.gz")
    for q, f in _load_facts("targets/**/*.csv.gz").items():
        facts.setdefault(q, f)
    any_label = {r["i"]: r["v"] for r in _rows("labels/**/*.csv.gz") if r.get("v")}
    cls = _Classes()
    names = {q: _label(q, f, any_label) for q, f in facts.items()}
    stats: dict[str, int] = defaultdict(int)

    # Investment links.
    links: dict[tuple[str, str], set[str | None]] = defaultdict(set)
    for r in _rows("seeds/investments.csv.gz"):
        c, inv = r["c"], r["inv"]
        if not (c.startswith("Q") and inv.startswith("Q")) or r["rank"].endswith("DeprecatedRank"):
            stats["inv_skipped_rank_or_value"] += 1
            continue
        if cls.is_human(facts.get(inv, {})):
            stats["inv_skipped_human_investor"] += 1
            continue
        if cls.is_noncompany(facts.get(c, {})):
            stats["inv_skipped_noncompany_subject"] += 1
            continue
        links[(inv, c)].add(_time(r.get("t585"), r.get("pr585"))
                            or _time(r.get("t580"), r.get("pr580")))

    # Firms: the investor universe plus every institutional P1951 investor.
    firm_qids = {q for q in firm_seeds if not cls.is_human(facts.get(q, {}))}
    firm_qids |= {inv for inv, _ in links}
    company_qids = {c for _, c in links}

    # Outcome companies: seeds that are businesses/organizations (or orphan
    # products), plus every investment subject.
    outcome_qids: set[str] = set()
    for q, signals in outcome_seeds.items():
        f = facts.get(q)
        if not f:
            stats["outcome_seed_without_facts"] += 1
            continue
        kind = cls.company_kind(f)
        if kind is None:
            stats["outcome_seed_not_company"] += 1
            continue
        # a product another organization makes is not a company (Gmail), but a
        # startup Wikidata keeps as its app, with a Crunchbase profile and an owner
        # from a date on, was bought (Trello by Atlassian, Shazam by Apple)
        if kind == "product" and (f.get("maker") or f.get("P127") or f.get("P749")) and not (
                f.get("P2088") and any(_time(x.get("t"), x.get("pr"))
                                       for p in ("P127", "P749") for x in f.get(p, ()))):
            stats["outcome_seed_product_of_other_org"] += 1
            continue
        if signals == {"discontinued"} and kind != "product":
            stats["outcome_seed_discontinued_not_product"] += 1
            continue
        outcome_qids.add(q)
    company_qids |= outcome_qids

    # Domains: home-page URLs only, and only when no other emitted entity of
    # the same kind, parent, owner or successor uses the same domain.
    related_domains: dict[str, set[str]] = {}
    for q in company_qids:
        f = facts.get(q, {})
        rel: set[str] = set()
        for key in ("P127", "P749", "P7888", "successor", "maker"):
            for s in f.get(key, ()):
                rel |= _all_domains(facts.get(s.get("v", ""), {}))
        related_domains[q] = rel

    def domains_for(qids: set[str], check_related: bool) -> dict[str, str]:
        out: dict[str, str] = {}
        users: dict[str, set[str]] = defaultdict(set)
        for q in qids:
            d = _site_domain(facts.get(q, {}))
            if d and check_related and d in related_domains.get(q, ()):
                stats["domain_dropped_shared_with_parent"] += 1
                continue
            if d:
                out[q] = d
                users[d].add(q)
        for d, qs in users.items():
            if len(qs) > 1:
                for q in qs:
                    out.pop(q, None)
                stats["domain_dropped_shared"] += len(qs)
        return out

    company_domain = domains_for(company_qids, True)
    firm_domain = domains_for(firm_qids, False)

    with StagingWriter(SOURCE) as w:
        for q in sorted(firm_qids, key=_qnum):
            f = facts.get(q, {})
            name = names.get(q, q)
            if name == q:
                stats["skipped_no_label"] += 1
                continue  # no name in any language: nothing a reader could use
            website = _website(f)
            t = cls.firm_type(f, firm_seeds.get(q, set()))
            if t is None:
                t = "corporate_vc" if cls.company_kind(f) == "business" else "unknown"
            if t in ("vc", "unknown") and re.search(r"\bangels?\b", name, re.I):
                t = "angel_group"
            w.write({
                "kind": "firm", "key": q, "name": name, "country": _country(f),
                "city": _first(f, "P159"), "website": website, "type_hint": t,
                "founded": _founded(f), "aum_usd": _aum_usd(f),
                "ids": _ids(q, f, name, firm_domain.get(q)),
            })

        by_status: dict[str, int] = defaultdict(int)
        for q in sorted(company_qids, key=_qnum):
            f = facts.get(q, {})
            name = names.get(q, q)
            if name == q:
                stats["skipped_no_label"] += 1
                continue  # no name in any language: nothing a reader could use
            dom = company_domain.get(q)
            cats = []
            for s in f.get("P452", ()):
                if s["v"] not in cats:
                    cats.append(s["v"])
            w.write({
                "kind": "company", "key": q, "name": name, "domain": dom,
                "country": _country(f), "city": _first(f, "P159"),
                "category": ", ".join(cats[:3]) or None, "founded": _founded(f),
                "ids": _ids(q, f, name, dom),
            })
            out, reason = _outcome(q, f, facts, cls, as_of, names, cls.company_kind(f))
            stats[f"outcome_{reason}"] += 1
            if out:
                by_status[out["status"]] += 1
                if dom:
                    stats[f"outcome_{out['status']}_with_domain"] += 1
                w.write({"kind": "outcome", "company_key": q, **out})

        for (inv, c), dates in sorted(links.items(), key=lambda kv: (_qnum(kv[0][0]), _qnum(kv[0][1]))):
            if names.get(inv, inv) == inv or names.get(c, c) == c:
                continue  # a side without a name was left out above
            if len(dates) > 1:
                dates = {d for d in dates if d}
            for d in sorted(dates, key=lambda x: x or ""):
                w.write({"kind": "investment", "firm_key": inv, "company_key": c, "date": d})

        counts = dict(w.counts)
    stats.update({f"status_{k}": v for k, v in by_status.items()})
    (_RAW / "parse_stats.json").write_text(json.dumps(dict(sorted(stats.items())), indent=1))
    _log("parse stats: " + json.dumps(dict(sorted(stats.items()))))
    return counts
