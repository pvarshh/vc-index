"""Is the company still there? Our own check of every company website.

For each company domain in the graph this connector looks at the live site,
the way a person would, and records what it finds with the evidence:

  dead      the domain no longer resolves; the domain is parked or for sale;
            only a hosting company's placeholder is left ("Site not found",
            "No such app", "Website expired"); or the site itself announces a
            shutdown (that last one is the company's own report)
  acquired  the site announces it was acquired or is now part of another company
  moved     the site redirects to a different domain (renamed or absorbed)
  alive     a real site answers
  unknown   the site refuses automated visitors, or its robots.txt asks agents
            like this one not to read it

Nothing here comes from a database: it is a measurement, dated, and repeatable.
Run after the connectors that stage company domains (ORDER puts it last).
"""

from __future__ import annotations

import errno
import html as _html
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

from .. import dnscheck
from ..http import read_capped, user_agent
from ..normalize import domain as host_of
from ..privacy import scrub as _scrub_contacts
from ..records import NOT_REDISTRIBUTED, RAW_DIR, StagingWriter, read_staging, staged_sources
from ._portfolio import save_json

SOURCE = "websites"
ORDER = 110
META = {
    "name": "Company website check (own measurement)",
    "url": None,
    "license": "Own measurement",
    "as_of": None,
    "description": "Each company's live website, checked for parking, placeholder pages, shutdown and acquisition notices.",
}
_RAW = RAW_DIR / SOURCE
_RESULTS = _RAW / "results.json"
_WORKERS = 128  # more floods the resolver, and live sites fail their name lookups
_TIMEOUT = 12
_MAX_BYTES = 600_000

_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE  # an expired certificate doesn't make a site dead

_PARK_HOSTS = set("""
sedoparking.com sedo.com parkingcrew.net bodis.com above.com dan.com afternic.com hugedomains.com
domainmarket.com undeveloped.com buydomains.com brandbucket.com squadhelp.com atom.com uniregistry.com
epik.com efty.com perfectdomain.com domainnamesales.com domainagents.com smartname.com voodoo.com
skenzo.com domainsponsor.com fabulous.com internettraffic.com parklogic.com trafficz.com namebright.com
domainlore.com afternic.net parked.com parkingpage.namecheap.com sav.com spaceship.com
""".split())
_REGISTRARS = set("""
whois.com godaddy.com namecheap.com networksolutions.com register.com gandi.net enom.com tucows.com
name.com hover.com dynadot.com porkbun.com ionos.com 1and1.com ovh.com web.com domain.com
crazydomains.com 123-reg.co.uk hostgator.com bluehost.com namesilo.com squarespace.com
""".split())
_BLOCKED = re.compile(r"^(attention required!? \| cloudflare|just a moment\.*|access denied|403 forbidden|"
                      r"request rejected|ddos-guard|checking your browser|403 \| access blocked|forbidden|"
                      r"you have been blocked|security check|captcha)", re.I)
_CF_GONE = re.compile(r"(dns resolution error|origin dns error|error 1001|error 1016|web server is down|"
                      r"origin is unreachable|host error)\s*\|", re.I)
_HOSTING_HOSTS = {"wix.com", "squarespace.com", "godaddy.com", "shopify.com", "myshopify.com",
                  "webflow.com", "webflow.io", "carrd.co", "weebly.com", "strikingly.com",
                  "hostinger.com", "bluehost.com", "wordpress.com", "framer.com", "notion.so",
                  "linktr.ee", "about.me", "angel.co", "wellfound.com", "linkedin.com",
                  "facebook.com", "instagram.com", "twitter.com", "x.com", "medium.com"}
# where a site can send visitors without anyone having bought the company: a
# search page, an app store, a code host, a store listing, a hosted page, an
# affiliate that collects expired domains
_NOT_BUYER_HOSTS = {"google.com", "www.google.com", "accounts.google.com", "sites.google.com",
                    "play.google.com", "docs.google.com", "drive.google.com", "forms.google.com",
                    "maps.google.com", "books.google.com", "groups.google.com", "chrome.google.com",
                    "partnerpage.google.com", "patents.google.com",
                    "apps.apple.com", "itunes.apple.com", "podcasts.apple.com", "amazon.com",
                    "www.amazon.com", "smile.amazon.com", "apps.shopify.com", "www.etsy.com"}
_NOT_BUYER_BASES = {"github.com", "gitlab.com", "bitbucket.org", "github.io", "gitbook.io", "notion.site",
                    "super.site", "substack.com", "wixsite.com", "square.site", "business.site",
                    "vercel.app", "netlify.app", "herokuapp.com", "framer.website", "ghost.io",
                    "tumblr.com", "blogspot.com", "hs-sites.com", "mailchi.mp", "crunchbase.com",
                    "producthunt.com", "f6s.com", "gust.com", "kickstarter.com", "indiegogo.com",
                    "calendly.com", "aviasales.ru", "bit.ly", "linktr.ee",
                    # a site builder's or host's own pages, a domain marketplace, an
                    # ISP's mail portal: where a lapsed or hosted domain lands
                    "bubble.io", "wpengine.com", "unstoppabledomains.com", "appypie.com",
                    "frontiernet.net"}
# a portal's section pages: a press release on finance.yahoo.com names no buyer
_PORTAL_SECTIONS = re.compile(r"^(finance|news|money|frontier|mail|search)\.(yahoo|aol|msn)\.com$")
# the path of a platform's error page or a domain's for-sale page
_LANDING_PATH = re.compile(r"domain_not_supported|domain-not-found|/d/[\w-]+\.[a-z]{2,}|/for-sale|/buy-domain", re.I)
# phrases only a parked or for-sale domain shows
_PARKED = re.compile(
    r"(this domain (name )?(is|may be) for sale|buy (this|the) domain|domain (name )?(is )?for sale|"
    r"the domain [\w.-]+ is for sale|this domain is parked|parked free|this web ?page (was generated|is parked)|"
    r"this domain has expired|domain (has|is) expired|registered at namecheap|future home of something quite cool|"
    r"hugedomains|sedoparking|domain is pending renewal|reserved domain)", re.I)
