"""The record contract every connector emits.

A connector turns one source into JSONL files of typed records under
``data/staging/<source>/``. Keys are local to the source: an investment's
``firm_key`` and ``company_key`` name firm/company records of the same source.
Cross-source matching is the resolver's job (``vcgraph.resolve``), driven by
``ids`` (shared identifiers such as a Wikidata QID or a domain), then by
normalized name + country.

Record kinds and their fields (``None`` = unknown):

firm        key, name, country, city, website, type_hint, founded, aum_usd, ids,
            aliases (other names the same firm files under)
company     key, name, domain, country, city, category, founded,
            funding_total_usd, ids
investment  firm_key, company_key, date, round_type, round_code,
            round_amount_usd, round_key, lead
outcome     company_key, status, as_of, date, basis, detail, url
fund        key, firm_key, name, vintage, size_usd, fund_type, ids

Every record also carries ``kind`` and ``source``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable, Iterator

ROOT = Path(__file__).resolve().parent.parent

# Sources whose terms forbid passing their data on (no redistribution, personal use
# only, or permission first). The index uses them for its statistics; nothing that
# leaves this machine (the database download, the API, the site's company lists)
# carries their records or values.
NOT_REDISTRIBUTED = ("crunchbase2013", "500global", "ef", "plugandplay", "sequoia", "accel")
RAW_DIR = ROOT / "data" / "raw"
STAGING_DIR = ROOT / "data" / "staging"

KINDS = ("firm", "company", "investment", "outcome", "fund")

# What kind of investor this is. Connectors give their best hint; the
# resolver may refine "unknown" from behaviour (e.g. mostly grants).
FIRM_TYPES = (
    "vc", "corporate_vc", "accelerator", "angel_group", "government",
    "university", "lender", "crowdfunding", "private_equity", "sovereign",
    "family_office", "hedge_fund", "bank", "asset_manager", "unknown",
)

ROUND_TYPES = (
    "pre_seed", "seed", "angel", "accelerator", "venture", "private_equity",
    "debt", "grant", "convertible_note", "equity_crowdfunding",
    "product_crowdfunding", "secondary", "post_ipo_equity", "post_ipo_debt",
    "non_equity_assistance", "undisclosed", "unknown",
)

# Company status as of ``as_of``. "closed" means shut down, dissolved,
# bankrupt or liquidated. "presumed_closed" is an inference (see ``basis``).
STATUSES = ("operating", "closed", "acquired", "ipo", "presumed_closed")

# How the status is known: "reported" by the source, or "inferred" by a
# heuristic (e.g. the company's domain no longer resolves).
BASES = ("reported", "inferred")

ID_SCHEMES = (
    "wikidata", "crunchbase", "domain", "sec_cik", "sec_crd", "lei",
    "yc", "uk_companies_house", "permid", "ticker",
)

_FIELDS: dict[str, dict[str, bool]] = {
    # field -> required?
    "firm": {"key": True, "name": True, "country": False, "city": False,
             "website": False, "type_hint": False, "founded": False,
             "aum_usd": False, "ids": False, "aliases": False},
    "company": {"key": True, "name": True, "domain": False, "country": False,
                "city": False, "category": False, "founded": False,
                "funding_total_usd": False, "ids": False, "moved_to": False,
                "forwards_to": False, "checked": False},
    "investment": {"firm_key": True, "company_key": True, "date": False,
                   "round_type": False, "round_code": False,
                   "round_amount_usd": False, "round_key": False,
                   "lead": False},
    "outcome": {"company_key": True, "status": True, "as_of": True,
                "date": False, "basis": True, "detail": False, "url": False},
    "fund": {"key": True, "firm_key": False, "name": True, "vintage": False,
             "size_usd": False, "fund_type": False, "ids": False},
}

_DATE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
_COUNTRY = re.compile(r"^[A-Z]{3}$")


class RecordError(ValueError):
    pass


def validate(rec: dict[str, Any]) -> dict[str, Any]:
    """Check one record against the contract; return it unchanged."""
    kind = rec.get("kind")
    if kind not in _FIELDS:
        raise RecordError(f"unknown kind {kind!r}")
    if not rec.get("source"):
        raise RecordError("missing source")
    fields = _FIELDS[kind]
    extra = set(rec) - set(fields) - {"kind", "source"}
    if extra:
        raise RecordError(f"{kind}: unexpected fields {sorted(extra)}")
    for name, required in fields.items():
        if required and rec.get(name) in (None, ""):
            raise RecordError(f"{kind}: missing {name}")
    for name in ("date", "as_of"):
        v = rec.get(name)
        if v is not None and not _DATE.match(str(v)):
            raise RecordError(f"{kind}: bad {name} {v!r}")
    c = rec.get("country")
    if c is not None and not _COUNTRY.match(c):
        raise RecordError(f"{kind}: country must be ISO alpha-3, got {c!r}")
    if kind == "firm" and rec.get("type_hint") not in (None, *FIRM_TYPES):
        raise RecordError(f"firm: bad type_hint {rec['type_hint']!r}")
    if kind == "investment" and rec.get("round_type") not in (None, *ROUND_TYPES):
        raise RecordError(f"investment: bad round_type {rec['round_type']!r}")
    if kind == "outcome":
        if rec["status"] not in STATUSES:
            raise RecordError(f"outcome: bad status {rec['status']!r}")
        if rec["basis"] not in BASES:
            raise RecordError(f"outcome: bad basis {rec['basis']!r}")
    ids = rec.get("ids")
    if ids is not None:
        if not isinstance(ids, dict):
            raise RecordError("ids must be an object")
        bad = set(ids) - set(ID_SCHEMES)
        if bad:
            raise RecordError(f"unknown id schemes {sorted(bad)}")
    for name in ("founded", "vintage"):
        v = rec.get(name)
        if v is not None and not (isinstance(v, int) and 1600 <= v <= 2100):
            raise RecordError(f"{kind}: bad {name} {v!r}")
    for name in ("aum_usd", "funding_total_usd", "round_amount_usd", "size_usd"):
        v = rec.get(name)
        if v is not None and not (isinstance(v, (int, float)) and v >= 0):
            raise RecordError(f"{kind}: bad {name} {v!r}")
    return rec


class StagingWriter:
    """Write validated records for one source, one JSONL file per kind.

    Usage::

        with StagingWriter("wikidata") as w:
            w.write({"kind": "firm", "key": "Q1", "name": "Acme Ventures"})
    """

    def __init__(self, source: str):
        self.source = source
        self.dir = STAGING_DIR / source
        self.counts = {k: 0 for k in KINDS}
        self._files: dict[str, Any] = {}

    def __enter__(self) -> "StagingWriter":
        self.dir.mkdir(parents=True, exist_ok=True)
        for old in self.dir.glob("*.jsonl"):
            old.unlink()
        return self

    def write(self, rec: dict[str, Any]) -> None:
        rec = {**rec, "source": self.source}
        rec = {k: v for k, v in rec.items() if v is not None}
        validate(rec)
        kind = rec["kind"]
        f = self._files.get(kind)
        if f is None:
            f = self._files[kind] = open(self.dir / f"{kind}.jsonl", "w", encoding="utf-8")
        f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.counts[kind] += 1

    def write_all(self, recs: Iterable[dict[str, Any]]) -> None:
        for r in recs:
            self.write(r)

    def __exit__(self, *exc: Any) -> None:
        for f in self._files.values():
            f.close()
        (self.dir / "_counts.json").write_text(json.dumps(self.counts, indent=2))


def read_staging(source: str, kind: str) -> Iterator[dict[str, Any]]:
    path = STAGING_DIR / source / f"{kind}.jsonl"
    if not path.exists():
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def staged_sources() -> list[str]:
    if not STAGING_DIR.exists():
        return []
    return sorted(p.name for p in STAGING_DIR.iterdir() if p.is_dir())
