"""Venture firms' own portfolio pages, today and in the Wayback Machine.

Firms list the companies they back on their websites, and quietly drop the
ones that die. This connector finds each firm's portfolio page, reads it, then
reads one archived copy per year from the Internet Archive, and keeps every
company the firm ever listed. A company's investment is dated by the first
year it appeared on the page (an upper bound on when the firm invested), and
only when the firm's page has archived history to date it against.

Seeds are the hand-picked firms in data/curated/portfolios.json (with
portfolio URLs or site adapters where known) plus every firm website other
sources have already staged. Firms with their own connector are skipped.

Environment knobs, for targeted runs:
  VCGRAPH_PORTFOLIO_ONLY=a.com,b.vc   crawl only these firm domains
  VCGRAPH_PORTFOLIO_LIMIT=200         crawl at most this many new sites
  VCGRAPH_WAYBACK=0                   skip the archive phase
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

from ..http import read_capped, request, user_agent
from ..normalize import domain as _norm_domain, name_key
from ..records import NOT_REDISTRIBUTED, ROOT, StagingWriter, read_staging, staged_sources
from ._portfolio import load_json, mark_fetched, raw_dir, robots_allows, save_json
from .websites import _PARK_HOSTS

SOURCE = "portfolios"
ORDER = 90  # after every source whose firm websites seed the crawl
SEEDS_PATH = ROOT / "data" / "curated" / "portfolios.json"
META = {
    "name": "Venture firm portfolio pages",
    "url": "https://web.archive.org/",
    "license": "Facts read from firms' public websites and Internet Archive copies",
    "as_of": "live",
    "description": "Companies each firm lists on its own portfolio page, now or in any yearly archived copy.",
}

# property managers (some file their funds as venture capital): their "portfolio" lists buildings
_PROPERTY = re.compile(r"\b(multi-?family|real estate|realty|propert(y|ies)|apartments?|reit|housing|"
                       r"self[- ]storage|land services|homes)\b", re.I)
SKIP_TYPES = {"corporate_vc", "lender", "bank", "government", "university", "crowdfunding",
              "hedge_fund", "asset_manager"}
MIN_COMPANIES = 5
MAX_UNCURATED = 3000
# Sites of firms whose own terms forbid passing their portfolio on: their dedicated
# connectors (sequoia, accel, global500, ef, plugandplay) read them under those
# terms, and this crawl, whose output is redistributed, leaves them alone.
RESTRICTED_SITES = {"sequoiacap.com", "accel.com", "500.co", "joinef.com", "plugandplaytechcenter.com"}
INCUMBENT_BEFORE = 1990  # founded before this and never venture-funded: an acquirer, client or partner
WB_CAPTURES = 4  # archived copies per portfolio page
MAX_DETAIL = 300
MAX_PAGES = 15
SITE_WORKERS = 160  # one host per worker, so each site still sees one request at a time

_PORTFOLIO_PATH = re.compile(r"portfolio|compan(y|ies)|investments?|startups|founders|backed|our-?work", re.I)
_PORTFOLIO_TEXT = re.compile(r"^\s*(our\s+)?(portfolio|companies|investments|startups|founders)\s*$", re.I)
_GUESSES = ("/portfolio", "/companies", "/portfolio-companies", "/investments", "/our-portfolio")
_SLD2 = {"co.uk", "org.uk", "ac.uk", "com.au", "net.au", "co.in", "com.br", "co.jp", "co.il",
         "com.sg", "co.za", "com.cn", "com.mx", "co.nz", "com.tr", "co.kr", "com.hk", "com.tw",
         "com.ar", "com.co", "com.my", "com.ph", "com.vn", "co.id", "com.ng", "co.ke", "com.eg",
         "com.pk", "com.sa", "com.pe", "com.cl", "com.ua", "co.th"}
# Hosting platforms: the company is the subdomain, not the platform.
_HOSTED = {"webflow.io", "vercel.app", "netlify.app", "github.io", "herokuapp.com",
           "framer.website", "framer.ai", "framer.app", "carrd.co", "notion.site",
           "wixsite.com", "myshopify.com", "typedream.app", "super.site", "softr.app",
           "bubbleapps.io", "replit.app", "web.app", "firebaseapp.com", "pages.dev",
           "workers.dev", "squarespace.com", "webflow.com"}
# Never portfolio companies: social, press, platforms, tooling, job boards.
_STOP = set("""
twitter.com x.com linkedin.com lnkd.in facebook.com fb.com instagram.com youtube.com youtu.be
tiktok.com threads.net bsky.app reddit.com pinterest.com discord.gg discord.com t.me telegram.me
telegram.org mastodon.social warpcast.com medium.com substack.com beehiiv.com ghost.io github.com
gitlab.com crunchbase.com angel.co angellist.com wellfound.com pitchbook.com cbinsights.com
dealroom.co tracxn.com techcrunch.com bloomberg.com wsj.com nytimes.com forbes.com
businessinsider.com reuters.com ft.com cnbc.com axios.com fortune.com venturebeat.com wired.com
theverge.com theinformation.com prnewswire.com businesswire.com globenewswire.com google.com
goo.gl g.co apple.com spotify.com soundcloud.com vimeo.com calendly.com typeform.com docsend.com
carta.com wikipedia.org wikimedia.org sec.gov webflow.com wix.com squarespace.com wordpress.com
wordpress.org framer.com hubspot.com hsforms.com hs-sites.com mailchimp.com list-manage.com
eventbrite.com lu.ma zoom.us bit.ly ow.ly buff.ly tinyurl.com linktr.ee cloudflare.com
jquery.com gstatic.com googleapis.com googletagmanager.com google-analytics.com amazonaws.com
cloudfront.net typekit.net gravatar.com greenhouse.io lever.co ashbyhq.com workable.com getro.com
getro.org consider.co breezy.hr bamboohr.com recruitee.com notion.so airtable.com forms.gle
onetrust.com cookiebot.com termly.io iubenda.com anchor.fm buzzsprout.com libsyn.com
simplecast.com transistor.fm feedburner.com eepurl.com convertkit.com microsoft.com amazon.com
w3.org schema.org openvc.app signal.nfx.com techstars.com ycombinator.com
creativecommons.org vc-mapping.com
""".split())
_BAD_NAME = re.compile(r"^((visit|view|go to|open|explore|see|read|learn|click|discover|check)( the| their| our| it)?"
                       r"( more| site| website| page| company| company site| profile| here| more here| out| portfolio| community)?(['’]s)?|"
                       r"website|site|more|link|go|details|homepage|info|more info(rmation)?|know more|read more|"
                       r"(website|text|page|web) ?link|link complete box|anchor icon|arrow( right| left)?|arrow_forward|"
                       r"picture|image|photo|company|portfolio( company)?|client|industry|acquired by|shut ?down|"
                       r"visitar( web| sitio| site)?|en savoir plus|lees meer|zur webseite|mehr erfahren|saiba mais|"
                       r"conheça a startup|ver más|scopri di più|바로가기|홈페이지|进入官网|访问官网|官网|\d{4}|[\W_]*)\W*$", re.I)

# card labels that sit inside the link: a stage, a status or a sector, not a name
_LABEL = re.compile(r"^(pre-?seed|seed|series [a-h]\+?|growth|ipo|public|active|current|exited|exit|acquired|"
                    r"realized|unrealized|fintech|saas|b2b|b2c|healthcare|health|crypto|web3|ai|climate|"
                    r"consumer|enterprise|deep ?tech|bio|biotech|marketplace|fund [ivx0-9]+|.)$", re.I)


# links planted on a hacked page: search phrases or spam offers, not company names
_SPAM_WORDS = re.compile(r"\b(casino|viagra|cialis|levitra|essays?|dissertation|replica|followers|payday|"
                         r"porn|escort|buy (cheap|now|online)|watch online|free download|"
                         r"togel|toto|judi|gacor|dominoqq|bandarq|sbobet|situs|slot online|poker online)\b", re.I)
_SPAM_CJK = re.compile(r"竞猜|直播|博彩|彩票|赌|棋牌|投注|开户|娱乐城|买球")


def spam_link(name: str, d: str) -> bool:
    """True for anchor text no portfolio page would use for a company: a spam offer, or a
    lowercase search phrase of several words that shares nothing with the link's domain."""
    name = (name or "").strip()
    if _SPAM_WORDS.search(name) or _SPAM_CJK.search(name):
        return True
    words = re.findall(r"\w+", name)
    if len(words) < 2 or name != name.lower():
        return False
    label = d.split(".")[0].replace("-", "").lower()
    return not any(len(w) >= 3 and (w in label or label in w) for w in words)