# a parking service's page, known by its markup: ParkingCrew's meta text, its
# and Bodis's scripts (Boot Finance's lapsed domain, titled only with the domain)
_PARKED_MARKUP = re.compile(r"most relevant links on all topics related to|parkingcrew\.net|"
                            r"\bbodis\.com|parklogic\.com|domainparking", re.I)
# phrases a real site can also use ("Inquire now", "make an offer"): they count
# only on a near-empty page or in the title
_PARKED_WEAK = re.compile(
    r"(inquire (about|now)|make (an|us an|a) offer|related searches|sponsored listings|get this domain|"
    r"own this domain|renew (this|your) domain|afternic|dan\.com|this domain is registered|"
    r"domain (is )?registered (by|to|with)|the owner of this domain|premium domain|parked domain|domain parking|"
    r"is available for (purchase|sale|registration)|(has been |was )?recently registered|ce nom de domaine est|"
    r"diese domain|dominio (est[aá] )?en venta)", re.I)
_PLACEHOLDER = re.compile(
    r"(there isn't a github pages site here|site not found|no such app|herokucdn\.com/error-pages|"
    r"sorry, this shop is currently unavailable|this store does not exist|website expired|"
    r"domain (is )?not (connected|configured)|isn't connected to a (website|site)|"
    r"deployment_not_found|deployment could not be found|account (has been )?suspended|"
    r"this account has been suspended|welcome to nginx|apache2 (ubuntu|debian) default page|"
    r"<title>it works!|index of /|default web site page|web server's default page|"
    r"parked domain name on hostinger|this site (does not exist|is no longer available)|"
    r"project not found|the site you were looking for couldn't be found|unknown domain|web site not found|"
    r"site not configured|hosted by one\.com|webhosting made simple|default (server|parking) page|"
    r"deployment (paused|unavailable)|please renew your subscription|this store is unavailable|"
    r"this site is currently unavailable|website firewall - not configured)", re.I)
_SHUTDOWN = re.compile(
    r"\b(we('re| are| have)? (shutting|shut|winding) down|(has|have) (shut|wound) down|"
    r"(is|are) (shutting|winding) down|ceased (operations|trading)|(has|have) ceased (operations|trading)|"
    r"(company|business|we) (is |are )?no longer (operating|in operation|in business)|(is|are) closing (down|our doors|its doors)|"
    r"(has|have) closed (its|our) doors|sunset(ting|ted)? (of )?(our|the|this) (product|service|app|platform)|"
    r"we('ve| have) (made the (difficult|hard) decision|decided) to (close|shut|wind)|"
    r"(is|are) (being )?discontinued|(has|have) been discontinued)\b", re.I)
# a company's legal name marked as being wound up, in any language: "PT Investree
# Radhika Jaya (Dalam Likuidasi)", "Acme Ltd (in liquidation)", "Acme GmbH i.L."
_LIQUIDATION = re.compile(
    r"\((?:dalam likuidasi|in liquidation|in administration|en liquidation|in liquidazione|"
    r"en liquidaci[oó]n|in liquidatie|em liquida[cç][aã]o|in insolvenz|under liquidation|in voluntary liquidation)\)|"
    r"\b(?:ltd|limited|gmbh|plc|llc|inc|s\.a|b\.v|s\.r\.l|tbk)\.?,?\s+(?:in (?:voluntary )?liquidation|"
    r"in administration|i\.\s?l\.)", re.I)
_ACQUIRED = re.compile(
    r"(?i:\b((has|have) been acquired by|(was|were) acquired by|we('ve| have) been acquired|"
    r"(is|are) now (a )?part of|(is|are|has|have) join(ing|ed) forces with|now a part of)\b)"
    r"|(?i:\b(is|are|has|have) (now )?(joining|joined)) (?=[A-Z][\w&.-]+)")
# a redirect or frame to these is no company's new home: a domain reseller or
# registrar, a social profile, a form or file host
_RESELLERS = set("""
expireddomains.com expireddomains.net dropcatch.com buydom.es namebrokers.com nicsell.com reg.ru nic.ru
namejet.com snapnames.com park.io catched.com domcop.com brandpa.com flippa.com domainsbot.com
""".split())
_SOCIAL = {"linkedin.com", "youtube.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
           "tiktok.com", "t.me", "pinterest.com"}
_FRAMES = {"jotform.com", "amazonaws.com", "cloudfront.net", "typeform.com", "googleusercontent.com"}
# a domain taken over for spam (sports streams, casinos, essays)
# a redirect target's first label that names a gambling or spam site; not "bet"
# or "loan" alone, which also start betterup.com and end bankloan.com
_SQUAT = re.compile(r"(xoilac|casino|slot(?!t)|gacor|togel|judi|sbobet|bandar|poker|betting|pinup|"
                    r"\bbet(?=\d|365|win|club|vip|online|live|slot|casino)|\bbet[a-z]+\d{2,}|"
                    r"essay(?:service|writ|help|shark|pro)|loans?direct|(?:online|payday|quick|fast|instant|"
                    r"cash|title)loans?|viagra|replica|escort|porn|payday)", re.I)
# a social casino's own page (PLAYSTUDIOS, Golden Hearts Games): play for free,
# where a lapsed domain's gambling buyer sells real-money play
_FREE_PLAY = re.compile(r"free[- ]to[- ]play|\bplay (?:for )?free\b|no purchase necessary|social casino", re.I)
_REAL_MONEY = re.compile(r"real money|withdrawal|payout|deposit|bonus|daftar|gacor|togel|\btoto\b|"
                         r"sweepstakes casinos|\b(?:best|top)\b.*\b20\d\d\b|\b20\d\d\b.*\b(?:best|top|list)\b", re.I)
# a company that makes games: its own page may be a free-to-play casino's
_GAME_MAKER = re.compile(r"play|game|studio|casino|slot|poker|bingo|jackpot|spin|interactive", re.I)
# a page title selling gambling and the like: what a lapsed domain's buyer puts up
_SPAM_TITLE = re.compile(r"\b(betting|casinos?|slots?|slot gacor|gambling|sportsbook|judi|togel|bandar|"
                         r"situs|sbobet|pokies|payday loans?|escorts?|essay writing|viagra|cialis|"
                         r"replica watches|bookmakers?)\b", re.I)
