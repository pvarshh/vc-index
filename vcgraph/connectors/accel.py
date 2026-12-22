"""Accel portfolio, from https://www.accel.com/companies.

The page is a Next.js app over a Sanity CMS. It renders the first ~200 of its
~790 companies and loads the rest through a Next.js server action. The
content comes from Accel's Sanity dataset (project ``458oembh``, dataset
``production``), which is publicly readable through Sanity's API CDN, so one
GROQ query returns every company document. Documents marked ``archived`` are
not shown on the site and are skipped.

Each company has a slug, website, headquarters, sectors, the year (or date)
Accel first invested, the entry round ("seed" / "series-a") or the stage of
the investing fund ("Early Stage" / "Late Stage"), and status fields behind
the page's "Current Status" filter (Active / Acquired / IPO):
``currentStatus`` (true = active) and ``firstExitType`` / ``secondaryExitType``
("Acquired", "IPO", "SPAC") with short descriptions ("by Microsoft",
"NASDAQ: TEAM").

Status mapping (stated by Accel, as of the fetch date): the first exit type
(Acquired -> acquired; IPO / SPAC -> ipo) wins, since that is when Accel's
fund could sell (Cloudera's IPO, not its later buyout); otherwise
``currentStatus`` true -> operating. A company with neither gets no outcome.
No exit dates.

Terms: accel.com robots.txt disallows only /admin/ and /api/ (neither used).
The terms (https://privacy.accel.com/policies, "Legal Terms & Disclosures")
say nothing about automated access; they allow downloading extracts for
personal reference and forbid public or commercial use of site materials
without a license.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from ..normalize import domain
from ..records import RAW_DIR, StagingWriter
from . import _portfolio as P

SOURCE = "accel"
BASE = "https://www.accel.com"
URL = BASE + "/companies"
META = {
    "name": "Accel portfolio",
    "url": URL,
    "license": ("No explicit license; public portfolio (site terms at "
                "https://privacy.accel.com/policies allow personal reference only)"),
    "as_of": P.fetched_or_live(SOURCE),
}

FIRM_KEY = "accel"
_RAW = RAW_DIR / SOURCE
_FILE = _RAW / "companies.json"
_ENDPOINT = "https://458oembh.apicdn.sanity.io/v2024-01-01/data/query/production"
_QUERY = """*[_type == "company"] | order(name asc) {
  _id, _updatedAt, name, "slug": slug.current, websiteUrl, archived, currentStatus,
  firstExitType, firstExitDescription, secondaryExitType, secondExitDescription,
  firstInvestDate, initialInvestmentType, "initialInvestment": initialInvestment->name,
  "investmentStages": investmentStages[]->name, "region": region->name,
  "sectors": sectors[]->name, headquarters, location, sfdcHeadquarters, originCity,
  "office": accelOffice->displayName
}"""

_ROUND_TYPE = {"seed": ("seed", None), "series-a": ("venture", "A")}
# Fund stage when the entry round is not given. Accel's late-stage funds invest
# in late venture rounds, not buyouts, so both map to "venture".
_STAGE = {"early stage": "venture", "late stage": "venture"}

# States / regions that appear as the last part of headquarters strings.
_SUBDIVISIONS = {
    "karnataka": "IND", "maharashtra": "IND", "haryana": "IND", "delhi": "IND",
    "new delhi": "IND", "tamil nadu": "IND", "telangana": "IND", "uttar pradesh": "IND",
    "gujarat": "IND", "west bengal": "IND", "kerala": "IND", "rajasthan": "IND",
    "national capital territory of delhi": "IND", "ncr": "IND",
    "ontario": "CAN", "quebec": "CAN", "british columbia": "CAN", "alberta": "CAN",
    "ile-de-france": "FRA", "île-de-france": "FRA", "bavaria": "DEU", "berlin": "DEU",
    "hamburg": "DEU", "new south wales": "AUS", "victoria": "AUS", "nsw": "AUS",
    "central region": "SGP", "tel aviv": "ISR", "tel aviv district": "ISR",
    "central district": "ISR", "jerusalem": "ISR", "stockholm county": "SWE",
    "community of madrid": "ESP", "catalonia": "ESP", "lombardy": "ITA",
    "north holland": "NLD", "noord-holland": "NLD", "zurich": "CHE", "dublin": "IRL",
    "greater london": "GBR", "jakarta": "IDN", "dki jakarta": "IDN",
    "on": "CAN", "qc": "CAN", "bc": "CAN", "distrito federal": "MEX",
    "ciudad de mexico": "MEX", "sao paulo": "BRA", "são paulo": "BRA",
    "stockholms lan": "SWE", "stockholms län": "SWE", "moscow city": "RUS",
    "bayern": "DEU", "baden-wurttemberg": "DEU", "baden-württemberg": "DEU",
    "lombardia": "ITA", "akershus": "NOR", "region metropolitana": "CHL",
    "guangdong": "CHN", "jawa barat": "IDN", "vilniaus apskritis": "LTU",
    "madrid": "ESP", "zug": "CHE", "hamerkaz": "ISR", "east sussex": "GBR",
    "southern finland": "FIN", "dubai": "ARE", "vojvodina": "SRB",
    "hlavni mesto praha": "CZE", "valle del cauca": "COL", "budapest": "HUN",
    "wiltshire": "GBR", "schaffhausen": "CHE",
}
_TBILISI = {"tbilisi", "batumi", "kutaisi"}


def fetch(refresh: bool = False) -> None:
    if _FILE.exists() and (_RAW / "_fetched.json").exists() and not refresh:
        return
    data = P.get_json(_ENDPOINT, {"query": _QUERY})
    rows = data.get("result")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"{_ENDPOINT}: unexpected response {str(data)[:200]}")
    P.save_json(_FILE, data)
    P.mark_fetched(SOURCE, endpoint=_ENDPOINT, query=_QUERY, page=URL)


def _s(v: Any) -> str:
    return " ".join(v.split()) if isinstance(v, str) else ""


def _parse_loc(raw: Any) -> tuple[str | None, str | None]:
    loc = _s(raw)
    if not loc or loc.upper() in ("#N/A", "N/A"):
        return None, None
    parts = [p.strip() for p in loc.replace(";", ",").split(",") if p.strip()]
    if len(parts) >= 2 and parts[-1].lower() == "georgia":
        return parts[0], ("GEO" if parts[0].lower() in _TBILISI else "USA")
    city, iso = P.split_location(loc)
    if iso is None:
        for part in reversed(parts[1:] or parts):
            iso = P.country(part) or _SUBDIVISIONS.get(part.lower())
            if iso:
                break
        city = parts[0] if parts else None
    if city and (P.country(city) or city.upper() in ("SF", "USA")):
        city = None  # 'Singapore, Central Region' -> no city
    return city, iso


def _place(*candidates: Any) -> tuple[str | None, str | None]:
    """(city, ISO3 country): headquarters first, gaps filled from the other fields."""
    city = iso = None
    for raw in candidates:
        c, i = _parse_loc(raw)
        if iso is not None and i != iso:
            continue  # a different place: don't mix its city into this one
        city, iso = city or c, iso or i
        if city and iso:
            break
    return city, iso


def _date(v: Any) -> str | None:
    s = _s(v)
    if re.fullmatch(r"\d{4}", s) and 1950 <= int(s) <= 2100:
        return s
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31 and 1950 <= y <= 2100:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.match(r"(\d{4})-(\d{2})(?:-(\d{2}))?", s)
    if m and 1950 <= int(m.group(1)) <= 2100:
        return m.group(0)
    return None


def _round(c: dict[str, Any]) -> tuple[str, str | None]:
    t = _s(c.get("initialInvestmentType")).lower()
    if t in _ROUND_TYPE:
        return _ROUND_TYPE[t]
    stage = _s(c.get("initialInvestment")).lower()
    return _STAGE.get(stage, "unknown"), None


def _exit_status(kind: str) -> str | None:
    k = kind.lower()
    if k.startswith("acquired") or k in ("m&a", "merged", "merger"):
        return "acquired"
    if k in ("ipo", "spac", "direct listing", "public"):
        return "ipo"
    return None


def _outcome(c: dict[str, Any]) -> tuple[str, str] | None:
    exits = [(_s(c.get("firstExitType")), _s(c.get("firstExitDescription"))),
             (_s(c.get("secondaryExitType")), _s(c.get("secondExitDescription")))]
    exits = [(k, d) for k, d in exits if k]
    detail = "; ".join(f"{k} {d}".strip() for k, d in exits)
    for kind, _ in exits:  # the first exit is the investors' exit
        status = _exit_status(kind)
        if status:
            return status, detail[:120]
    if c.get("currentStatus") is True:
        return "operating", "Active"
    return None


def _names(v: Any) -> list[str]:
    return [_s(x) for x in v or [] if _s(x)] if isinstance(v, list) else []


def parse() -> dict[str, int]:
    as_of = P.fetched_on(SOURCE)
    rows = P.load_json(_FILE)["result"]
    with StagingWriter(SOURCE) as w:
        w.write({"kind": "firm", "key": FIRM_KEY, "name": "Accel", "website": BASE,
                 "type_hint": "vc", "country": "USA", "city": "Palo Alto",
                 "founded": 1983, "ids": {"domain": "accel.com"}})
        seen: set[str] = set()
        for c in rows:
            if c.get("archived") is True:
                continue
            key = _s(c.get("slug")) or c["_id"]
            name = _s(c.get("name"))
            if not name or key in seen:
                continue
            seen.add(key)
            dom = domain(_s(c.get("websiteUrl")))
            city, iso = _place(c.get("headquarters"), c.get("sfdcHeadquarters"),
                               c.get("location"), c.get("originCity"))
            w.write({
                "kind": "company", "key": key, "name": name, "domain": dom,
                "country": iso, "city": city,
                "category": "; ".join(dict.fromkeys(_names(c.get("sectors")))) or None,
                "ids": {"domain": dom} if dom else None,
            })
            rtype, rcode = _round(c)
            w.write({"kind": "investment", "firm_key": FIRM_KEY, "company_key": key,
                     "date": _date(c.get("firstInvestDate")),
                     "round_type": rtype, "round_code": rcode})
            out = _outcome(c)
            if out:
                w.write({"kind": "outcome", "company_key": key, "status": out[0],
                         "as_of": as_of, "basis": "reported", "detail": out[1] or None,
                         "url": f"{URL}/{urllib.parse.quote(key)}" if c.get("slug") else None})
        return w.counts