def domain_name(d: str) -> str:
    return d.split(".")[0].replace("-", " ").title()


_IMAGE_NAME = re.compile(r"\.(png|jpe?g|gif|svg|webp)\b|\blogo\b|^(img|image|dsc|screenshot)[\W_]", re.I)


def good_name(name: str, d: str) -> str:
    name = (name or "").strip()
    bad = (not name or _LABEL.match(name) or _BAD_NAME.match(name) or _IMAGE_NAME.search(name)
           or _EXIT_LABEL.match(name) or re.match(r"^\(?(nasdaq|nyse|lse|tsx|asx|coin)\s*:", name, re.I))
    return domain_name(d) if bad else name


def names_domain(name: str, d: str) -> bool:
    """Could the card's name be the linked site's? They share a word, one holds the
    other, the spelling is close ('Appellis', apellis.com) or the initials spell the
    domain. A card naming one company and linking another is an acquirer's, a
    partner's or a client's link ('Apple Tree' -> jnj.com), so it is left out.
    A name in a script without Latin letters can't be compared and is kept."""
    import difflib
    import unicodedata
    if any(ord(ch) > 0x2fff for ch in name):
        return True
    label = re.sub(r"[^a-z0-9]", "", d.split(".")[0].lower())
    words = re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower())
    cn = "".join(words)
    if len(cn) < 2 or len(label) < 2 or name == domain_name(d):
        return True
    if cn in label or label in cn:
        return True
    if any(len(w) >= 3 and (w in label or label in w) for w in words):
        return True
    if len(words) >= 2 and label.startswith("".join(w[0] for w in words)):
        return True
    return difflib.SequenceMatcher(None, cn, label).ratio() >= 0.8


def label_cards(cards: dict[str, str]) -> set[str]:
    """Domains whose card text is a label, not the company's name: text shared by
    three or more cards ('Go to Project', 'world', a sector), or every card on a
    page where most texts fit no link (sectors, cities, deal sizes). The link
    names the company there; a mismatch elsewhere on a page of real names is an
    acquirer's or partner's link."""
    names = {d: (json.loads(n)["name"] if n.startswith("{") else n).strip()
             for d, n in cards.items() if not d.startswith("name:")}
    repeated = Counter(n.lower() for n in names.values())
    out = {d for d, n in names.items() if repeated[n.lower()] >= 3 or re.fullmatch(r"[\d\s.,$€£%+#-]+", n)}
    rest = {d: n for d, n in names.items() if d not in out}
    misfits = sum(not names_domain(good_name(n, d), d) for d, n in rest.items())
    if rest and misfits > 0.5 * len(rest):
        out |= set(rest)
    return out


def clean_names(names: dict[str, str], firm: str) -> dict[str, str]:
    """Anchor text that labels three or more companies on one page is a button
    ("Visit site", "바로가기"), and the firm's own name is its logo: name those
    companies from their domains instead."""
    count = Counter(n.casefold() for n in names.values())
    fk = name_key(firm)
    return {d: domain_name(d) if count[n.casefold()] >= 3 or (fk and name_key(n) == fk) else n
            for d, n in names.items()}


# A page of members, clients, partners or posts lists other organizations, not investments.
_NOT_PORTFOLIO = re.compile(r"member|client|customer|sponsor|supporter|alumni|mentor|team|people|press|"
                            r"news|blog|jobs|careers|events?\b", re.I)
_NOT_PORTFOLIO_SOFT = re.compile(r"partner|network|ecosystem|communit|friends|brands|products|subsidiar|"
                                 r"businesses", re.I)


def portfolio_path(url: str) -> bool:
    """Whether a page's path could be a portfolio: not a members, clients or news
    page ('/member-companies'), and not a partners page unless it names companies
    or investments ('/partner-companies' is a portfolio, '/partnerships' isn't)."""
    path = urllib.parse.urlsplit(url[url.lower().find("http"):] if "http" in url.lower() else url).path
    if _NOT_PORTFOLIO.search(path):
        return False
    return not _NOT_PORTFOLIO_SOFT.search(path) or bool(_PORTFOLIO_PATH.search(path))


def page_host(url: str) -> str | None:
    """Registrable host of a page key ('wayback:2023...:https://x.com/' included)."""
    i = url.lower().find("http")
    return registrable(urllib.parse.urlsplit(url[i:] if i >= 0 else url).hostname)


MIN_KNOWN = 0.05       # share of a page's companies that other sources record a round in
EXIT_MAX_SHARE = 0.65  # a page marking more of its companies exited than this marks them all
EXIT_MIN_MARKS = 8


def plausible_exits(exits: dict, listed: int) -> bool:
    """A page that marks nearly every company 'Public' or 'Acquired' has a filter
    or section label on every card, not one exit per company."""
    return len(exits) < EXIT_MIN_MARKS or len(exits) <= EXIT_MAX_SHARE * listed


FULL_COPY = 0.7     # an earlier copy this big next to the later listing showed the whole portfolio
MAX_GAP_YEARS = 2   # between that copy and the one that first shows the company


def entry_year(seen: str | None, sizes: dict[str, int], live: int, year_now: int) -> int | None:
    """The year a company was added to the firm's page, when an earlier full copy
    of the page lacked it: (seen) the capture it first appears in, or None if it
    is only on today's page. A company that was on the first copy we have, or
    after a gap too long to date, returns None."""
    before = [ts for ts in sizes if seen is None or ts < seen]
    if not before:
        return None
    prev = max(before)
    later_size, later_year = (sizes[seen], int(seen[:4])) if seen else (live, year_now)
    if later_year - int(prev[:4]) > MAX_GAP_YEARS or sizes[prev] < FULL_COPY * later_size:
        return None
    return later_year if seen else min(int(prev[:4]) + 1, year_now)


def venture_domains() -> set[str]:
    """Domains of companies other sources record a funding round in: the test of
    whether a crawled page lists startups at all, rather than members, clients,
    a corporation's own brands or a buyout firm's holdings."""
    return known_domains()[0]


FOUNDED_SLACK = 2  # years between founding and the first copy listing it that still date the deal


def known_domains() -> tuple[set[str], set[str], dict[str, int]]:
    """(venture, incumbent): domains other sources record a funding round in, and
    those of established companies no source records one in: founded before
    INCUMBENT_BEFORE, or listed on an exchange and founded before 2000. AT&T, 3M,
    McDonald's on a page are a firm's partners, clients or acquirers, not its bets.
    A listed company founded later, or in an unknown year, may be one the firm
    backed before its IPO (Braze, Edgewise), so it stays."""
    venture: set[str] = set()
    founded: dict[str, int] = {}
    listed: set[str] = set()
    for src in staged_sources():
        if src in (SOURCE, "dns_liveness", "websites", "sec_acquisitions", "curated") or src in NOT_REDISTRIBUTED:
            continue  # derived copies, and sources whose records (founding years included) may not pass on
        dom = {}
        for c in read_staging(src, "company"):
            d = registrable(c.get("domain") or (c.get("ids") or {}).get("domain"))
            if d:
                dom[c["key"]] = d
                f = c.get("founded")
                if isinstance(f, int) and f > 1600:
                    founded[d] = min(founded.get(d, f), f)
                if (c.get("ids") or {}).get("ticker"):
                    listed.add(d)
        for i in read_staging(src, "investment"):
            d = dom.get(i.get("company_key"))
            if d:
                venture.add(d)
    incumbent = {d for d, y in founded.items() if y < INCUMBENT_BEFORE or (y < 2000 and d in listed)}
    return venture, incumbent - venture, founded


def duplicate_sites(hosts: dict[str, set[str]], curated: set[str]) -> set[str]:
    """Seeds whose portfolio pages sit on a host another seed's pages also use:
    a firm that moved to a sister firm's site, or one site shared by several
    funds. The page belongs to a curated seed, else to the seed whose own domain
    hosts it; with no such owner, to none of them."""
    by_host: dict[str, set[str]] = {}
    for sd, hs in hosts.items():
        for h in hs:
            by_host.setdefault(h, set()).add(sd)
    out = set()
    for h, sds in by_host.items():
        if len(sds) < 2:
            continue
        keep = (sds & curated) or ({h} & sds)
        out |= sds - keep
    return out


_lock = threading.Lock()


# --- seeds --------------------------------------------------------------------

def registrable(host: str | None) -> str | None:
    """'app.acme.co.uk' -> 'acme.co.uk'; keeps the subdomain on hosting platforms."""
    d = _norm_domain(host)
    if not d:
        return None
    labels = d.split(".")
    n = 3 if ".".join(labels[-2:]) in _SLD2 else 2
    base = ".".join(labels[-n:])
    if base in _HOSTED:
        return ".".join(labels[-(n + 1):]) if len(labels) > n else None
    return base