# a title that offers the domain itself for sale ("Bottlenose.com is for sale",
# "x.de - This website is for sale!"), which the page check missed when the
# broker's page said little else
_FOR_SALE_TITLE = re.compile(r"(\b[\w-]+\.[a-z]{2,}(?:\.[a-z]{2})?\s*(?:[-|—–:]\s*)?(?:is\s+)?(?:now\s+)?"
                             r"(?:available\s+)?for\s+sale\b|this website is for sale|^\s*[\w.-]+\s+is\s+for\s+sale\b)", re.I)
_LEAD_INS = {"today", "now", "sadly", "unfortunately", "so", "and", "but", "hi", "hello", "everyone",
             "friends", "customers", "update", "important", "announcement", "news", "notice"}


def _base(host: str | None) -> str:
    """'www.linkedin.com' -> 'linkedin.com', 'shop.acme.co.uk' -> 'acme.co.uk': the
    registrable domain, also for the generic hosts normalize.domain won't name."""
    from .portfolios import _SLD2, registrable
    h = (host or "").lower().strip(".").split(":")[0]
    reg = registrable(h)
    if reg:
        return reg
    labels = [x for x in h.split(".") if x]
    if len(labels) < 2:
        return h
    n = 3 if ".".join(labels[-2:]) in _SLD2 and len(labels) >= 3 else 2
    return ".".join(labels[-n:])


def _keys(domain: str, name: str | None) -> set[str]:
    """Compact spellings of the company: its name and its domain's first label
    (also without a 'get'/'try' prefix: getmetronome.com is Metronome)."""
    from ..normalize import name_key
    label = domain.split(".")[0].lower()
    out = {re.sub(r"[^a-z0-9]", "", label),
           re.sub(r"[^a-z0-9]", "", re.sub(r"^(get|try|use|join|go|hello|the|my)(?=..)", "", label))}
    if name:
        out |= {re.sub(r"[^a-z0-9]", "", name_key(name)), re.sub(r"[^a-z0-9]", "", name.lower())}
    return {k for k in out if len(k) >= 3}


_STOP = {"the", "our", "and", "for", "now", "new", "inc", "ltd", "llc", "you", "all", "its", "this", "that"}


def _names_company(clause: str, keys: set[str]) -> bool:
    """The clause names the company: a spelling of it, or a word that begins one
    ('Klaus has shut down' on klausai.com, 'SPR is now part of' on sprtherapeutics.com)."""
    compact = re.sub(r"[^a-z0-9]", "", clause)
    if any(k in compact for k in keys):
        return True
    words = [w for w in re.findall(r"[a-z0-9]+", clause) if len(w) >= 3 and w not in _STOP]
    return any(k.startswith(w) or w.startswith(k) for w in words[-3:] for k in keys)


def _related(domain: str, name: str | None, target: str) -> bool:
    """A redirect target that carries the company's name: a rename or a new home
    ('acme.com' -> 'acmehq.com'), not a stranger's site."""
    label = re.sub(r"[^a-z0-9]", "", target.split(".")[0].lower())
    words = {w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if len(w) >= 4}
    return bool(label) and any(k in label or label in k for k in _keys(domain, name) | words if len(k) >= 4)


def _clause(text: str, end: int) -> str:
    """The words before `end` back to the start of their sentence or heading."""
    before = text[max(0, end - 90):end]
    before = re.sub(r"\b(inc|ltd|co|corp|llc|plc|gmbh|s\.a)\.", r"\1", before, flags=re.I)
    return re.split(r"[.!?](?=\s|$)|[;:|•\n]|\s[-–—]\s|\s{2,}", before)[-1].strip()


def _subject_ok(text: str, m: re.Match, domain: str, name: str | None) -> bool:
    """Is the company the subject of the notice the pattern matched? 'Acme has been
    acquired by', 'We are shutting down', "We've been acquired!": yes. 'Attack
    patterns we shut down', 'Our product lines are discontinued', 'X is now part of
    Acme' on Acme's own site: no."""
    clause = _clause(text, m.start()).lower()
    phrase = m.group(0).lower()
    if _names_company(clause, _keys(domain, name)):
        return True
    last = clause.rstrip(",").split()[-1:] if clause else []
    opener = (not clause or clause.endswith(",") or bool(last and last[0] in _LEAD_INS)
              or (bool(last) and last[0] == "that"
                  and bool(re.search(r"announce|share|inform|report|excited|thrilled|sad|regret|proud", clause))))
    if phrase.startswith("we"):
        # 'we are shutting down', "we've been acquired" announce; a bare 'we shut down'
        # after a noun is what the company does to something else
        return bool(re.match(r"we('re|'ve| are| have| had)\b", phrase)) or opener
    if re.match(r"(company|business) ", phrase):
        return opener or bool(last and last[0] in ("the", "this", "our"))
    return bool(re.search(r"\b(we|the company|our company|this company|the business|our business|"
                          r"our team|the team)\s*$", clause)
                or re.match(r"(the|our|this) company\b", clause)
                # "we've run out of cash and are shutting down": the verb agrees with 'we'
                or (re.match(r"(are|have) ", phrase) and re.search(r"\bwe\b", clause)))


def _notice(text: str, domain: str, name: str | None) -> tuple[str, re.Match] | None:
    """('acquired' | 'shutdown', match) for a notice the company is the subject of.
    An acquisition is looked for first: 'Acme is joining Bigco ... the app shuts down'."""
    text = text.replace("\u2019", "'")
    for kind, rx in (("acquired", _ACQUIRED), ("shutdown", _SHUTDOWN)):
        for m in rx.finditer(text):
            if _subject_ok(text, m, domain, name):
                return kind, m
    # 'Instacart is winding down the Caper Cart business': the company belongs to someone else
    for m in re.finditer(r"\b(is|are) (winding|shutting) down (the |its |our )?", text, re.I):
        subject = _clause(text, m.start())
        owner = subject.split()[-1:] if subject else []
        if not owner or not owner[0][:1].isupper() or re.search(r"\b(we|our|us)\b", subject, re.I):
            continue
        after = text[m.end():m.end() + 40].lower()
        if _names_company(" ".join(after.split()[:3]), _keys(domain, name)):
            return "owned", m
    return None


_robots_cache: dict[str, bool] = {}


