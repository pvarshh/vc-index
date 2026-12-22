"""Sequoia Capital portfolio, from https://sequoiacap.com/our-companies.

The site is built with Framer. The "All Companies" list is drawn in the
browser from Framer's CMS, but every company has a server-rendered page
(``/companies/<slug>``, ~440, listed in ``/sitemap.xml``) with the website,
sectors and a "Milestones" block: "Founded 2009", "Partnered 2011" (the year
Sequoia invested) and, for exits, "IPO 2020" or "Acquired 2014". The
connector reads the sitemap and then each company page (~440 gzip requests,
at least 1 s apart; resumable). Pages are stored with scripts, styles and SVG
removed.

Status mapping (stated by Sequoia, as of the fetch date): an "IPO" / "Direct
Listing" / "SPAC" milestone -> ipo, "Acquired" / "Merged" -> acquired, with
the milestone year as the outcome date; of two exits, the first. Companies without an exit milestone
get no outcome: the page does not say they are operating. No entry stage is
given, so investments have round_type "unknown".

Terms: robots.txt allows everything. The legal page
(https://sequoiacap.com/legal) says nothing about automated access; it grants
no license to site content beyond downloading it "for your own personal
information".
"""

from __future__ import annotations

import gzip
import html
import http.client
import re
import shutil
import time
import urllib.error
from typing import Any

from ..normalize import domain
from ..records import RAW_DIR, StagingWriter
from . import _portfolio as P

SOURCE = "sequoia"
BASE = "https://sequoiacap.com"
URL = BASE + "/our-companies"
META = {
    "name": "Sequoia Capital portfolio",
    "url": URL,
    "license": ("No explicit license; public portfolio pages (legal terms at "
                "https://sequoiacap.com/legal grant personal use only)"),
    "as_of": P.fetched_or_live(SOURCE),
}

FIRM_KEY = "sequoia"
_RAW = RAW_DIR / SOURCE
_PAGES = _RAW / "companies"
_SITEMAP = BASE + "/sitemap.xml"
_COMPANY_URL = re.compile(r"<loc>\s*(https://sequoiacap\.com/companies/([A-Za-z0-9_-]+))/?\s*</loc>")

_STRIP_BLOCKS = re.compile(r"(?is)<(script|style|svg)\b[^>]*>.*?</\1>")
_STRIP_ATTRS = re.compile(r'\s(?:class|style|dir|data-framer-[a-z-]+|data-styles-preset)="[^"]*"')
_MILESTONE = re.compile(r"^([A-Za-z][A-Za-z &/.-]*?)\s+((?:18|19|20)\d{2})$")
_DOMAIN_TEXT = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(/\S*)?$", re.I)
_EXIT = {"ipo": "ipo", "direct listing": "ipo", "spac": "ipo", "public": "ipo",
         "acquired": "acquired", "merged": "acquired", "merger": "acquired"}


def _get(url: str, tries: int = 5) -> bytes:
    """P.get with gzip (pages shrink ~6x), retrying truncated / dropped
    responses (vcgraph.http retries only HTTP errors and URLError, not
    http.client.IncompleteRead)."""
    for attempt in range(tries):
        try:
            body = P.get(url, headers={"Accept-Encoding": "gzip"})
            return gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
        except (http.client.HTTPException, ConnectionError, EOFError, gzip.BadGzipFile) as e:
            if attempt == tries - 1:
                raise
            print(f"  retry {url}: {type(e).__name__}", flush=True)
            time.sleep(5 * (attempt + 1))
    raise AssertionError("unreachable")


def _trim(body: bytes) -> str:
    s = body.decode("utf-8", "replace")
    return _STRIP_ATTRS.sub("", _STRIP_BLOCKS.sub("", s))