def _seed_sources(open_only: bool) -> list[str]:
    """Sources whose firm records seed the crawl: never a derived one, and with
    open_only, never one whose records may not be passed on (a seed's name,
    website, country and ids are copied into this source's firm record)."""
    return [s for s in staged_sources()
            if s not in (SOURCE, "dns_liveness", "websites", "sec_acquisitions", "curated")
            and not (open_only and s in NOT_REDISTRIBUTED)]


def restricted_seeds(open_seeds: dict[str, dict]) -> set[str]:
    """Firm domains only a restricted source gives: a site crawled from such a seed
    before stages nothing now."""
    out = set()
    for src in _seed_sources(open_only=False):
        if src not in NOT_REDISTRIBUTED:
            continue
        for f in read_staging(src, "firm"):
            d = registrable(f.get("website") or (f.get("ids") or {}).get("domain"))
            if d and d not in open_seeds:
                out.add(d)
    return out


def seeds() -> dict[str, dict]:
    """Firm domain -> seed. Curated seeds first, then every staged firm website from
    a source whose records may be passed on."""
    out: dict[str, dict] = {}
    if SEEDS_PATH.exists():
        for s in load_json(SEEDS_PATH):
            d = registrable(s["website"])
            if d:
                out[d] = {**s, "domain": d, "curated": True}
    # Firms with their own connector are crawled too: the connector reads today's
    # listing, but only this crawl reads the archived copies of the firm's page,
    # which date its listings and show what it took down.
    for d in RESTRICTED_SITES:
        out.pop(d, None)
    for src in _seed_sources(open_only=True):
        firms = list(read_staging(src, "firm"))
        weight = Counter(i.get("firm_key") for i in read_staging(src, "investment"))
        for f in firms:
            if f.get("type_hint") in SKIP_TYPES or _PROPERTY.search(f.get("name") or ""):
                continue
            d = registrable(f.get("website") or (f.get("ids") or {}).get("domain"))
            if not d or d in out or d in RESTRICTED_SITES:
                continue
            ids = {k: v for k, v in (f.get("ids") or {}).items() if k in ("crunchbase", "wikidata", "sec_crd")}
            out[d] = {"firm": f["name"], "website": f.get("website") or f"https://{d}", "domain": d,
                      "country": f.get("country"), "type": f.get("type_hint"), "ids": ids,
                      "weight": weight[f.get("key")]}
    return out


# --- HTML -----------------------------------------------------------------------

class _Links(HTMLParser):
    """Anchors with their text, image alt and whether they sit in page chrome."""
    CHROME = ("header", "nav", "footer")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.open = Counter()
        self.cur: dict | None = None
        self.links: list[dict] = []
        self.title = ""
        self._in_title = False
        self.heading = ""          # the latest section heading: "Acquired", "IPOs", ...
        self._h: list[str] | None = None
        self._stack: list[str] = []   # the elements open now
        self._hidden: list[int] = []  # stack depths of the open elements the page hides
        self._h_hidden = False

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
    # elements a new one of the same kind closes: <li>a<li>b
    SELF_CLOSING = {"li", "p", "dt", "dd", "tr", "td", "th", "option"}

    @staticmethod
    def hides(a: dict) -> bool:
        """An element the page doesn't show: Webflow's w-condition-invisible
        (The Mba Fund's 88 hidden "Acquired" tags), display:none, a hidden class
        with no breakpoint that shows it ("hidden xl:flex", "d-none d-md-block"
        show on a wide screen), the hidden attribute (not on Next.js's streamed
        "S:" blocks, which it moves into view). Text for screen readers
        (aria-hidden's opposite, sr-only) is shown to someone."""
        cls = f" {a.get('class') or ''} "
        shown_wide = re.search(r"\s(?:sm|md|lg|xl|2xl):(?:block|flex|grid|inline|inline-block|inline-flex|table)\s|"
                               r"\sd-(?:sm|md|lg|xl|xxl)-(?:block|flex|grid|inline|inline-block|inline-flex|table)\s", cls)
        return ("w-condition-invisible" in cls
                or "hidden" in a and not (a.get("id") or "").startswith("S:")
                or re.search(r"\s(hidden|d-none|invisible)\s", cls) is not None and not shown_wide
                or re.search(r"display\s*:\s*none", a.get("style") or "", re.I) is not None)

    def _close(self, tag: str) -> None:
        if tag in self._stack:
            del self._stack[len(self._stack) - 1 - self._stack[::-1].index(tag):]
            while self._hidden and self._hidden[-1] > len(self._stack):
                self._hidden.pop()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag not in self.VOID:
            if tag in self.SELF_CLOSING and self._stack and self._stack[-1] == tag:
                self._close(tag)
            self._stack.append(tag)
            if tag != "a" and self.hides(a):
                self._hidden.append(len(self._stack))
        if tag in self.CHROME:
            self.open[tag] += 1
        elif tag == "title":
            self._in_title = True
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._h = []
            self._h_hidden = bool(self._hidden)
        elif tag == "a":
            self._flush()
            self.cur = {"href": a.get("href") or "", "text": [], "alt": a.get("aria-label") or a.get("title") or "",
                        "chrome": any(self.open[t] for t in self.CHROME), "section": self.heading}
        elif tag == "img" and self.cur is not None and not self.cur["alt"]:
            self.cur["alt"] = a.get("alt") or a.get("title") or ""

    def handle_endtag(self, tag):
        self._close(tag)
        if tag in self.CHROME and self.open[tag]:
            self.open[tag] -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6") and self._h is not None:
            # a heading inside a card is the company's name, not a section; a
            # hidden one (an inactive tab's) names no section on show
            if self.cur is None and not self._h_hidden:
                self.heading = " ".join(self._h)[:80]
            self._h = None
        elif tag == "a":
            self._flush()

    def handle_data(self, data):
        # what a page hides is only an exit tag it doesn't apply: a hidden name
        # (a modal's, a breakpoint's) is still the company's
        if self._hidden and _EXIT_LABEL.search(data.strip()):
            return
        if self._h is not None and data.strip():
            self._h.append(data.strip())
        if self.cur is not None and data.strip():
            self.cur["text"].append(data.strip())
        elif self._in_title:
            self.title += data

    def _flush(self):
        if self.cur is not None:
            self.links.append(self.cur)
            self.cur = None


def _links(html: str) -> _Links:
    p = _Links()
    try:
        p.feed(html)
        p.close()
    except Exception:  # malformed markup: keep what parsed
        pass
    p._flush()
    return p


def _clean_name(t: str) -> str | None:
    t = re.split(r"\s+[|–—-]\s+|\n", " ".join(t.split()))[0]
    t = re.sub(r"\s*\b(logo|website|homepage)\b\s*$", "", t, flags=re.I).strip(" -|·:")
    if 2 <= len(t) <= 60 and not _BAD_NAME.match(t) and not t.lower().startswith(("http", "www.")):
        return t
    return None


def _name(link: dict, d: str) -> str:
    """The anchor's text or logo alt that looks like the company's name."""
    label = re.sub(r"[^a-z0-9]", "", d.split(".")[0])
    cands = [c for c in (_clean_name(t or "") for t in (*link["text"][:3], link["alt"])) if c and not _LABEL.match(c)]
    for c in cands:
        k = re.sub(r"[^a-z0-9]", "", c.lower())
        if k and (k in label or label in k or k[:4] == label[:4]):
            return c
    short = [c for c in cands if len(c.split()) <= 3]
    return short[0] if short else domain_name(d)


# how a firm's own page marks an exit: a label in the company's card, or the
# heading of the section it sits in. "Exited" and "Realized" are left out:
# some firms file their failures there too.
_EXIT_LABEL = re.compile(r"^\(?(acquired|aquired|merged|ipo|public)\)?$|^\(?a?c?quired by\b|"
                         r"^(nasdaq|nyse|lse|tsx|asx)\s*[:\-]", re.I)
_EXIT_SECTION = re.compile(r"^(acquired|acquisitions|acquired companies|ipos?|public|public companies|"
                           r"listed companies)$", re.I)


_LEGAL_TAIL = re.compile(r",?\s+\b(l\.?l\.?c|l\.?p|inc|ltd|limited|gmbh|s\.?a|b\.?v|plc|management|advisors?|"
                         r"partners? l\.?p)\b\.?\s*$", re.I)