def _robots_ok(domain: str) -> bool:
    """robots.txt check with a short timeout (the generic helper waits too long
    for a crawl of every company in the graph)."""
    import urllib.robotparser
    from ._portfolio import _AGENT_TOKENS
    status, _, body = _get(f"https://{domain}/robots.txt", timeout=6)
    if status == 429 or status >= 500:
        return False  # busy or broken: read nothing this time, as the crawler's helper does
    if status != 200 or "<html" in body[:500].lower():
        return True  # no robots.txt, or nothing answered (then the visit fails on its own)
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(body.splitlines())
    return all(rp.can_fetch(ua, f"https://{domain}/") for ua in (user_agent(), *_AGENT_TOKENS))


def _registrable(host: str | None) -> str:
    from .portfolios import registrable
    return registrable(host) or (host or "")


def _dns(host: str) -> str:
    return dnscheck.status(host)


def _text(page: str) -> tuple[str, str]:
    """(title, first visible text)."""
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    title = _html.unescape(" ".join(m.group(1).split()))[:200] if m else ""
    body = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", page, flags=re.I | re.S)
    body = _html.unescape(re.sub(r"<[^>]+>", " ", body))
    return title, " ".join(body.split())[:4000]


class _Hops(urllib.request.HTTPRedirectHandler):
    """Remembers where a site forwarded to, so a forward to a host that then
    fails still says where the site went."""

    def __init__(self) -> None:
        self.hops: list[str] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops.append(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _decode(raw: bytes, charset: str | None) -> str:
    if raw[:2] == b"\x1f\x8b":  # compressed even though we asked for identity
        import gzip, zlib
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            try:
                raw = zlib.decompressobj(31).decompress(raw)
            except zlib.error:
                pass
    try:
        return raw.decode(charset or "utf-8", "replace")
    except LookupError:  # a charset Python doesn't know
        return raw.decode("utf-8", "replace")


def _get(url: str, timeout: float | None = None) -> tuple[int, str, str]:
    """(status, final URL, body). Status 0: no server took the connection; -1: our
    resolver failed the name; -2: a server took it and then sent nothing (some stall
    a client they take for a bot). A forward to another site whose server then
    fails is still the answer: (301, where it forwards, "") (Brazen to Radancy)."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent(), "Accept-Encoding": "identity",
                                               "Accept": "text/html,application/xhtml+xml"})
    hops = _Hops()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_CTX), hops)
    try:
        with opener.open(req, timeout=timeout or _TIMEOUT) as r:
            return r.status, r.geturl(), _decode(read_capped(r, _MAX_BYTES), r.headers.get_content_charset())
    except urllib.error.HTTPError as e:
        try:
            body = read_capped(e, _MAX_BYTES).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, e.geturl() or url, body
    except Exception as e:
        if hops.hops and _base(urllib.parse.urlsplit(hops.hops[-1]).hostname) != _base(urllib.parse.urlsplit(url).hostname):
            return 301, hops.hops[-1], ""
        if isinstance(e, urllib.error.URLError):
            # the name didn't resolve here although DNS servers know it: our resolver, not the site
            return (-1 if isinstance(e.reason, socket.gaierror) else 0), url, ""
        if isinstance(e, socket.gaierror):
            return -1, url, ""
        return -2, url, ""  # raised after the connection was made: urlopen wraps what comes before


def _quote(text: str, m: re.Match) -> str:
    a, b = max(0, m.start() - 80), min(len(text), m.end() + 120)
    return ("…" if a else "") + text[a:b].strip() + ("…" if b < len(text) else "")


def check(domain: str, name: str | None = None) -> dict:
    today = time.strftime("%Y-%m-%d")
    r: dict = {"checked": today}
    bare, www = _dns(domain), _dns("www." + domain)
    if bare == "gone" and www == "gone":
        return {**r, "v": "dead", "why": "dns", "ev": "the domain no longer resolves"}
    if bare == "error" and www == "error":
        return {**r, "v": "unknown", "why": "dnserror", "ev": "DNS servers gave no usable answer"}
    home = f"https://{domain}/" if bare == "ok" else f"https://www.{domain}/"
    if not _robots_ok(domain if bare == "ok" else "www." + domain):
        return {**r, "v": "unknown", "why": "robots"}
    tries = (home, f"http://{domain}/") if bare == "ok" else (home, f"http://www.{domain}/")
    if bare == "ok" and www == "ok":  # many sites answer only on www, the bare name resolving to nothing
        tries += (f"https://www.{domain}/", f"http://www.{domain}/")
    lookup_failed = False
    stalls = []  # per address that a server took: did it stall?
    first = None
    for url in tries:
        status, final, body = _get(url)
        if status == -1:
            lookup_failed = True
            continue
        stalls.append(status == -2)
        if status <= 0:
            continue
        v = _page(dict(r), status, final, body, domain, name)
        # a dead answer on one address isn't the site's last word: Emerald Logic's
        # https shows a host's "Site not found" while http forwards to its new name
        if v["v"] not in ("dead", "unreachable") or not _retry(v.get("why") or ""):
            return v
        first = first or v
    if first:
        return first
    if stalls and all(stalls):  # a server someone still runs, which wouldn't talk to us on any address
        return {**r, "v": "unknown", "why": "silent", "ev": "every address takes the connection and sends nothing"}
    if lookup_failed:
        return {**r, "v": "unknown", "why": "dnserror", "ev": "our resolver failed to look the name up"}
    return {**r, "v": "unreachable", "why": "no answer", "ev": "nothing answered on http or https"}


def _retry(why: str) -> bool:
    """A dead answer worth asking the site's other addresses about: a host's
    placeholder, a blank page or an error, not a parked or squatted domain."""
    return why in ("placeholder", "empty") or why.startswith("http ")


def _page(r: dict, status: int, final: str, body: str, domain: str, name: str | None) -> dict:
    """The verdict on one address's answer."""
    # one hop of meta-refresh or script redirect, common on parked and moved domains
    m = re.search(r"""http-equiv=["']?refresh["']?[^>]*url=([^"'>\s]+)|window\.location(?:\.href)?\s*=\s*["']([^"']+)""",
                  body[:20000], re.I)
    if m and len(body) < 20000:
        target = urllib.parse.urljoin(final, (m.group(1) or m.group(2)).strip())
        if urllib.parse.urlsplit(target).path.rstrip("/") == "/lander":
            return {**r, "v": "dead", "why": "parked", "ev": "redirects to a /lander page, the standard domain-parking landing page"}
        s2, f2, b2 = _get(target)
        if s2 > 0:
            status, final, body = s2, f2, b2
    # a page that is only a frame around another site: judge the framed site
    fr = re.search(r"<frame[^>]+src=[\"']?(https?://[^\"'\s>]+)|<iframe[^>]+src=[\"']?(https?://[^\"'\s>]+)[^>]*(100%|100vh)", body[:5000], re.I)
    if fr and len(re.sub(r"<[^>]+>", "", body).strip()) < 200:
        framed = _base(urllib.parse.urlsplit(fr.group(1) or fr.group(2)).hostname)
        if framed in _REGISTRARS or framed in _PARK_HOSTS or framed in _RESELLERS:
            return {**r, "v": "dead", "why": "parked", "ev": f"the domain only frames {framed}"}
        if framed in _FRAMES or framed in _SOCIAL or framed in _HOSTING_HOSTS:
            return {**r, "v": "dead", "why": "placeholder", "ev": f"the domain only frames {framed}"}
        if framed and framed != _base(domain):
            return {**r, "v": "moved", "to": framed, "ev": f"the page frames {framed}"}
    host = _base(urllib.parse.urlsplit(final).hostname)
    home_base = _base(domain)
    title, text = _text(body)
    head = f"{title} {text[:2500]}"
    r["final"] = final[:200]
    if host in _PARK_HOSTS or host in _RESELLERS or any(host.endswith("." + p) for p in _PARK_HOSTS):
        return {**r, "v": "dead", "why": "parked", "ev": f"redirects to {host}, a domain marketplace"}
    if host != home_base and _SQUAT.search(host.split(".")[0]) and not _related(domain, None, host):
        return {**r, "v": "dead", "why": "squatted", "ev": f"redirects to {host}, an unrelated spam site"}
    pm = _PARKED.search(head) or _PARKED_WEAK.search(title) or (len(text) < 1500 and _PARKED_WEAK.search(head))
    if pm:
        return {**r, "v": "dead", "why": "parked", "ev": _quote(head, pm)}
    if len(text) < 1500 and (mk := _PARKED_MARKUP.search(body[:30000])):
        return {**r, "v": "dead", "why": "parked", "ev": f"a domain-parking service's page ({mk.group(0)})"}
    if host != home_base and (host in _HOSTING_HOSTS or host in _REGISTRARS or host in _SOCIAL or host in _FRAMES):
        return {**r, "v": "dead", "why": "placeholder", "ev": f"redirects to {host}"}
    if _CF_GONE.search(title):
        return {**r, "v": "dead", "why": "placeholder", "ev": f"Cloudflare reports the site's server is gone: {title}"}
    if _BLOCKED.search(title) or (status in (401, 403, 429) and len(text) < 1500):
        return {**r, "v": "unknown", "why": "blocked", "ev": title or f"http {status}"}
    ph = _PLACEHOLDER.search(body[:30000]) if len(text) < 1500 else None
    if ph:
        return {**r, "v": "dead", "why": "placeholder", "ev": _quote(head, _PLACEHOLDER.search(head)) if _PLACEHOLDER.search(head) else ph.group(0)}
    if lq := _LIQUIDATION.search(head):
        return {**r, "v": "dead", "why": "shutdown", "ev": _quote(head, lq)}
    nt = _notice(head, domain, name)
    if nt and nt[0] == "shutdown":
        return {**r, "v": "dead", "why": "shutdown", "ev": _quote(head, nt[1])}
    if nt:
        return {**r, "v": "acquired", "why": "notice", "ev": _quote(head, nt[1]), "to": host if host != home_base else None}
    if host and host != home_base:
        # a new home names the company; a stranger's site doesn't
        named = _mentions(body, title, text, domain, name) if name else None
        return {**r, "v": "moved", "to": host, "ev": f"redirects to {host}", "named": named, "title": title[:120]}
    if status >= 500:
        return {**r, "v": "unreachable", "why": f"http {status}", "ev": f"the server answers with error {status}"}
    if status in (404, 410) and len(text) < 400:
        return {**r, "v": "unreachable", "why": f"http {status}", "ev": f"the homepage is gone (error {status})"}
    if not title and len(text) < 30 and "<script" not in body.lower():
        return {**r, "v": "unreachable", "why": "empty", "ev": "the homepage is blank"}
    if status in (402, 423):  # the host has suspended the site: unpaid, or locked
        return {**r, "v": "dead", "why": "placeholder", "ev": f"the host has suspended the site (error {status}): {title}"[:300]}
    if 400 <= status < 500:  # an error page is no live site, whatever it says
        return {**r, "v": "unknown", "why": "error", "ev": f"http {status}: {title}"[:300]}
    if name and len(text) > 200 and not _mentions(body, title, text, domain, name):
        return {**r, "v": "repurposed", "ev": f"the site no longer mentions {name}; it now reads: {title or text[:100]}"[:300]}
    return {**r, "v": "alive", "status": status, "title": title[:120]}


def _mentions(body: str, title: str, text: str, domain: str, name: str) -> bool:
    """Does the page still look like this company's? Its name or domain label
    anywhere in the title, text, image alt text or site-name metadata."""
    from ..normalize import name_key
    letters = [c for c in text[:3000] if c.isalpha()]
    if not letters or sum(not c.isascii() for c in letters) > 0.3 * len(letters):
        return True  # mostly non-Latin text: can't judge by spelling
    if text.count("{") > 20 and text.count(";") > 20:
        return True  # what we extracted is styles or script, not the page's words
    hay = name_key(" ".join([title, text, *re.findall(r'(?:alt|content|title)="([^"]{2,80})"', body[:300000])]))
    label = domain.split(".")[0]
    keys = {name_key(name), name_key(label), name_key(re.sub(r"^(get|try|use|join|go|hello|the|my)", "", label))}
    keys |= {name_key(w) for w in re.findall(r"[A-Za-z][A-Za-z0-9]+", name or "")
             if len(w) >= 5 and w.lower() not in _GENERIC_WORDS}
    keys = {k for k in keys if len(k) >= 4 and not k.isdigit()}
    return not keys or any(k in hay for k in keys)


_LEGAL_WORDS = {"inc", "llc", "ltd", "corp", "co", "ag", "sa", "gmbh", "plc", "bv", "pvt", "the", "gaming"}
_GENERIC_WORDS = set("""technology technologies network networks capital group labs systems software
solutions global digital media health energy services partners holdings international company
interactive mobile online games studio studios ventures limited corporation""".split())


# derived sources: their domains are copies of other sources' (and an acquisition
# found in SEC filings is looked for only after these checks)
_DERIVED = (SOURCE, "dns_liveness", "sec_acquisitions")


def _domains() -> dict[str, str | None]:
    """Company domain -> a name for it (portfolio pages and registers first). Only
    sources whose records may be passed on: a domain or name that only a restricted
    source gives is not checked, and nothing about it is staged."""
    out: dict[str, str | None] = {}
    for s in sorted(staged_sources(), key=lambda s: s != "yc"):
        if s in _DERIVED or s in NOT_REDISTRIBUTED:
            continue
        for rec in read_staging(s, "company"):
            # as the matcher reads it: "entangl.com," is entangl.com, a link to a
            # shared host (calendly.com, linktr.ee) no company's site
            d = host_of(rec.get("domain") or (rec.get("ids") or {}).get("domain"))
            if d:
                if not out.get(d) and rec.get("name") and rec["name"].lower() != d:
                    out[d] = rec["name"]
                out.setdefault(d, None)
    return out


def fetch(refresh: bool = False, max_age: int | None = None, budget: int | None = None) -> None:
    """Check every company domain not yet checked. With max_age (days), also recheck
    up to `budget` older verdicts, oldest first: a rolling refresh that revisits the
    whole set every few weeks without checking it all in one night."""
    _RAW.mkdir(parents=True, exist_ok=True)
    if _dns(f"{uuid.uuid4().hex}.com") != "gone":
        raise RuntimeError("this network's resolver answers for nonexistent domains; "
                           "a liveness check would be meaningless here")
    results = {} if refresh or not _RESULTS.exists() else json.loads(_RESULTS.read_text())
    names = _domains()
    # VCGRAPH_WEB_RECHECK=repurposed,shutdown re-runs those verdicts after a rule change
    again = {x.strip() for x in os.environ.get("VCGRAPH_WEB_RECHECK", "").split(",") if x.strip()}
    todo = sorted(d for d in names if d not in results
                  or results[d].get("v") == "unreachable" and results[d].get("checked") != time.strftime("%Y-%m-%d")
                  or results[d].get("v") in again or results[d].get("why") in again
                  or results[d].get("why") == "dnserror"
                  # deaths judged before DNS was asked directly ("v2") are judged again once
                  or results[d].get("v") == "dead" and results[d].get("why") in ("dns", "unreachable")
                  and not results[d].get("v2"))
    if max_age:
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - max_age * 86400))
        stale = sorted((results[d].get("checked") or "", d) for d in names
                       if d in results and (results[d].get("checked") or "") < cutoff)
        have = set(todo)
        todo += [d for _, d in stale[:budget] if d not in have]
    print(f"  checking {len(todo)} company websites ({len(results)} cached)", flush=True)
    lock = threading.Lock()
    done = 0
    with ThreadPoolExecutor(_WORKERS) as pool:
        futs = {pool.submit(_safe_check, d, names.get(d)): d for d in todo}
        for fut in as_completed(futs):
            d = futs[fut]
            with lock:
                prev = results.get(d)
                res = fut.result()
                res["v2"] = True
                if res.get("why") == "no answer":
                    # no server, again: dead only once a quiet look (below) agrees
                    since = _down_since(prev)
                    if since and since < res["checked"]:
                        res["since"] = since
                elif prev and prev.get("v") == "unreachable" and res.get("v") == "unreachable":
                    res.update(_twice(res, f"on {prev['checked']} and {res['checked']}"))  # down on two separate days
                results[d] = res
                done += 1
                if done % 5000 == 0:
                    save_json(_RESULTS, results)
                    print(f"  {done}/{len(todo)}", flush=True)
    save_json(_RESULTS, results)
    # second look, slowly, at every site that didn't answer: a busy crawl drops some
    again = [d for d, r in results.items() if r.get("v") == "unreachable" and r.get("checked") == time.strftime("%Y-%m-%d") and not r.get("second")]
    print(f"  second look at {len(again)} unreachable sites", flush=True)
    global _TIMEOUT
    _TIMEOUT = 25  # slowly: some hosts take 20 seconds to say their server is gone
    with ThreadPoolExecutor(128) as pool:  # different hosts each: only the timeout is slow
        for i, (d, res) in enumerate(zip(again, pool.map(lambda d: _safe_check(d, names.get(d)), again)), 1):
            if res.get("why") == "no answer":
                # the same night's two tries aren't two days: a crawl this size drops
                # sites that answer when asked alone (Astronics, BioGaia)
                if results[d].get("since"):
                    res["since"] = results[d]["since"]
            elif res.get("v") == "unreachable":
                res.update(_twice(res, "on two separate attempts"))
            res["second"] = True
            res["v2"] = True
            results[d] = res
            if i % 2000 == 0:
                save_json(_RESULTS, results)
                print(f"  second look {i}/{len(again)}", flush=True)
    save_json(_RESULTS, results)
    # and a slow look at sites whose names our resolver failed under load
    today = time.strftime("%Y-%m-%d")
    slow = [d for d, r in results.items() if r.get("why") == "dnserror" and r.get("checked") == today
            and (r.get("ev") or "").startswith("our resolver")]
    print(f"  slow look at {len(slow)} sites our resolver failed to look up", flush=True)
    _TIMEOUT = 15
    with ThreadPoolExecutor(24) as pool:
        for i, (d, res) in enumerate(zip(slow, pool.map(lambda d: _safe_check(d, names.get(d)), slow)), 1):
            res["v2"] = True
            results[d] = res
            if i % 2000 == 0:
                save_json(_RESULTS, results)
                print(f"  slow look {i}/{len(slow)}", flush=True)
    save_json(_RESULTS, results)
    # a quiet look at sites that had no server on an earlier day and again tonight:
    # dead only if, asked alone, nothing takes a connection on the web ports. In
    # batches, each between two checks that this machine is online: answers from a
    # batch the network dropped during count for nothing.
    down = [d for d, r in results.items() if r.get("why") == "no answer" and r.get("checked") == today
            and r.get("since") and r["since"] < today]
    print(f"  quiet look at {len(down)} sites down on an earlier day too", flush=True)
    _TIMEOUT = 20
    with ThreadPoolExecutor(32) as pool:
        for start in range(0, len(down), 500):
            batch = down[start:start + 500]
            if not _online():
                print("  this machine is offline: quiet look stopped", flush=True)
                break
            answers = list(pool.map(lambda d: _confirm(d, names.get(d)), batch))
            if not _online():
                print("  this machine went offline: quiet look stopped", flush=True)
                break
            for d, res in zip(batch, answers):
                since = results[d]["since"]
                if res.get("why") == "no answer" and not res.pop("unsure", False):
                    res.update(_twice(res, f"on {since} and {today}"))
                if res.get("why") in ("no answer", "unreachable"):
                    res["since"] = since
                res["v2"] = True
                results[d] = res
            save_json(_RESULTS, results)
            print(f"  quiet look {start + len(batch)}/{len(down)}", flush=True)
    check_mail(results)
    save_json(_RESULTS, results)
    print(f"  {dict(__import__('collections').Counter(r['v'] for r in results.values()))}", flush=True)