def fetch(refresh: bool = False) -> None:
    if (_RAW / "_fetched.json").exists() and not refresh:
        return
    if refresh and _PAGES.exists():
        shutil.rmtree(_PAGES)
    (_RAW / "_fetched.json").unlink(missing_ok=True)
    _PAGES.mkdir(parents=True, exist_ok=True)
    sitemap = _get(_SITEMAP)
    (_RAW / "sitemap.xml").write_bytes(sitemap)
    slugs = dict.fromkeys(m.group(2) for m in _COMPANY_URL.finditer(sitemap.decode("utf-8", "replace")))
    if not slugs:
        raise RuntimeError(f"{_SITEMAP}: no /companies/ URLs")
    for slug in slugs:  # resumable: pages already saved are kept
        f = _PAGES / f"{slug}.html"
        if f.exists():
            continue
        try:
            body = _get(f"{BASE}/companies/{slug}")
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):  # listed in the sitemap but gone
                continue
            raise
        tmp = f.with_suffix(".part")
        tmp.write_text(_trim(body), encoding="utf-8")
        tmp.replace(f)
    P.mark_fetched(SOURCE, endpoint=_SITEMAP, pages=f"{BASE}/companies/<slug>",
                   companies=len(slugs))


def _text(s: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def _section(page: str, heading: str) -> str:
    """HTML between <h2>heading</h2> and the next <h2>."""
    m = re.search(r"<h2[^>]*>\s*" + heading + r"\s*</h2>(.*?)(?=<h2[^>]*>|$)", page, re.S | re.I)
    return m.group(1) if m else ""


def _company(slug: str, page: str) -> dict[str, Any]:
    t = re.search(r"<title>(.*?)</title>", page, re.S)
    name = re.sub(r"\s*\|\s*Sequoia Capital\s*$", "", _text(t.group(1)) if t else "").strip()
    website = None
    for href, inner in re.findall(r'<a\b[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', page, re.S):
        if _DOMAIN_TEXT.match(_text(inner)):
            website = html.unescape(href)
            break
    cats = [_text(c) for c in re.findall(r'<a\b[^>]*href="[^"]*our-companies\?categories=[^"]*"[^>]*>(.*?)</a>',
                                         page, re.S)]
    milestones: dict[str, int] = {}
    for p in re.findall(r"<p\b[^>]*>(.*?)</p>", _section(page, "Milestones"), re.S):
        m = _MILESTONE.match(_text(p))
        if m:
            milestones.setdefault(m.group(1).strip().lower(), int(m.group(2)))
    return {"slug": slug, "name": name, "website": website,
            "categories": list(dict.fromkeys(c for c in cats if c)), "milestones": milestones}


def companies() -> list[dict[str, Any]]:
    return [_company(f.stem, f.read_text(encoding="utf-8", errors="replace"))
            for f in sorted(_PAGES.glob("*.html"))]


def parse() -> dict[str, int]:
    as_of = P.fetched_on(SOURCE)
    with StagingWriter(SOURCE) as w:
        w.write({"kind": "firm", "key": FIRM_KEY, "name": "Sequoia Capital", "website": BASE,
                 "type_hint": "vc", "country": "USA", "city": "Menlo Park",
                 "founded": 1972, "ids": {"domain": "sequoiacap.com"}})
        for c in companies():
            if not c["name"]:
                continue
            key, ms = c["slug"], c["milestones"]
            dom = domain(c["website"])
            founded = ms.get("founded")
            w.write({"kind": "company", "key": key, "name": c["name"], "domain": dom,
                     "category": "; ".join(c["categories"]) or None,
                     "founded": founded if founded and 1800 <= founded <= 2100 else None,
                     "ids": {"domain": dom} if dom else None})
            partnered = ms.get("partnered")
            w.write({"kind": "investment", "firm_key": FIRM_KEY, "company_key": key,
                     "date": str(partnered) if partnered else None, "round_type": "unknown"})
            exits = [(label, year) for label, year in ms.items() if label in _EXIT]
            # the first exit is the investors' exit (Kayak's 2012 IPO, not its
            # 2013 sale); one dated before Sequoia partnered is a slip on the page
            valid = [e for e in exits if not partnered or e[1] >= partnered] or exits
            if exits:
                label, year = min(valid, key=lambda e: e[1])
                w.write({"kind": "outcome", "company_key": key, "status": _EXIT[label],
                         "as_of": as_of, "basis": "reported", "date": str(year),
                         "detail": "; ".join(f"{l.title() if l != 'ipo' else 'IPO'} {y}"
                                             for l, y in exits),
                         "url": f"{BASE}/companies/{key}"})
        return w.counts