def _short(firm: str) -> str:
    """'NVP Capital Management, L.L.C.' -> 'NVP Capital'."""
    n = " ".join((firm or "").split())
    while (m := _LEGAL_TAIL.search(n)) and m.start() > 2:
        n = n[:m.start()]
    return n.strip(" ,")


def exit_label(link: dict) -> str | None:
    """'acquired' or 'ipo' when the firm's page marks this company's exit."""
    for t in link["text"]:
        t = " ".join(t.split())
        if _EXIT_LABEL.match(t):
            return "acquired" if re.match(r"\(?(acquired|aquired|merged)", t, re.I) else "ipo"
    sec = " ".join((link.get("section") or "").split())
    if _EXIT_SECTION.match(sec):
        return "acquired" if re.match(r"acqui", sec, re.I) else "ipo"
    return None


def companies(html: str, page_url: str, site: str) -> dict[str, str]:
    """External company domains linked from the page body -> display name, or a JSON
    row {"name", "exit"} when the page marks the company acquired or public."""
    out: dict[str, str] = {}
    for l in _links(html).links:
        if l["chrome"]:
            continue
        href = urllib.parse.urljoin(page_url, l["href"].strip())
        u = urllib.parse.urlsplit(href)
        if u.scheme not in ("http", "https"):
            continue
        segs = [s for s in u.path.split("/") if s]
        if len(segs) > 1 or (segs and len(segs[0]) > 16):
            continue  # deep links are articles, profiles and job posts, not homepages
        d = registrable(u.hostname)
        if not d or d == site or d.endswith("." + site) or d in _STOP:
            continue
        ex = exit_label(l)
        out.setdefault(d, json.dumps({"name": _name(l, d), "exit": ex}) if ex else _name(l, d))
    return out


def _internal(html: str, page_url: str, site: str) -> tuple[list[str], list[str]]:
    """(portfolio-ish nav links, detail-page links) on the same site."""
    nav, detail = [], []
    base = urllib.parse.urlsplit(page_url)
    for l in _links(html).links:
        href = urllib.parse.urljoin(page_url, l["href"].strip()).split("#")[0]
        u = urllib.parse.urlsplit(href)
        if u.scheme not in ("http", "https") or registrable(u.hostname) != site:
            continue
        segs = [s for s in u.path.split("/") if s]
        text = " ".join(l["text"])
        if len(segs) <= 2 and (_PORTFOLIO_TEXT.match(text) or (segs and _PORTFOLIO_PATH.search(segs[-1]))):
            nav.append(href)
        if len(segs) == 2 and _PORTFOLIO_PATH.search(segs[0]) and u.path.rstrip("/") != base.path.rstrip("/"):
            detail.append(href)
    return list(dict.fromkeys(nav)), list(dict.fromkeys(detail))


def _pages(html: str, page_url: str) -> list[str]:
    """Pagination links under the same path (?page=2, /page/2/)."""
    base = urllib.parse.urlsplit(page_url)
    out = []
    for l in _links(html).links:
        href = urllib.parse.urljoin(page_url, l["href"].strip()).split("#")[0]
        u = urllib.parse.urlsplit(href)
        if u.netloc != base.netloc:
            continue
        if (u.path.rstrip("/") == base.path.rstrip("/") and re.search(r"(^|&)([\w-]*_)?(page|p|paged)=\d+", u.query)) \
                or re.fullmatch(re.escape(base.path.rstrip("/")) + r"/page/\d+/?", u.path):
            out.append(href)
    return list(dict.fromkeys(out))[:MAX_PAGES]


# --- HTTP -----------------------------------------------------------------------

_blocked: set[str] = set()