# deaths a domain's working mail calls into doubt: in a hand-checked sample, 15 of
# 20 such companies had been bought, renamed or were still running (Stem CentRx,
# AbbVie's; Hybrigenics, listed), against 5 of 24 whose domain takes no mail
_MAIL_VETO = {"unreachable", "placeholder", "parked", "squatted", "dns"}
_MAIL_MAX_AGE = 30


def mail_only(r: dict) -> bool:
    """A dead site on a domain whose mail still goes to a mailbox: no death."""
    return r.get("v") == "dead" and r.get("why") in _MAIL_VETO and r.get("mail") == "yes"


def check_mail(results: dict[str, dict]) -> None:
    """Ask DNS where each dead site's domain takes its mail (dnscheck.mail), at most
    monthly; an unanswered question is asked again next time."""
    today = time.strftime("%Y-%m-%d")
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - _MAIL_MAX_AGE * 86400))
    todo = [d for d, r in results.items() if r.get("v") == "dead" and r.get("why") in _MAIL_VETO
            and (r.get("mail_checked") or "") < cutoff]
    print(f"  mail of {len(todo)} dead sites' domains", flush=True)
    with ThreadPoolExecutor(48) as pool:
        for d, m in zip(todo, pool.map(dnscheck.mail, todo)):
            if m != "error":
                results[d]["mail"], results[d]["mail_checked"] = m, today


