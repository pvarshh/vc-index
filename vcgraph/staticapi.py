"""The read-only API as static JSON files, served by GitHub Pages beside the site.

    python3 -m vcgraph.staticapi [out_dir]        (default: site/api)

A build goes to a folder beside out_dir, is checked whole (validate), and only
then takes out_dir's place.

The answers are those of vcgraph/api.py, written out ahead of time and sharded
by id, so any client can read them with plain GETs and no server runs:

  /api/v1/meta.json                    when it was built, counts, these rules
  /api/v1/sources.json                 GET /v1/sources
  /api/v1/firms.json                   every firm: [id, name, type, country, companies], largest first
  /api/v1/firms/{id[2:4]}.json         {"fields", "firms": {firm id: GET /v1/firms/{id}, plus
                                         "investments": every company it backed}}
  /api/v1/companies/{id[2:5]}.json     {"fields", "companies": {company id: GET /v1/companies/{id}}},
                                       for every company with an investor on record
  /api/v1/lookup/{sha1(key)[:3]}.json  {key: [["f" or "c", id], ...]}, key = "scheme:value" lowercased
                                       as Python's str.lower does (values with spaces aren't keys)
  /api/v1/redirects.json               {old id: new id} for ids that entity resolution merged away

Lists are rows of values, named once per file under "fields", to keep the files
small enough to publish every night.
  /api/v1/index.json                   GET /v1/index for every ranked investor

It is built from the release copy of the graph, so sources whose terms forbid
redistribution are left out, as in the downloadable database.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from .records import ROOT

OUT = ROOT / "site" / "api"
VERSION = "v1"
INDEX_KEYS = ("died", "expected", "mortality_ratio", "ratio_lo90", "ratio_hi90", "p_worse")
MAX_FUNDS = 200  # a fund-of-funds files hundreds of feeder vehicles: the newest go in a firm's file


def lookup_key(scheme: str, value: str) -> str:
    return f"{scheme}:{value}".lower()


def _sql_key(scheme, value) -> str | None:
    """lookup_key for SQLite (whose lower() only folds ASCII); None for a value no
    one would look up: missing, or with whitespace in it (a name, not an id)."""
    if scheme is None or value is None:
        return None
    value = str(value)
    if not value or any(ch.isspace() for ch in value):
        return None
    return lookup_key(scheme, value)


def lookup_shard(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:3]


def _write(path: Path, doc) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(doc, separators=(",", ":"), ensure_ascii=False, default=str)
    path.write_text(data, encoding="utf-8")
    return len(data)


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur]


def _shards(db: sqlite3.Connection, table: str, width: int):
    """(shard name, lo, hi) for the id prefixes present in a table: ids are a
    letter, an underscore and hex."""
    names = [r[0] for r in db.execute(f"SELECT DISTINCT substr(id, 3, {width}) FROM {table} ORDER BY 1")]
    for i, s in enumerate(names):
        prefix = table[0] + "_" + s
        yield s, prefix, prefix + "￿"


FIRM_FIELDS = {
    "identifiers": ["source", "scheme", "value"],
    # newest vintage first, at most MAX_FUNDS; "funds_total" counts them all
    "funds": ["id", "name", "vintage", "size_usd", "fund_type", "source"],
    "investments": ["company_id", "name", "domain", "first_date", "status", "round_types", "sources"],
}
COMPANY_FIELDS = {
    "status": ["status", "basis", "as_of", "date", "source"],
    "outcomes": ["source", "status", "basis", "as_of", "date", "detail", "url"],
    "identifiers": ["source", "scheme", "value"],
    "investors": ["firm_id", "name", "type", "source", "date", "round_type", "round_amount_usd"],
}


FIELD_DOCS = {
    "firm": {
        "id": "stable id (f_ + hex); see redirects.json when one disappears",
        "name": "the name most sources use", "type": "venture, angel, accelerator, corporate_vc, ...",
        "country": "ISO 3166 alpha-3 of the firm's base", "sources": "the sources that record the firm",
    },
    "company": {
        "id": "stable id (c_ + hex)", "name": "the name most sources use",
        "domain": "its website's registrable domain", "founded": "year, where a source gives it",
        "sources": "the sources that record the company",
    },
    "status": {
        "status": "operating, acquired, ipo, closed, presumed_closed or unknown (nothing from the last five years shows it running)",
        "basis": "reported (a filing, registry or notice says so) or inferred (a dead website, years "
                 "without filings)",
        "as_of": "when the evidence was read", "date": "when it happened, where the source says",
        "source": "the source whose record decided it",
    },
    "outcomes": {"detail": "the evidence in words", "url": "where to check it"},
    "investors": {
        "date": "the round's date, where the source gives one (portfolio pages give none, or the "
                "year a copy of the page first listed the company)",
        "round_type": "seed, series_a, ... where the source says", "round_amount_usd": "the round's size",
    },
    "investments": {"first_date": "earliest dated record of the pair; null when no source dates it",
                    "round_types": "comma-separated", "sources": "comma-separated"},
    "funds": {"vintage": "first sale or vintage year", "size_usd": "amount raised or offered",
              "note": "newest first, at most %d per firm; funds_total counts them all" % MAX_FUNDS},
}


def _firms(db: sqlite3.Connection, out: Path) -> int:
    n = 0
    for shard, lo, hi in _shards(db, "firm", 2):
        docs: dict[str, dict] = {}
        for f in _rows(db.execute("SELECT * FROM firm WHERE id >= ? AND id < ? ORDER BY id", (lo, hi))):
            docs[f["id"]] = {"firm": f, "identifiers": [], "portfolio_by_status": {}, "funds": [],
                             "funds_total": 0, "investments": []}
        for fid, *r in db.execute("SELECT firm_id, source, scheme, value FROM firm_ref "
                                  "WHERE firm_id >= ? AND firm_id < ? AND scheme IS NOT NULL", (lo, hi)):
            docs[fid]["identifiers"].append(r)
        for fid, status, k in db.execute(
                """SELECT i.firm_id, COALESCE(s.status, 'unknown'), COUNT(DISTINCT i.company_id)
                   FROM investment i LEFT JOIN company_status s ON s.company_id = i.company_id
                   WHERE i.firm_id >= ? AND i.firm_id < ? GROUP BY 1, 2""", (lo, hi)):
            docs[fid]["portfolio_by_status"][status] = k
        for fid, *r in db.execute("SELECT firm_id, id, name, vintage, size_usd, fund_type, source FROM fund "
                                  "WHERE firm_id >= ? AND firm_id < ? "
                                  "ORDER BY firm_id, vintage IS NULL, vintage DESC, id", (lo, hi)):
            d = docs[fid]
            d["funds_total"] += 1
            if len(d["funds"]) < MAX_FUNDS:
                d["funds"].append(r)
        for fid, *r in db.execute(
                """SELECT i.firm_id, c.id, c.name, c.domain, MIN(i.date) AS first_date, s.status,
                          GROUP_CONCAT(DISTINCT i.round_type), GROUP_CONCAT(DISTINCT i.source)
                   FROM investment i JOIN company c ON c.id = i.company_id
                   LEFT JOIN company_status s ON s.company_id = c.id
                   WHERE i.firm_id >= ? AND i.firm_id < ?
                   GROUP BY i.firm_id, c.id ORDER BY i.firm_id, first_date""", (lo, hi)):
            docs[fid]["investments"].append(r)
        _write(out / "firms" / f"{shard}.json", {"fields": FIRM_FIELDS, "firms": docs})
        n += len(docs)
    return n


def _companies(db: sqlite3.Connection, out: Path) -> int:
    """Companies with at least one investor on record."""
    n = 0
    for shard, lo, hi in _shards(db, "company", 3):
        docs: dict[str, dict] = {}
        for c in _rows(db.execute(
                """SELECT * FROM company c WHERE id >= ? AND id < ?
                   AND EXISTS (SELECT 1 FROM investment i WHERE i.company_id = c.id) ORDER BY id""", (lo, hi))):
            docs[c["id"]] = {"company": c, "status": None, "outcomes": [], "identifiers": [], "investors": []}
        if not docs:
            continue
        for cid, *r in db.execute("SELECT company_id, status, basis, as_of, date, source FROM company_status "
                                  "WHERE company_id >= ? AND company_id < ?", (lo, hi)):
            if cid in docs:
                docs[cid]["status"] = r
        for cid, *r in db.execute("SELECT company_id, source, status, basis, as_of, date, detail, url "
                                  "FROM outcome WHERE company_id >= ? AND company_id < ? ORDER BY as_of",
                                  (lo, hi)):
            if cid in docs:
                docs[cid]["outcomes"].append(r)
        for cid, *r in db.execute("SELECT company_id, source, scheme, value FROM company_ref "
                                  "WHERE company_id >= ? AND company_id < ? AND scheme IS NOT NULL", (lo, hi)):
            if cid in docs:
                docs[cid]["identifiers"].append(r)
        for cid, *r in db.execute(
                """SELECT i.company_id, f.id, f.name, f.type, i.source, i.date, i.round_type, i.round_amount_usd
                   FROM investment i JOIN firm f ON f.id = i.firm_id
                   WHERE i.company_id >= ? AND i.company_id < ? ORDER BY i.date""", (lo, hi)):
            docs[cid]["investors"].append(r)
        _write(out / "companies" / f"{shard}.json", {"fields": COMPANY_FIELDS, "companies": docs})
        n += len(docs)
    return n


def _lookups(db: sqlite3.Connection, out: Path) -> int:
    """Every outside identifier -> the firms ("f") and companies ("c") carrying it."""
    db.create_function("shard", 1, lookup_shard, deterministic=True)
    db.create_function("pykey", 2, _sql_key, deterministic=True)
    rows = db.execute(
        """SELECT shard(k) AS sh, k, kind, id FROM (
             SELECT pykey(scheme, value) AS k, 'f' AS kind, firm_id AS id
               FROM firm_ref WHERE scheme IS NOT NULL AND value IS NOT NULL
             UNION
             SELECT pykey(scheme, value), 'c', company_id
               FROM company_ref r WHERE scheme IS NOT NULL AND value IS NOT NULL
               AND EXISTS (SELECT 1 FROM investment i WHERE i.company_id = r.company_id)
             UNION
             SELECT pykey('domain', domain), 'c', id FROM company c WHERE domain IS NOT NULL
               AND EXISTS (SELECT 1 FROM investment i WHERE i.company_id = c.id))
           WHERE k IS NOT NULL
           ORDER BY sh, k""")
    n, cur, docs = 0, None, {}
    for sh, k, kind, id_ in rows:
        if sh != cur:
            if docs:
                _write(out / "lookup" / f"{cur}.json", docs)
            cur, docs = sh, {}
        if k not in docs:
            docs[k] = []
            n += 1
        docs[k].append([kind, id_])
    if docs:
        _write(out / "lookup" / f"{cur}.json", docs)
    return n


def _redirects(db: sqlite3.Connection, out: Path) -> int:
    """{old id: new id}: an id a client saved that resolution has since merged into
    another (followed to its end). Only to ids this API has a file entry for: every
    firm, and the companies with an investor (the others are in no shard)."""
    have = {n for n, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    moves: dict[str, str] = {}
    if "id_redirect" in have:
        moves = {a: b for a, b in db.execute("SELECT old_id, new_id FROM id_redirect") if a != b}
    for a in list(moves):
        seen, b = {a}, moves[a]
        while b in moves and b not in seen:
            seen.add(b)
            b = moves[b]
        moves[a] = b
    live = {r[0] for t in ("firm", "company") for r in db.execute(f"SELECT id FROM {t}")}
    served = {r[0] for r in db.execute("SELECT id FROM firm")} | {r[0] for r in db.execute(
        "SELECT id FROM company c WHERE EXISTS (SELECT 1 FROM investment i WHERE i.company_id = c.id)")}
    moves = {a: b for a, b in moves.items() if b in served and a not in live}
    _write(out / "redirects.json", {"redirects": dict(sorted(moves.items()))})
    return len(moves)


def _index(out: Path, path: Path | None = None) -> int:
    """The VC Index rows: for each investor, its counts over all years and over
    the deals from the recent period on (the site's default), reported basis."""
    path = path or ROOT / "site" / "data" / "vcindex.json"
    if not path.exists():
        return 0
    doc = json.loads(path.read_text())
    since = doc["meta"].get("recent_from")

    def period(p):
        if not p or not p.get("r"):
            return None
        return {"companies": p["n"], **dict(zip(INDEX_KEYS, p["r"])),
                **({"unranked": p["why"]} if p.get("why") else {})}

    firms = [{"id": f["id"], "name": f["name"], "type": f["type"], "country": f["country"],
              "all_years": period(f), f"since_{since}": period(f.get("rec"))} for f in doc["firms"]]
    firms.sort(key=lambda f: -((f[f"since_{since}"] or {}).get("mortality_ratio") or 0))
    _write(out / "index.json", {"basis": "reported", "built_at": doc["meta"]["built_at"],
                                "recent_from": since,
                                # a view where no firm's ratio differs from 1 enough to rank
                                "indistinct": doc["meta"].get("indistinct"),
                                "firms": firms})
    return len(firms)


def validate(v1: Path) -> dict[str, int]:
    """Check a built API folder whole before it goes anywhere: every file parses,
    every entry is in the shard its id names, the counts in meta.json are the
    files' counts, and every redirect and lookup points at an id the files hold.
    Raises ValueError naming the first problem."""
    def bad(msg: str):
        raise ValueError(f"API check failed: {msg}")
    meta_path = v1 / "meta.json"
    if not meta_path.exists():
        bad("no meta.json")
    counts = json.loads(meta_path.read_text())["counts"]
    firms, companies, refs = set(), set(), set()
    keys = 0
    for p in sorted(v1.rglob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            bad(f"{p.relative_to(v1)} doesn't parse: {e}")
        part = p.parent.name
        if part == "firms":
            for k in doc["firms"]:
                if k[2:4] != p.stem:
                    bad(f"{k} is in firms/{p.name}")
            firms |= doc["firms"].keys()
        elif part == "companies":
            for k in doc["companies"]:
                if k[2:5] != p.stem:
                    bad(f"{k} is in companies/{p.name}")
            companies |= doc["companies"].keys()
        elif part == "lookup":
            for k, v in doc.items():
                if lookup_shard(k) != p.stem:
                    bad(f"key {k!r} is in lookup/{p.name}")
                refs.update(i for _, i in v)
            keys += len(doc)
    redirects = json.loads((v1 / "redirects.json").read_text())["redirects"]
    listing = json.loads((v1 / "firms.json").read_text())["firms"]
    have = {"firms": len(firms), "companies": len(companies), "lookup_keys": keys,
            "redirects": len(redirects)}
    for k, n in have.items():
        if counts.get(k) != n:
            bad(f"meta.json says {counts.get(k)} {k}, the files hold {n}")
    if len(listing) != len(firms) or {r[0] for r in listing} != firms:
        bad(f"firms.json lists {len(listing)} firms, the shards hold {len(firms)}")
    ids = firms | companies
    if refs - ids:
        bad(f"{len(refs - ids)} lookup ids are in no shard, e.g. {sorted(refs - ids)[0]}")
    gone = {b for b in redirects.values() if b not in ids} | (redirects.keys() & ids)
    if gone:
        bad(f"{len(gone)} redirects lead nowhere or from a live id, e.g. {sorted(gone)[0]}")
    index = v1 / "index.json"
    if counts.get("index_firms") and (not index.exists()
                                      or len(json.loads(index.read_text())["firms"]) != counts["index_firms"]):
        bad("index.json doesn't hold meta.json's index_firms")
    return have


def install(new: Path, out: Path) -> None:
    """Put a built API folder in `out`'s place: two renames on one file system, so
    `out` is never half written (at worst briefly absent)."""
    old = out.with_name(f".{out.name}.old-{os.getpid()}")
    shutil.rmtree(old, ignore_errors=True)
    if out.exists():
        out.rename(old)
    new.rename(out)
    shutil.rmtree(old, ignore_errors=True)
    for leftover in (out.with_name(out.name + ".part"), out.with_name(out.name + ".old")):
        shutil.rmtree(leftover, ignore_errors=True)  # an older build's way of swapping


def build(out: Path = OUT, src: Path | None = None, index: Path | None = None) -> dict[str, int]:
    """Write the static API to `out` (replaced whole, only once the new build passes
    `validate`). Built from a release copy of the graph at `src`, made here when not
    given; index.json from the export at `index` (default site/data/vcindex.json)."""
    from .pipeline import NOT_REDISTRIBUTED, release_copy
    t0 = time.time()
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # staged beside `out`, so putting it in place is a rename
    root = Path(tempfile.mkdtemp(dir=out.parent, prefix=f".{out.name}.build-"))
    try:
        stage = root / VERSION
        if src is not None:
            counts = _build(stage, src, index, NOT_REDISTRIBUTED)
        else:
            with tempfile.TemporaryDirectory(dir=ROOT / "data") as t:
                db_path = Path(t) / "release.sqlite"
                release_copy(db_path)
                counts = _build(stage, db_path, index, NOT_REDISTRIBUTED)
        validate(stage)
        install(root, out)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    counts["seconds"] = round(time.time() - t0)
    counts["bytes"] = sum(p.stat().st_size for p in out.rglob("*.json"))
    return counts


def _build(stage: Path, db_path: Path, index: Path | None, omits) -> dict[str, int]:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    counts = {"firms": _firms(db, stage), "companies": _companies(db, stage)}
    db.row_factory = None
    counts["lookup_keys"] = _lookups(db, stage)
    counts["redirects"] = _redirects(db, stage)
    db.row_factory = sqlite3.Row
    _write(stage / "sources.json", {"sources": _rows(db.execute("SELECT * FROM source ORDER BY investments DESC"))})
    listing = [list(r) for r in db.execute(
        """SELECT f.id, f.name, f.type, f.country, COUNT(DISTINCT i.company_id) AS n
           FROM firm f LEFT JOIN investment i ON i.firm_id = f.id GROUP BY f.id ORDER BY n DESC, f.name""")]
    _write(stage / "firms.json", {"fields": ["id", "name", "type", "country", "companies"], "firms": listing})
    built = dict(db.execute("SELECT k, v FROM meta").fetchall())
    db.close()
    counts["index_firms"] = _index(stage, index)
    _write(stage / "meta.json", {
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "graph_built_at": built.get("built_at"),
        "counts": counts,
        "omits_sources": list(omits),
        "license": "Each record keeps its source; see each source's license in sources.json. "
                   "Includes Crunchbase's 2015 export (CC BY-NC 4.0): non-commercial use only.",
        "shards": {
            "firms": "firms/{id[2:4]}.json, keyed by firm id",
            "companies": "companies/{id[2:5]}.json, keyed by company id (companies with an investor)",
            "lookup": "lookup/{sha1(key)[:3]}.json, key = (scheme + ':' + value).lower() as Python "
                      "lowercases (Unicode too); values with whitespace aren't keys; "
                      "values are [kind, id], kind f (firm) or c (company)",
            "redirects": "redirects.json: {old id: new id} for ids merged into another since they "
                         "were issued, each leading to an id in these files; look an id up here when "
                         "its shard lacks it",
        },
        "fields": FIELD_DOCS,
    })
    return counts


def main(argv: list[str]) -> int:
    """python3 -m vcgraph.staticapi [out_dir]: one build at a time, never beside a
    publish (which installs its own build in site/api)."""
    from .locks import held
    out = Path(argv[0]) if argv else OUT
    try:
        with held("publish", wait=True):
            print(build(out))
    except Exception as e:  # noqa: BLE001 - a clean message, and `out` keeps its last build
        print(f"the API was not built ({type(e).__name__}: {e}); {out} keeps its last build", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