def _fetch(url: str, *, pause: float = 1.0, timeout: float = 12) -> tuple[str, str]:
    """(final URL, HTML) for a robots-allowed page; ('', '') on any failure.
    Hosts whose robots.txt refuses us are remembered in _blocked."""
    try:
        if not robots_allows(url):
            _blocked.add(registrable(urllib.parse.urlsplit(url).hostname) or "")
            return "", ""
        req = urllib.request.Request(url, headers={"User-Agent": user_agent(),
                                                   "Accept": "text/html,application/xhtml+xml"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if "html" not in (r.headers.get("Content-Type") or "html"):
                return r.geturl(), ""
            body = read_capped(r, 4_000_000)
            return r.geturl(), body.decode(r.headers.get_content_charset() or "utf-8", "replace")
    except Exception:
        return "", ""
    finally:
        time.sleep(pause)


# --- one firm site --------------------------------------------------------------

def _resolves(host: str) -> bool:
    import socket
    try:
        socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        return True
    except OSError:
        return False


def crawl_site(seed: dict) -> dict:
    site = seed["domain"]
    res = {"site": site, "firm": seed["firm"], "fetched": dt.date.today().isoformat(),
           "pages": {}, "portfolio_urls": []}
    if seed.get("adapter") == "softr":
        res["pages"][seed["data_url"]] = _softr(seed)
        res["portfolio_urls"] = []  # the Airtable list is complete; no archive needed
        return res
    if not (_resolves(site) or _resolves("www." + site)):
        res["error"] = "unreachable"
        if seed.get("curated") or seed.get("weight", 0) >= 10:
            try:
                res.update(_wayback_discover(site, seed.get("website") or f"https://{site}"))
            except ArchiveDown:
                res["wb_pending"] = True
        return res
    home_url = seed.get("website") or f"https://{site}"
    if "://" not in home_url:
        home_url = "https://" + home_url
    final, home = _fetch(home_url)
    if not home and site not in _blocked:
        final, home = _fetch(f"https://www.{site}")
    if site in _blocked:
        res["error"] = "robots"  # the firm asked not to be read by agents like this one
        return res
    if not home:
        res["error"] = "unreachable"
        if seed.get("curated") or seed.get("weight", 0) >= 10:
            try:
                res.update(_wayback_discover(site, home_url))
            except ArchiveDown:
                res["wb_pending"] = True  # look again when the archive is back
        return res
    moved = registrable(urllib.parse.urlsplit(final).hostname)
    if moved and moved != site:
        res["moved_to"] = moved
        site = moved
    cands = list(seed.get("portfolio") or [])
    if not cands:
        nav, _ = _internal(home, final, site)
        cands = sorted(nav, key=lambda u: (0 if "portfolio" in u.lower() else 1 if "compan" in u.lower() else 2, len(u)))[:3]
    if not cands:
        root = f"{urllib.parse.urlsplit(final).scheme}://{urllib.parse.urlsplit(final).netloc}"
        cands = [root + g for g in _GUESSES]
    best: dict[str, dict[str, str]] = {}
    tried = 0
    for url in cands:
        if tried >= 3 and best:
            break
        purl, html = _fetch(url)
        tried += 1
        if not html:
            continue
        found = companies(html, purl, site)
        for extra in _pages(html, purl):
            _, h2 = _fetch(extra)
            if h2:
                found.update({k: v for k, v in companies(h2, extra, site).items() if k not in found})
        if len(found) < MIN_COMPANIES:
            _, detail = _internal(html, purl, site)
            if len(detail) >= 8:
                found = _detail(detail, site)
                if len(found) >= MIN_COMPANIES:
                    res["detail_mode"] = True
        if len(found) >= MIN_COMPANIES:
            best[purl] = found
    if not best:
        found = companies(home, final, site)  # single-page sites list the portfolio on the homepage
        if len(found) >= 10:
            best[final] = found
    if not best and seed.get("match"):
        for url in cands[:3]:
            purl, html = _fetch(url)
            names = cms_names(html)
            for extra in _pages(html, purl or url) if html else []:
                _, h2 = _fetch(extra)
                names += cms_names(h2)
            if len(names) >= MIN_COMPANIES:
                best[purl or url] = {"name:" + n: n for n in dict.fromkeys(names)}
                break
    res["pages"] = best
    res["portfolio_urls"] = [] if res.get("detail_mode") else list(best)
    if not best and seed.get("curated") and seed.get("portfolio"):
        # a page drawn by scripts shows a crawler no links, but its archived
        # copies from before often do: look those up
        res["portfolio_urls"] = list(seed["portfolio"])[:1]
        res["live_unreadable"] = True
    return res


def cms_names(html: str) -> list[str]:
    """Names in a Webflow-style collection list with no outbound links."""
    out = []
    for item in re.split(r'class="[^"]*\bw-dyn-item\b[^"]*"', html or "")[1:]:
        item = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", item[:6000], flags=re.S)
        alt = re.search(r'alt="([^"]{2,60})"', item)
        txt = [t.strip() for t in re.findall(r">([^<]{2,60})<", item) if t.strip()]
        n = _clean_name(__import__("html").unescape(alt.group(1) if alt else (txt[0] if txt else "")))
        if n:
            out.append(n)
    return out


def _wb_latest(url: str) -> tuple[str, str] | None:
    bare = re.sub(r"^https?://", "", url).split("#")[0]
    q = urllib.parse.urlencode({"url": bare, "output": "json", "fl": "timestamp,original",
                                "filter": "statuscode:200", "limit": "-1", "fastLatest": "true"})
    try:
        rows = json.loads(_wb_get(f"https://web.archive.org/cdx/search/cdx?{q}") or b"[]")[1:]
    except ValueError:
        return None
    return (rows[-1][0], rows[-1][1]) if rows else None


def _wayback_discover(site: str, home_url: str) -> dict:
    """For a firm site that is gone or refuses non-browsers: find its portfolio
    page in the latest archived copy of its homepage."""
    cap = _wb_latest(home_url) or _wb_latest(f"www.{site}")
    if not cap:
        return {}
    raw = _wb_get(f"https://web.archive.org/web/{cap[0]}id_/{cap[1]}")
    if not raw:
        return {}
    home = raw[:4_000_000].decode("utf-8", "replace")
    nav, _ = _internal(home, cap[1], site)
    nav = sorted(nav, key=lambda u: (0 if "portfolio" in u.lower() else 1, len(u)))[:2]
    pages: dict[str, dict[str, str]] = {}
    for url in nav:
        c = _wb_latest(url)
        raw = _wb_get(f"https://web.archive.org/web/{c[0]}id_/{c[1]}") if c else None
        found = companies(raw[:4_000_000].decode("utf-8", "replace"), c[1], site) if raw else {}
        if len(found) >= MIN_COMPANIES:
            pages[f"wayback:{c[0]}:{url}"] = found
    if not pages:
        found = companies(home, cap[1], site)
        if len(found) >= 10:
            pages[f"wayback:{cap[0]}:{cap[1]}"] = found
    return {"via": "wayback", "pages": pages,
            "portfolio_urls": [k.split(":", 2)[2] for k in pages]} if pages else {}


def _detail(urls: list[str], site: str) -> dict[str, str]:
    """Portfolios shown as one page per company: the company link is on each page."""
    per_page: list[tuple[str, dict[str, str]]] = []
    for u in urls[:MAX_DETAIL]:
        purl, html = _fetch(u, pause=0.7)
        if html:
            per_page.append((purl or u, companies(html, purl or u, site)))
    if not per_page:
        return {}
    freq = Counter(d for _, c in per_page for d in c)
    chrome = {d for d, n in freq.items() if n > max(2, 0.3 * len(per_page))}
    out: dict[str, str] = {}
    for u, c in per_page:
        for d in c:
            if d not in chrome:
                slug = [s for s in urllib.parse.urlsplit(u).path.split("/") if s][-1]
                out.setdefault(d, _clean_name(slug.replace("-", " ").replace("_", " ").title()) or c[d])
                break
    return out


def _softr(seed: dict) -> dict[str, str]:
    """Softr sites backed by Airtable: page through the list block's data endpoint."""
    out: dict[str, str] = {}
    offset = None
    for _ in range(200):
        body = json.dumps({"options": {"cellFormat": "string", "timeZone": "UTC", "userLocale": "en-US"},
                           "pageContext": None, "filterCriteria": {},
                           "pagingOption": {"offset": offset, "count": 100}}).encode()
        if not robots_allows(seed["data_url"]):
            break
        d = json.loads(request(seed["data_url"], data=body, retries=2, timeout=60,
                               headers={"Content-Type": "application/json",
                                        "Referer": seed.get("website", "")}))
        for r in d.get("records", []):
            f = r.get("fields", {})
            dom = registrable(f.get(seed.get("website_field", "Website")))
            if dom:
                batch = f.get(seed.get("batch_field", "YC Batch")) or ""
                out[dom] = json.dumps({"name": f.get("Name") or dom, "batch": batch})
        offset = d.get("offset")
        time.sleep(1.0)
        if not offset:
            break
    return out


# --- Wayback Machine ------------------------------------------------------------

class _Bucket:
    """One request per `gap` seconds across all threads: the archive is shared."""
    def __init__(self, gap: float) -> None:
        self.gap, self.next, self.lock = gap, 0.0, threading.Lock()

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + self.gap
        time.sleep(max(0.0, t - now))


_wb = _Bucket(2.0)
_cc = _Bucket(1.0)  # data.commoncrawl.org throttles hard (503 Slow Down) past about one request a second


class ArchiveDown(Exception):
    """The Wayback Machine is unavailable: retry later, cache nothing."""


_archive_down = threading.Event()
# a scheduled run's time budget for archive lookups (epoch seconds): past it, the
# remaining sites wait for the next run
ARCHIVE_DEADLINE: list[float | None] = [None]


def _past_deadline() -> bool:
    return ARCHIVE_DEADLINE[0] is not None and time.time() > ARCHIVE_DEADLINE[0]


def _wb_get(url: str, timeout: float = 60) -> bytes | None:
    """None when the archive has no such capture; ArchiveDown when it can't say."""
    if _archive_down.is_set():
        raise ArchiveDown(url)
    for attempt in range(4):
        _wb.wait()
        try:
            return request(url, retries=0, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 410):
                return None
            time.sleep(20 * (attempt + 1))  # 429 and 5xx: back off
        except Exception:
            time.sleep(10 * (attempt + 1))
    # one capture or query that keeps failing is not an outage: only stop the
    # whole pass when the archive itself has stopped answering
    if archive_up():
        if "/cdx/" in url:
            raise ArchiveDown(url)  # this site only: nothing cached, the next pass retries it
        return None  # skip this one capture
    _archive_down.set()
    raise ArchiveDown(url)


def archive_up() -> bool:
    try:
        json.loads(request("https://web.archive.org/cdx/search/cdx?url=example.com&limit=1&output=json",
                           retries=1, timeout=30))
        return True
    except Exception:
        return False


def wayback_site(site: str, urls: list[str]) -> dict[str, dict[str, str]]:
    """{capture timestamp: companies} for one capture per year of each portfolio URL."""
    out: dict[str, dict[str, str]] = {}
    for url in urls[:2]:
        bare = re.sub(r"^https?://", "", url).split("#")[0]
        rows: list = []
        for variant in dict.fromkeys([bare, bare.rstrip("/"), bare.rstrip("/") + "/"]):
            q = urllib.parse.urlencode({"url": variant, "output": "json", "fl": "timestamp,original",
                                        "filter": "statuscode:200", "collapse": "timestamp:4"})
            raw = _wb_get(f"https://web.archive.org/cdx/search/cdx?{q}")
            try:
                rows = json.loads(raw or b"[]")[1:]
            except ValueError:
                rows = []
            if len(rows) >= 2:
                break
        rows = [(ts, o) for ts, o in rows if ts[:4] < str(dt.date.today().year)]  # the live page covers this year
        if len(rows) > WB_CAPTURES:  # the earliest copy, the latest, and evenly between
            step = (len(rows) - 1) / (WB_CAPTURES - 1)
            rows = [rows[round(i * step)] for i in range(WB_CAPTURES)]
        for ts, orig in rows:
            raw = _wb_get(f"https://web.archive.org/web/{ts}id_/{orig}")
            if raw:
                html = raw[:4_000_000].decode("utf-8", "replace")
                out[ts] = companies(html, orig, site)
    return out


def same_owner(caps: dict[str, dict], live: dict, venture: set[str]) -> dict[str, dict]:
    """Drop the earliest copies of a page that share almost no company with any
    later copy or today's page and list almost no company other sources know
    raised money: the domain had another owner then (unionlabs.com in 2000 was a
    domain parker's 118 sites; gtmfund.com in 2016, five years before the fund).
    An old portfolio shares little with today's too (RRE's in 2008), but its
    companies are startups."""
    order = sorted(caps)
    for i, ts in enumerate(order):
        mine = set(caps[ts])
        later = set(live).union(*(caps[t] for t in order[i + 1:]))
        if (len(mine) < MIN_COMPANIES or len(later) < MIN_COMPANIES or len(mine & later) >= 0.1 * len(mine)
                or len(mine & venture) >= MIN_KNOWN * len(mine)):
            return {t: caps[t] for t in order[i:]}
    return {}


# --- Common Crawl: a second archive of old pages --------------------------------

CC_YEARS = (2016, 2019, 2022)


def cc_crawls() -> dict[int, str]:
    """One Common Crawl per sampled year (the year's last crawl)."""
    info = json.loads(request("https://index.commoncrawl.org/collinfo.json", retries=3, timeout=60))
    out: dict[int, str] = {}
    for c in info:  # newest first
        m = re.fullmatch(r"CC-MAIN-(\d{4})-\d{2}", c["id"])
        if m and int(m.group(1)) in CC_YEARS:
            out.setdefault(int(m.group(1)), c["id"])
    return out


def _cc_get(url: str, headers: dict | None = None) -> bytes | None:
    """None when Common Crawl has no such record; ArchiveDown when it can't answer."""
    for attempt in range(3):
        _cc.wait()
        try:
            return request(url, headers=headers, retries=0, timeout=90)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            # 502s pass quickly; 429 and 503 (Slow Down) mean back off properly
            time.sleep(30 * (attempt + 1) if e.code in (429, 503) else 5 * (attempt + 1))
        except Exception:
            time.sleep(5 * (attempt + 1))
    raise ArchiveDown(url)


def commoncrawl_site(site: str, urls: list[str], crawls: dict[int, str]) -> dict[str, dict[str, str]]:
    """{capture timestamp: companies}: the portfolio page as Common Crawl saw it, per sampled year."""
    import gzip
    out: dict[str, dict[str, str]] = {}
    for url in urls[:1]:
        bare = re.sub(r"^https?://", "", url).split("#")[0].split("?")[0].rstrip("/")
        for year, cc in sorted(crawls.items()):
            q = urllib.parse.urlencode({"url": bare + "*", "output": "json", "filter": "status:200"})
            raw = _cc_get(f"https://index.commoncrawl.org/{cc}-index?{q}")
            rows = []
            for line in (raw or b"").decode("utf-8", "replace").splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                path = urllib.parse.urlsplit(r.get("url", "")).path.rstrip("/")
                if path == urllib.parse.urlsplit("https://" + bare).path.rstrip("/") and "html" in r.get("mime", "html"):
                    rows.append(r)
            if not rows:
                continue
            r = rows[0]
            off, ln = int(r["offset"]), int(r["length"])
            body = _cc_get("https://data.commoncrawl.org/" + r["filename"], {"Range": f"bytes={off}-{off + ln - 1}"})
            if not body:
                continue
            try:
                rec = gzip.decompress(body).decode("utf-8", "replace")
            except OSError:
                continue
            html = rec.split("\r\n\r\n", 2)[-1]
            comp = companies(html, r["url"], site)
            if comp:
                out[r["timestamp"]] = {**out.get(r["timestamp"], {}), **comp}
    return out


# The index server (index.commoncrawl.org) is often down or refusing clients. The
# same index ships as files: cluster.idx (downloaded once per crawl, ~150 MB) points
# at blocks of the CDX index, each read with one range request to data.commoncrawl.org.
CC_CRAWLS = {2016: "CC-MAIN-2016-50", 2019: "CC-MAIN-2019-51", 2022: "CC-MAIN-2022-49"}


def surt_key(url: str) -> str:
    """Common Crawl's index key: 'https://www.a16z.com/portfolio/' -> 'com,a16z)/portfolio/'."""
    u = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    host = (u.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    q = "?" + "&".join(sorted(u.query.split("&"))) if u.query else ""
    return (",".join(reversed(host.split("."))) + ")" + (u.path or "/") + q).lower()


class CCIndex:
    def __init__(self, crawl: str, path: Path):
        self.crawl = crawl
        self.keys: list[str] = []
        self.refs: list[tuple[str, int, int]] = []
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 4:
                    continue
                self.keys.append(parts[0].split(" ", 1)[0])
                self.refs.append((parts[1], int(parts[2]), int(parts[3])))

    def lookup(self, url: str) -> list[dict]:
        """Index rows for this page (with or without a trailing slash), oldest first."""
        import bisect
        import gzip
        key = surt_key(url).split("#")[0].rstrip("/")
        want = {key, key + "/"}
        i = max(0, bisect.bisect_left(self.keys, key) - 1)
        rows: list[dict] = []
        for j in range(i, min(i + 3, len(self.keys))):
            if j > i and self.keys[j] > key + "/":
                break  # this block starts past every key we want
            file, off, ln = self.refs[j]
            raw = _cc_get(f"https://data.commoncrawl.org/cc-index/collections/{self.crawl}/indexes/{file}",
                          {"Range": f"bytes={off}-{off + ln - 1}"})
            for line in gzip.decompress(raw or b"").decode("utf-8", "replace").splitlines():
                k, _, rest = line.partition(" ")
                if k in want:
                    ts, _, js = rest.partition(" ")
                    try:
                        rows.append({**json.loads(js), "timestamp": ts})
                    except ValueError:
                        pass
        return rows


def commoncrawl_site_files(site: str, urls: list[str], indexes: dict[int, CCIndex]) -> dict[str, dict[str, str]]:
    """commoncrawl_site, reading Common Crawl's index files instead of its index server."""
    import gzip
    out: dict[str, dict[str, str]] = {}
    for url in urls[:1]:
        for year, idx in sorted(indexes.items()):
            rows = [r for r in idx.lookup(url) if r.get("status") == "200" and "html" in r.get("mime", "html")]
            if not rows:
                continue
            r = rows[0]
            off, ln = int(r["offset"]), int(r["length"])
            body = _cc_get("https://data.commoncrawl.org/" + r["filename"], {"Range": f"bytes={off}-{off + ln - 1}"})
            if not body:
                continue
            try:
                rec = gzip.decompress(body).decode("utf-8", "replace")
            except OSError:
                continue
            comp = companies(rec.split("\r\n\r\n", 2)[-1], r["url"], site)
            if comp:
                out[r["timestamp"]] = {**out.get(r["timestamp"], {}), **comp}
    return out


def commoncrawl_from_files() -> int:
    """Every portfolio page not yet looked up, through the downloaded index files."""
    sites_dir, cc_dir = raw_dir(SOURCE) / "sites", raw_dir(SOURCE) / "commoncrawl"
    ix_dir = raw_dir(SOURCE) / "ccindex"
    cc_dir.mkdir(parents=True, exist_ok=True)
    indexes = {y: CCIndex(c, ix_dir / f"{c}.cluster.idx") for y, c in CC_CRAWLS.items()
               if (ix_dir / f"{c}.cluster.idx").exists()}
    print(f"  common crawl index files: {sorted(indexes)}", flush=True)
    jobs = []
    for p in sites_dir.glob("*.json"):
        res = load_json(p)
        d = res.get("site_seed") or p.stem
        if res.get("portfolio_urls") and archivable(d, res) and not (cc_dir / f"{d}.json").exists():
            jobs.append((sum(len(v) for v in res["pages"].values()), d, res))
    jobs.sort(reverse=True)

    fails = [0]
    gate = threading.Lock()

    def wait_for_host() -> None:
        """After failures in a row, the host is throttling us: probe every 10 minutes."""
        with gate:
            while fails[0] >= 3 and not _past_deadline():
                time.sleep(600)
                try:
                    request(f"https://data.commoncrawl.org/cc-index/collections/{CC_CRAWLS[2022]}/indexes/cluster.idx",
                            headers={"Range": "bytes=0-99"}, retries=0, timeout=30)
                    fails[0] = 0
                    print("  common crawl answers again", flush=True)
                except Exception:
                    pass

    def one(job):
        _, d, res = job
        wait_for_host()
        if _past_deadline():
            return -1
        try:
            caps = commoncrawl_site_files(res.get("moved_to") or d, res["portfolio_urls"], indexes)
        except ArchiveDown:
            fails[0] += 1
            return -1
        fails[0] = 0
        save_json(cc_dir / f"{d}.json", caps)
        return len(caps)

    n = Counter()
    with cf.ThreadPoolExecutor(2) as ex:
        for i, k in enumerate(ex.map(one, jobs), 1):
            n["left" if k < 0 else bool(k)] += 1
            if i % 50 == 0:
                print(f"  common crawl {i}/{len(jobs)}, {n[True]} with old copies, {n['left']} to retry", flush=True)
    return n["left"]


def _fetch_commoncrawl(sites_dir: Path, cc_dir: Path, only: set[str]) -> int:
    """Look up each portfolio page in Common Crawl; returns how many sites are left."""
    cc_dir.mkdir(parents=True, exist_ok=True)
    try:
        crawls = cc_crawls()
    except Exception as e:
        print(f"  common crawl index unreachable: {e!r}"[:200], flush=True)
        return -1
    jobs = []
    for p in sites_dir.glob("*.json"):
        res = load_json(p)
        d = res.get("site_seed") or p.stem
        if res.get("portfolio_urls") and archivable(d, res) and (not only or d in only) and not (cc_dir / f"{d}.json").exists():
            jobs.append((sum(len(v) for v in res["pages"].values()), d, res))
    jobs.sort(reverse=True)
    print(f"  common crawl: {len(jobs)} portfolio pages, crawls {sorted(crawls)}", flush=True)

    fails = [0]

    def one(job):
        _, d, res = job
        try:
            caps = commoncrawl_site(res.get("moved_to") or d, res["portfolio_urls"], crawls)
        except ArchiveDown:
            fails[0] += 1
            if fails[0] >= 3:  # several sites in a row: the index is down, wait it out
                time.sleep(300)
                fails[0] = 0
            return -1  # nothing cached: a later pass tries this site again
        fails[0] = 0
        save_json(cc_dir / f"{d}.json", caps)
        return len(caps)

    n = Counter()
    with cf.ThreadPoolExecutor(1) as ex:
        for i, k in enumerate(ex.map(one, jobs), 1):
            n["left" if k < 0 else bool(k)] += 1
            if i % 25 == 0:
                print(f"  common crawl {i}/{len(jobs)}, {n[True]} with old copies, {n['left']} to retry", flush=True)
    return n["left"]


def commoncrawl_until_done(hours: float = 48) -> None:
    """Pass after pass over Common Crawl until every portfolio page has been looked up."""
    sites_dir, cc_dir = raw_dir(SOURCE) / "sites", raw_dir(SOURCE) / "commoncrawl"
    end = time.time() + hours * 3600
    while time.time() < end:
        left = _fetch_commoncrawl(sites_dir, cc_dir, set())
        if left == 0:
            return
        time.sleep(600)


KEEP_DAYS = 60            # a firm site failing for this long is taken as gone, not down
ARCHIVE_RECHECK_DAYS = 180  # look for new archived copies of a portfolio page this often


def wayback_until_done(hours: float = 24) -> None:
    """Keep at the Wayback Machine through its outages: wait for it, run a pass,
    repeat until every portfolio page has been looked up."""
    sites_dir, wb_dir = raw_dir(SOURCE) / "sites", raw_dir(SOURCE) / "wayback"
    wb_dir.mkdir(parents=True, exist_ok=True)
    end = time.time() + hours * 3600
    while time.time() < end and not _past_deadline():
        if not archive_up():
            time.sleep(600)
            continue
        _archive_down.clear()
        left = _fetch_wayback(sites_dir, wb_dir, False, set())
        if not left:
            return
        time.sleep(300)  # an outage, or sites whose lookups failed: try those again


# --- connector API --------------------------------------------------------------

def fetch(refresh: bool = False) -> None:
    sites_dir = raw_dir(SOURCE) / "sites"
    wb_dir = raw_dir(SOURCE) / "wayback"
    sites_dir.mkdir(parents=True, exist_ok=True)
    wb_dir.mkdir(parents=True, exist_ok=True)
    all_seeds = seeds()
    only = {s.strip() for s in os.environ.get("VCGRAPH_PORTFOLIO_ONLY", "").split(",") if s.strip()}
    def pending(d: str) -> bool:
        p = sites_dir / f"{d}.json"
        return refresh or not p.exists() or bool(load_json(p).get("wb_pending") and wayback_on)

    wayback_on = os.environ.get("VCGRAPH_WAYBACK", "1") != "0" and archive_up()
    if not wayback_on:
        _archive_down.set()
        print("  the Wayback Machine is off or unreachable: archive lookups wait for a later run", flush=True)
    todo = [s for d, s in all_seeds.items() if (not only or d in only) and pending(d)]
    todo.sort(key=lambda s: (not s.get("curated"), -s.get("weight", 0), s["domain"]))
    limit = int(os.environ.get("VCGRAPH_PORTFOLIO_LIMIT") or 0)
    if limit:
        todo = todo[:limit]
    print(f"  {len(all_seeds)} firm sites known, {len(todo)} to crawl", flush=True)
    done = Counter()
    for res in _crawl_all(todo, CRAWL_HOURS * 3600):
        dest = sites_dir / f"{res['site_seed']}.json"
        old = load_json(dest) if dest.exists() else None
        if old and not res["pages"]:
            age = (dt.date.today() - dt.date.fromisoformat(old.get("fetched") or "2000-01-01")).days
            if old.get("pages") and age < KEEP_DAYS and res.get("error") != "robots":
                continue  # the site failed today: keep the last crawl that found its portfolio
            if old.get("portfolio_urls") and not res.get("portfolio_urls") and res.get("error") != "robots":
                res["portfolio_urls"] = old["portfolio_urls"]  # archive discovery still holds
                res.pop("wb_pending", None)
        save_json(dest, res)
        with _lock:
            done["sites"] += 1
            done["with_portfolio"] += bool(res["pages"])
            if done["sites"] % 100 == 0:
                print(f"  crawled {done['sites']}/{len(todo)}, {done['with_portfolio']} with a portfolio", flush=True)
    print(f"  crawled {done['sites']} sites, {done['with_portfolio']} with a portfolio", flush=True)
    if wayback_on and not _archive_down.is_set():
        _fetch_wayback(sites_dir, wb_dir, refresh, only)
    mark_fetched(SOURCE)


CRAWL_HOURS = 6  # a whole crawl's limit: sites not done by then keep their last crawl


def _crawl_all(todo: list[dict], budget: float):
    """Crawl sites on daemon threads, yielding results as they finish. Stops waiting
    after `budget` seconds: a site that never answers can't hold up a nightly run,
    and its daemon thread can't keep the process alive."""
    import queue
    jobs: queue.Queue = queue.Queue()
    out: queue.Queue = queue.Queue()
    for s in todo:
        jobs.put(s)

    def worker():
        while True:
            try:
                s = jobs.get_nowait()
            except queue.Empty:
                return
            out.put(_safe_crawl(s))

    for _ in range(min(SITE_WORKERS, len(todo))):
        threading.Thread(target=worker, daemon=True).start()
    end = time.time() + budget
    for _ in range(len(todo)):
        try:
            yield out.get(timeout=max(1.0, end - time.time()))
        except queue.Empty:
            print(f"  crawl limit reached: {jobs.qsize()} sites not started, the rest still running, "
                  f"all keep their last crawl", flush=True)
            return


def _safe_crawl(seed: dict) -> dict:
    try:
        res = crawl_site(seed)
    except Exception as e:  # one bad site never stops the crawl
        res = {"site": seed["domain"], "firm": seed["firm"], "pages": {}, "portfolio_urls": [],
               "fetched": dt.date.today().isoformat(), "error": repr(e)[:200]}
    res["site_seed"] = seed["domain"]
    return res


def archivable(d: str, res: dict) -> bool:
    """A site whose archived copies we may read: not one whose robots.txt refuses
    us today, nor one of a firm whose terms forbid passing its portfolio on."""
    return res.get("error") != "robots" and d not in RESTRICTED_SITES


def _fetch_wayback(sites_dir: Path, wb_dir: Path, refresh: bool, only: set[str]) -> int:
    """Look up archived copies of each portfolio page; returns how many sites are left."""
    jobs = []
    for p in sites_dir.glob("*.json"):
        res = load_json(p)
        d = res.get("site_seed") or p.stem
        wb = wb_dir / f"{d}.json"
        stale = wb.exists() and time.time() - wb.stat().st_mtime > ARCHIVE_RECHECK_DAYS * 86400
        if res.get("portfolio_urls") and archivable(d, res) and (not only or d in only) and (refresh or stale or not wb.exists()):
            jobs.append((sum(len(v) for v in res["pages"].values()), d, res))
    jobs.sort(reverse=True)  # biggest portfolios first
    print(f"  wayback: {len(jobs)} portfolio pages to look up", flush=True)

    def one(job):
        _, d, res = job
        if _past_deadline():
            return d, -1
        try:
            caps = wayback_site(res.get("moved_to") or d, res["portfolio_urls"])
        except ArchiveDown:
            return d, -1  # nothing cached: the next run tries again
        save_json(wb_dir / f"{d}.json", caps)
        return d, len(caps)

    n = left = 0
    with cf.ThreadPoolExecutor(4) as ex:
        for d, k in ex.map(one, jobs):
            n += 1
            left += k < 0
            if n % 25 == 0:
                print(f"  wayback {n}/{len(jobs)}, {left} to retry", flush=True)
    return left


def parse(refresh: bool = False) -> dict:
    sites_dir = raw_dir(SOURCE) / "sites"
    wb_dir = raw_dir(SOURCE) / "wayback"
    all_seeds = seeds()
    restricted_only = restricted_seeds(all_seeds)
    firm_domains = {d for d, s in all_seeds.items() if s.get("type") not in ("corporate_vc",)} | RESTRICTED_SITES
    year_now = dt.date.today().year
    yc_names: dict[str, str | None] = {}
    for c in read_staging("yc", "company") if "yc" in staged_sources() else []:
        k = name_key(c.get("name") or "")
        if k and c.get("domain"):
            yc_names[k] = None if k in yc_names else c["domain"]  # ambiguous names match nothing
    today = dt.date.today().isoformat()
    venture, incumbent, founded = known_domains()
    hosts: dict[str, set[str]] = {}
    for p in sites_dir.glob("*.json"):
        res = load_json(p)
        urls = [*res.get("pages", {}), *(res.get("portfolio_urls") or [])]
        hosts[res.get("site_seed") or p.stem] = {h for h in map(page_host, urls) if h}
    dupes = duplicate_sites(hosts, {d for d, s in all_seeds.items() if s.get("curated")})
    dropped: Counter = Counter()
    stats: Counter = Counter()

    left_out: set[str] = set()  # this page's cards left out: they still count in the test of the page

    def listable(name: str, d: str) -> bool:
        """A card for a company the firm backed: its name fits the link, and the link
        isn't an established company's (a partner, client or acquirer)."""
        if d.startswith("name:"):
            return True
        if d in incumbent:
            stats["cards for established companies, left out"] += 1
            left_out.add(d)
            return False
        if not names_domain(good_name(name, d), d):
            stats["cards whose name isn't the linked site's, left out"] += 1
            left_out.add(d)
            return False
        return True

    with StagingWriter(SOURCE) as w:
        written: set[str] = set()
        exited: set[str] = set()
        for p in sorted(sites_dir.glob("*.json")):
            res = load_json(p)
            seed_d = res.get("site_seed") or p.stem
            if seed_d in RESTRICTED_SITES or res.get("moved_to") in RESTRICTED_SITES:
                dropped["a firm whose terms forbid passing its portfolio on"] += 1
                continue
            if seed_d not in all_seeds and _PROPERTY.search(res.get("firm") or ""):
                continue  # crawled before property managers were left out
            if seed_d in restricted_only:
                dropped["a firm only a restricted source gives"] += 1
                continue
            if seed_d in dupes:
                dropped["another firm's page"] += 1
                continue
            seed = all_seeds.get(seed_d) or {"firm": res["firm"], "domain": seed_d}
            curated = bool(seed.get("curated"))
            pages = {u: pg for u, pg in res.get("pages", {}).items() if curated or portfolio_path(u)}
            if res.get("pages") and not pages:
                dropped["members, clients or news page"] += 1
                continue
            live: dict[str, str] = {}
            batch: dict[str, str] = {}
            left_out.clear()
            exits: dict[str, tuple[str, str, str | None]] = {}  # domain -> (status, as of, page)
            for page in pages.values():
                if _PARK_HOSTS.intersection(page):
                    continue  # the firm's domain now sells domains: a list of them, not a portfolio
                labels = label_cards(page)
                for d, name in list(page.items()):
                    if d.startswith("name:"):
                        d = yc_names.get(name_key(name)) if seed.get("match") == "yc" else None
                        if not d:
                            continue
                    row = json.loads(name) if name.startswith("{") else None
                    if row:  # rows with extra fields: an adapter's batch, the page's exit label
                        name = row["name"]
                    if spam_link(name, d):
                        continue
                    if d in labels:
                        name = ""  # the link names the company
                    if not listable(name, d):
                        continue
                    if row:
                        batch[d] = row.get("batch") or ""
                        if row.get("exit"):
                            exits.setdefault(d, (row["exit"], today, res.get("pages") and next(iter(res["pages"]))))
                    live.setdefault(d, good_name(name, d))
            caps = {}
            for arch in (wb_dir, raw_dir(SOURCE) / "commoncrawl"):
                if (arch / f"{seed_d}.json").exists() and res.get("error") != "robots":
                    caps.update(load_json(arch / f"{seed_d}.json"))
            first: dict[str, int] = {}
            seen: dict[str, str] = {}
            sizes: dict[str, int] = {}
            names: dict[str, str] = {}
            caps = {ts: comp for ts, comp in caps.items() if not _PARK_HOSTS.intersection(comp)}
            caps = same_owner(caps, live, venture)
            for ts, comp in sorted(caps.items()):
                sizes[ts] = 0
                labels = label_cards(comp)
                for d, name in comp.items():
                    row = json.loads(name) if name.startswith("{") else None
                    if row:
                        name = row["name"]
                    if spam_link(name, d):
                        continue
                    if d in labels:
                        name = ""
                    if not listable(name, d):
                        continue
                    if row and row.get("exit"):
                        exits.setdefault(d, (row["exit"], f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}",
                                             f"https://web.archive.org/web/{ts}/{seed_d}"))
                    sizes[ts] += 1
                    first.setdefault(d, int(ts[:4]))
                    seen.setdefault(d, ts)
                    names.setdefault(d, good_name(name, d))
            # a copy that parsed to no companies (a script-drawn page, a redesign) says
            # nothing: it neither dates the next copy's companies nor opens the record
            sizes = {ts: n for ts, n in sizes.items() if n}
            # a removal only counts when today's page is a full listing, not a stub or a
            # JS shell that shows a fraction of what the archived copies did
            biggest = max(sizes.values(), default=0)
            everything = clean_names({**names, **live}, seed["firm"])
            if len(everything) < MIN_COMPANIES:
                continue
            if len(everything) > MAX_UNCURATED and not curated:
                continue  # thousands of links: a directory or a domain marketplace, not a portfolio
            if not curated and sum(d in venture for d in everything) < MIN_KNOWN * len(everything.keys() | left_out):
                dropped["no startups other sources know"] += 1
                continue
            if not plausible_exits(exits, len(everything)):
                dropped["exit labels on every company, ignored"] += 1
                exits = {}
            fk = seed_d
            ids = {"domain": seed_d, **(seed.get("ids") or {})}
            w.write({"kind": "firm", "key": fk, "name": seed["firm"],
                     "website": seed.get("website"), "country": seed.get("country"),
                     "type_hint": seed.get("type") if seed.get("curated") else None, "ids": ids})
            for d, name in everything.items():
                if not name.strip():
                    continue  # no usable name, not even from the domain
                if d in firm_domains and d != seed_d:
                    continue  # a co-investor's link, not a company
                # Today's page lists survivors only (firms drop dead companies), so
                # only a listing in an earlier archived copy can speak to mortality.
                # "then": in an archived copy, gone from today's page (the firm removed it).
                # "new": added since an earlier full copy of the page that lacked it, so
                # seen on arrival, before it had any chance to die and be dropped.
                archived = d in first and first[d] < year_now
                gone = archived and d not in live and len(live) >= max(MIN_COMPANIES, biggest // 2)
                entered = entry_year(seen.get(d), sizes, len(live), year_now)
                # dated only when the date is known: a YC batch, or the copy in which the
                # company appeared after an earlier full copy without it. One on the first
                # copy we have was invested in some time before it: no date.
                year = None
                m = re.fullmatch(r"[A-Z](\d{2})", batch.get(d, ""))
                if m:
                    year = min(2000 + int(m.group(1)), year_now)
                elif entered:
                    year = entered
                elif archived and d in founded and 0 <= first[d] - founded[d] <= FOUNDED_SLACK:
                    # a company founded shortly before the first copy that lists it: the
                    # deal can't predate the company, so the copy's year is close
                    year = first[d]
                if entered and not archived:
                    stats["listed since an earlier full copy"] += 1
                if d not in written:
                    written.add(d)
                    w.write({"kind": "company", "key": d, "name": name, "domain": d, "ids": {"domain": d}})
                if d in exits and d not in exited:
                    exited.add(d)
                    st_, as_of, url = exits[d]
                    w.write({"kind": "outcome", "company_key": d, "status": st_, "basis": "reported",
                             "as_of": as_of, "detail": f"{_short(seed['firm'])}'s portfolio page marks it "
                                                       f"{'acquired' if st_ == 'acquired' else 'public'}",
                             "url": url})
                w.write({"kind": "investment", "firm_key": fk, "company_key": d,
                         "date": str(year) if year else None,
                         "round_type": "seed" if seed.get("stage") == "seed" else None,
                         "round_key": "listed:then" if gone else "listed:archived" if archived
                         else "listed:new" if entered else "listed:now"})
        print("  pages left out: " + (", ".join(f"{n} {why}" for why, n in dropped.items()) or "none"), flush=True)
        print("  " + (", ".join(f"{n} {why}" for why, n in stats.items()) or "no new listings"), flush=True)
        return w.counts