def _down_since(prev: dict | None) -> str | None:
    """The first day of a run of checks on which no server answered."""
    if prev and (prev.get("why") == "no answer"
                 or prev.get("v") == "dead" and prev.get("why") == "unreachable"):
        return prev.get("since") or prev.get("checked")
    return None


def _listening(domain: str, timeout: float = 6) -> bool | None:
    """Whether a server takes a connection on a web port, at the bare name or www;
    None when we couldn't ask: our resolver failed a name DNS servers know, or this
    machine has no network (a flooded resolver says NXDOMAIN, which is no death)."""
    unsure = False
    for host in (domain, "www." + domain):
        known = _dns(host)
        if known == "gone":
            continue
        if known != "ok":
            unsure = True
            continue
        for port in (443, 80):
            try:
                socket.create_connection((host, port), timeout=timeout).close()
                return True
            except socket.gaierror:
                unsure = True
                break
            except OSError as e:
                if e.errno in (errno.ENETUNREACH, errno.ENETDOWN):
                    unsure = True
    return None if unsure else False


def _online() -> bool:
    """Whether this machine reaches the web at all: a quiet look run while the
    network is down would call every site it asks about dead."""
    for host in ("www.wikipedia.org", "www.cloudflare.com", "www.google.com"):
        try:
            socket.create_connection((host, 443), timeout=6).close()
            return True
        except OSError:
            continue
    return False


def _confirm(d: str, name: str | None) -> dict:
    """A site with no server on two days, asked once more alone. Nothing taking a
    connection is no answer; a server that does gets a full check, whose answer
    stands (a forward to its own broken https is no answer either)."""
    up = _listening(d)
    if not up:
        return {"checked": time.strftime("%Y-%m-%d"), "v": "unreachable", "why": "no answer",
                "ev": "nothing answered on http or https", **({"unsure": True} if up is None else {})}
    return _safe_check(d, name)


def _twice(res: dict, when: str) -> dict:
    """A site that failed twice. Only no server at all counts as dead: an error page or
    a blank page comes from a server someone still runs, and bot walls send both."""
    if res.get("why") == "no answer":
        return {"v": "dead", "why": "unreachable", "ev": f"{res.get('ev')}, {when}"}
    return {"v": "unknown", "why": "error", "ev": f"{res.get('ev')}, {when}"}


def _safe_check(d: str, name: str | None = None) -> dict:
    try:
        return check(d, name)
    except Exception as e:  # one odd site never stops the run
        return {"checked": time.strftime("%Y-%m-%d"), "v": "unknown", "why": repr(e)[:120]}


def judge(d: str, r: dict, name: str | None) -> dict:
    """The verdict on stored evidence, under today's rules: a check keeps the
    final URL, the redirect target and a quote of any notice, so rules made since
    (whose subject a notice has, where a redirect leads) apply without visiting
    the site again. A redirect checked before targets were tested for the
    company's name is judged by the target's domain alone."""
    v, why = r.get("v"), r.get("why")
    # a redirect called spam by a rule since narrowed: judged again as a redirect
    sq = re.match(r"redirects to (\S+), an unrelated spam site", r.get("ev") or "") if why == "squatted" else None
    if sq and (not _SQUAT.search(sq.group(1).split(".")[0]) or _related(d, name, sq.group(1))):
        return judge(d, {**r, "v": "moved", "why": None, "to": sq.group(1), "ev": None}, name)
    if v == "alive" and _FOR_SALE_TITLE.search(r.get("title") or ""):
        return {**r, "v": "dead", "why": "parked", "ev": f"the page offers the domain for sale: {r['title']}"[:300]}
    # a games company's own site may sell casino games, but a games company's
    # lapsed domain is what gambling sites buy: the title must name the company
    title = r.get("title") or ""
    if v == "alive" and name and _SPAM_TITLE.search(title) and not (
            _FREE_PLAY.search(title) and not _REAL_MONEY.search(title)
            and _GAME_MAKER.search(f"{name} {d.split('.')[0]}")):
        from ..normalize import name_key
        label = re.escape(re.sub(r"^(get|try|join|use|go|hey)(?=[a-z]{4})", "", d.split(".")[0]))
        # Betsperts' own betting site names itself, Card Player Media's says
        # "Card Player", gig.com's "GiG Software"; "ankeena.com – slot online"
        # only repeats the domain (lower case, as an address; "Cherry.se" is a brand)
        title = re.sub(rf"(www\.)?{re.escape(d)}", " ", r["title"])
        core = " ".join(w for w in re.findall(r"[A-Za-z0-9]+", name)
                        if w.lower() not in _GENERIC_WORDS | _LEGAL_WORDS)
        keys = {k for k in (name_key(name), name_key(core)) if len(k) >= 4}
        brand = re.search(rf"\b{label}\b", title, re.I)
        # the label as a word, or written in capitals before its TLD ("GCO.GG")
        if not any(k in name_key(title) for k in keys) and not (len(label) >= 3 and brand and (
                not title[brand.end():].startswith(".") or brand.group(0).isupper())):
            return {**r, "v": "dead", "why": "squatted",
                    "ev": f"the domain now serves an unrelated site: {r['title']}"[:300]}
    if v == "moved":
        framed = (r.get("ev") or "").startswith("the page frames")
        final = urllib.parse.urlsplit(r.get("final") or "").hostname
        to = _base(r.get("to") if framed or not final else final)
        if to == _base(d):
            return {**r, "v": "alive"}
        if to in _PARK_HOSTS or to in _REGISTRARS or to in _RESELLERS:
            return {**r, "v": "dead", "why": "parked", "ev": f"redirects to {to}, a domain marketplace or registrar"}
        # a site builder's own old domain (Framer's) is no placeholder
        if (to in _SOCIAL or to in _HOSTING_HOSTS or to in _FRAMES) and not _related(d, name, to):
            return {**r, "v": "dead", "why": "placeholder", "ev": f"redirects to {to}"}
        if _SQUAT.search(to.split(".")[0]) and not _related(d, name, to):
            return {**r, "v": "dead", "why": "squatted", "ev": f"redirects to {to}, an unrelated spam site"}
        named = r.get("named")
        if named is True or (named is None and _related(d, name, to)):
            return {**r, "to": to}
        return {**r, "v": "unrelated", "to": to}  # a stranger's site: no verdict either way
    if (v == "dead" and why == "shutdown") or v == "acquired":
        nt = _notice(r.get("ev") or "", d, name)
        if nt and nt[0] == "shutdown":
            return {**r, "v": "dead", "why": "shutdown"}
        if nt:
            return {**r, "v": "acquired", "why": "notice"}
        # the notice was about someone else: the site itself answered
        final = _base(urllib.parse.urlsplit(r.get("final") or "").hostname)
        if final and final != _base(d):
            return judge(d, {**r, "v": "moved", "to": final, "why": None}, name)
        return {**r, "v": "alive", "why": None}
    return r


def buyer_site(r: dict) -> str | None:
    """The domain a stranger's redirect leads to, when it could be a buyer's
    site: not a search page, app store, code host, store listing or hosted page."""
    parts = urllib.parse.urlsplit(r.get("final") or "")
    host = (parts.hostname or "").lower()
    to = r.get("to")
    if not to or host in _NOT_BUYER_HOSTS or to in _NOT_BUYER_BASES or to in _HOSTING_HOSTS:
        return None
    if _PORTAL_SECTIONS.match(host) or _LANDING_PATH.search(parts.path or ""):
        return None
    if to in ("google.com", "apple.com") and not host:
        return None  # a big company's site, but no page we saw: no buyer to go by
    return to


def scrub(text: str) -> str:
    """A quote from a site, without the email addresses and phone numbers in it:
    the graph is shared, and they say nothing about the company's fate."""
    return _scrub_contacts(text or "") or ""


def parse() -> dict[str, int]:
    results = json.loads(_RESULTS.read_text()) if _RESULTS.exists() else {}
    names = _domains() if results else {}
    with StagingWriter(SOURCE) as w:
        for d, r in sorted(results.items()):
            if d not in names:
                continue  # checked once, but no source we may pass on gives this domain now
            r = judge(d, r, names.get(d))
            v = r.get("v")
            if v not in ("dead", "acquired", "moved", "alive", "repurposed", "unrelated"):
                continue
            rec = {"kind": "company", "key": d, "name": d, "domain": d, "ids": {"domain": d}}
            if v == "moved" and r.get("to") and r["to"] != d:
                rec["moved_to"] = r["to"]  # the resolver joins it to a same-named company there
            if v == "unrelated" and d not in _NOT_BUYER_BASES and (to := buyer_site(r)):
                # another name's site: the resolver decides whether that company
                # bought this one (see resolve.forwards)
                rec["forwards_to"], rec["checked"] = to, r["checked"]
            w.write(rec)
            if v in ("repurposed", "unrelated"):
                continue  # a site that no longer names the company is often a rename or merger: no verdict here
            if mail_only(r):
                continue  # the site is gone but the domain's mail still runs: a sale or a rename as often as a death
            if v == "dead":
                own_words = r.get("why") == "shutdown"
                w.write({"kind": "outcome", "company_key": d,
                         "status": "closed" if own_words else "presumed_closed",
                         "basis": "reported" if own_words else "inferred",
                         "as_of": r["checked"], "detail": f"website check: {r.get('why')}: {scrub(r.get('ev', ''))}"[:400],
                         "url": f"https://{d}/"})
            elif v == "acquired":
                w.write({"kind": "outcome", "company_key": d, "status": "acquired", "basis": "reported",
                         "as_of": r["checked"], "detail": f"website check: {scrub(r.get('ev', ''))}"[:400],
                         "url": f"https://{d}/"})
            else:
                w.write({"kind": "outcome", "company_key": d, "status": "operating", "basis": "inferred",
                         "as_of": r["checked"],
                         "detail": f"website check: {'redirects to ' + r['to'] if v == 'moved' else 'site is live'}"})
        return w.counts
