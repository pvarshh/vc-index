"""Normalization shared by connectors and the resolver."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import unquote, urlsplit

# A legal form at the end of a name, with the punctuation around it ('..., L.L.C.',
# ' Co., Ltd'). Only at the end: 'KK Fund', 'Ag Fund' and 'Company Ventures' are names.
_LEGAL_TAIL = re.compile(
    r"[\s,.;(]*\b(l\.?l\.?c|inc|incorporated|corp|corporation|co|company|l\.?p|ltd|limited|"
    r"gmbh|ag|s\.?a|s\.?a\.?s|s\.p\.a|s\.r\.l|b\.?v|n\.?v|plc|pte|pty|llp|ab|oy|as|kk|spa|srl)\b[\s.,;)]*$",
)


def _strip_legal_tail(s: str) -> str:
    while True:
        m = _LEGAL_TAIL.search(s)
        if not m or not re.search(r"[a-z0-9]", s[:m.start()]):
            return s  # nothing left before it: the legal word is the name
        s = s[:m.start()]


_LEGAL_FOLDS = {"corporation": "co", "corp": "co", "company": "co", "incorporated": "inc", "limited": "ltd"}
_LEGAL_FOLD = re.compile(r"(?<=\S\s)(corporation|corp|company|incorporated|limited)\b")  # not a first word
_STATE_TAIL = re.compile(r"\s*/[a-z]{2,3}/?\s*$")  # SEC filers' state: 'ELITE PHARMACEUTICALS INC /NV/'


def strip_marks(s: str) -> str:
    """Trademark signs, which NFKD would spell out ('ClearView™ Audio')."""
    return re.sub("[\u2122\u00ae\u00a9\u2120]", "", s)


def name_key(name: str) -> str:
    """Normalize a firm/company name for matching: case, accents, punctuation,
    legal suffixes at the end. 'Kleiner Perkins Caufield & Byers, LLC' -> 'kleinerperkinscaufieldbyers'."""
    s = unicodedata.normalize("NFKD", strip_marks(name)).encode("ascii", "ignore").decode().lower()
    s = _strip_legal_tail(_STATE_TAIL.sub("", s))
    # a legal word inside a name is kept, one spelling of it: 'Aviation Industry
    # Corp. of China' is 'Aviation Industry Corporation of China'
    s = _LEGAL_FOLD.sub(lambda m: _LEGAL_FOLDS[m.group(1)], s)
    # 'The Charles Schwab Corporation'; not 'The Engine', whose 'The' is the name
    s = re.sub(r"^\s*the\s+(?=\S+\s+\S)", "", s)
    s = s.replace("&", " and ")
    s = re.sub(r"(?<=[a-z0-9])\s*\+\s*(?=[a-z0-9])", " and ", s)  # 'Cut+Dry' is 'Cut & Dry'
    s = re.sub(r"\band\b", " ", s)
    # symbols that are the name: '@Ventures' and 'Fund+' are not 'Ventures' and 'Fund'
    s = s.replace("@", "at").replace("+", "plus")
    return re.sub(r"[^a-z0-9]", "", s)


# Words that name a firm's legal or fund-management role rather than the firm:
# "Gaingels Ventures LLC" and "Gaingels Management LLC" both file as Gaingels.
_ROLE_WORDS = frozenset("""management managers manager advisors advisers advisor adviser gp llc lp llp inc
ltd limited co corp company the of and fund funds group holdings investments investment associates
partnership sarl gmbh ag sa bv plc pte pty kg""".split())
# Words that are part of a firm's brand: two names that carry different ones
# ("Signal Ventures", "Signal Capital") are different firms.
_BRAND_WORDS = frozenset("ventures venture vc capital partners partner equity".split())
_NUMERAL = re.compile(r"^(i{1,3}|iv|v|vi{1,3}|ix|x{1,3}|xi{1,3}|\d+)$")
_DOMAIN_NAME = re.compile(r"\s*([a-z0-9-]+)\.(club|vc|com|co|io|ventures|capital|fund|xyz|ai|net|org)\s*")


def firm_stem(name: str) -> tuple[str, frozenset[str], list[str], bool]:
    """(stem, brand words, core words, has a role word) of a firm name.
    'Gaingels Ventures LLC' -> ('gaingels', {'ventures'}, ['gaingels'], True);
    'Blast.club' -> ('blast', {}, ['blast'], False)."""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    m = _DOMAIN_NAME.fullmatch(s) or _DOMAIN_NAME.match(s)  # 'Blast.club', 'Blast.Club funds'
    if m:
        s = m.group(1) + " " + s[m.end():]
    words = re.findall(r"[a-z0-9]+", s.replace("&", " "))
    # fund numbers ('Accel Management Co. XII'), never a name's own first word ('17 Sigma')
    # or a single letter that is part of it ('Delta-V')
    core = [w for i, w in enumerate(words) if w not in _BRAND_WORDS and w not in _ROLE_WORDS
            and not (i and _NUMERAL.match(w) and (len(w) > 1 or w.isdigit()))]
    # a role word, or a name written as the firm's own domain, marks a firm's name
    # rather than a bare word that could be anything
    return ("".join(core), frozenset(_BRAND_CLASS[w] for w in words if w in _BRAND_WORDS), core,
            bool(m) or any(w in _ROLE_WORDS for w in words))


_LEGAL_WORDS = frozenset("""llc lp llp lllp inc incorporated ltd limited co corp corporation company sarl
gmbh ag sa bv plc pte pty kg""".split())
_MGMT_WORDS = frozenset("""management managers manager advisors advisers advisor adviser gp operations
the of and""".split())
# legal forms that are also words ('as', 'spa'): dropped only at the end of a name
# ('Healthcap VII Advisor AB')
_LEGAL_TAIL_WORDS = frozenset("ab as oy aps nv sas spa ltda".split())


def firm_strict_key(name: str) -> str:
    """A firm name without legal and management words, brand words by kind:
    'Longitude Capital Management Co., LLC' and 'Longitude Capital' -> 'longitude capital'."""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b([a-z])\.(?=[a-z]\b|[a-z]\.)", r"\1", s)  # 'l.l.c' -> 'llc'
    words = re.findall(r"[a-z0-9]+", s.replace("&", " "))
    while len(words) > 1 and words[-1] in (_LEGAL_TAIL_WORDS | _LEGAL_WORDS | _MGMT_WORDS):
        words.pop()
    return " ".join(_BRAND_CLASS.get(w, w) for i, w in enumerate(words)
                    if w not in _LEGAL_WORDS and w not in _MGMT_WORDS
                    and not (i and _NUMERAL.match(w) and (len(w) > 1 or w.isdigit())))


# brand words by kind: venture/ventures/vc are one kind; partners is the weakest
_BRAND_CLASS = {"ventures": "venture", "venture": "venture", "vc": "venture", "capital": "capital",
                "equity": "equity", "partners": "partners", "partner": "partners"}


def brands_agree(a: frozenset[str], b: frozenset[str]) -> bool:
    """Can two firm names with these brand kinds be the same firm? 'Capital Partners'
    and 'Partners' can; 'Capital Partners' and 'Venture Partners' cannot."""
    sa, sb = a - {"partners"}, b - {"partners"}
    return bool(sa & sb) if sa and sb else True


_GENERIC_HOSTS = {
    "facebook.com", "twitter.com", "x.com", "linkedin.com", "github.com",
    "angel.co", "wellfound.com", "crunchbase.com", "medium.com", "google.com",
    "sites.google.com", "wordpress.com", "blogspot.com", "tumblr.com",
    "youtube.com", "instagram.com", "apple.com", "itunes.apple.com",
    "play.google.com", "wix.com", "squarespace.com", "about.me", "t.co",
    "bit.ly", "goo.gl", "spotify.com", "linktr.ee", "substack.com", "notion.site",
    "carrd.co", "webflow.io", "calendly.com",
}


def domain(url: str | None) -> str | None:
    """Registrable-ish host for matching: 'https://www.Foo.com/x' -> 'foo.com'.
    Returns None for empty input and for hosts shared by many companies."""
    if not url:
        return None
    # a link as pages write them: "%20stardust.gg", "airsage.com%20",
    # "dreamlines.de ; http", "ascendhit,com"
    u = unquote(url).strip().strip(",;")
    u = re.split(r"[\s;]+|,(?=\s|$)", u)[0] if u else u
    if not u:
        return None
    if "://" not in u:
        u = "http://" + u
    try:
        host = (urlsplit(u).hostname or "").lower().rstrip(".").strip(",")
    except ValueError:
        return None
    if "." not in host and host.count(",") == 1:
        host = host.replace(",", ".")
    if not host or "." not in host:
        return None
    for prefix in ("www.", "www2.", "m."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    if host in _GENERIC_HOSTS or any(host.endswith("." + g) for g in _GENERIC_HOSTS):
        return None
    return host


def stage_of(round_type: str | None, round_code: str | None) -> str:
    """Collapse round type + series letter into the stage buckets the index
    adjusts for."""
    t = (round_type or "unknown").lower()
    c = (round_code or "").strip().upper()
    if t in ("pre_seed", "seed", "angel", "accelerator", "convertible_note",
             "equity_crowdfunding", "product_crowdfunding", "non_equity_assistance"):
        return "seed"
    if t == "venture":
        if c == "A":
            return "series_a"
        if c == "B":
            return "series_b"
        if c and c[0] in "CDEFGHIJ":
            return "series_c_plus"
        return "venture_unlabeled"
    if t in ("private_equity", "secondary", "post_ipo_equity", "post_ipo_debt"):
        return "late"
    if t == "debt":
        return "debt"
    if t == "grant":
        return "grant"
    return "other"


ISO2_TO_ISO3 = {
    "US": "USA", "GB": "GBR", "UK": "GBR", "DE": "DEU", "FR": "FRA", "CA": "CAN",
    "CN": "CHN", "IL": "ISR", "ES": "ESP", "CH": "CHE", "JP": "JPN", "IN": "IND",
    "NL": "NLD", "SE": "SWE", "SG": "SGP", "AU": "AUS", "IE": "IRL", "BR": "BRA",
    "KR": "KOR", "HK": "HKG", "FI": "FIN", "DK": "DNK", "NO": "NOR", "IT": "ITA",
    "BE": "BEL", "AT": "AUT", "RU": "RUS", "MX": "MEX", "AR": "ARG", "CL": "CHL",
    "CO": "COL", "ZA": "ZAF", "NG": "NGA", "KE": "KEN", "EG": "EGY", "AE": "ARE",
    "SA": "SAU", "TR": "TUR", "PL": "POL", "PT": "PRT", "CZ": "CZE", "EE": "EST",
    "LT": "LTU", "LV": "LVA", "UA": "UKR", "ID": "IDN", "MY": "MYS", "TH": "THA",
    "VN": "VNM", "PH": "PHL", "TW": "TWN", "NZ": "NZL", "LU": "LUX", "GR": "GRC",
    "HU": "HUN", "RO": "ROU", "BG": "BGR", "PK": "PAK", "BD": "BGD", "GH": "GHA",
    "PE": "PER", "UY": "URY", "QA": "QAT", "KW": "KWT", "BH": "BHR", "JO": "JOR",
    "LB": "LBN", "MA": "MAR", "TN": "TUN", "RW": "RWA", "UG": "UGA", "TZ": "TZA",
    "SN": "SEN", "CI": "CIV", "ET": "ETH", "IS": "ISL", "CY": "CYP", "MT": "MLT",
    "SI": "SVN", "SK": "SVK", "HR": "HRV", "RS": "SRB", "BY": "BLR", "KZ": "KAZ",
    "GE": "GEO", "AM": "ARM", "BM": "BMU", "KY": "CYM", "VG": "VGB", "BS": "BHS",
    "MU": "MUS", "LK": "LKA", "NP": "NPL", "CR": "CRI", "PA": "PAN", "EC": "ECU",
    "VE": "VEN", "DO": "DOM", "GT": "GTM", "PR": "PRI", "JM": "JAM", "TT": "TTO",
    "MC": "MCO", "LI": "LIE", "GI": "GIB", "IM": "IMN", "JE": "JEY", "GG": "GGY",
}


def iso3(code: str | None) -> str | None:
    """Accept alpha-2 or alpha-3 country codes; return alpha-3 or None."""
    if not code:
        return None
    c = code.strip().upper()
    if len(c) == 3 and c.isalpha():
        return c
    return ISO2_TO_ISO3.get(c)


# --- display names ------------------------------------------------------------

_MOJIBAKE = re.compile("[ÃÂ][\u0080-¿]|â€")
_LEGAL_TAIL_DISPLAY = re.compile(
    r"(,?\s+(inc|incorporated|l\.?l\.?c|l\.?l\.?l?\.?p|l\.?p|ltd|limited|corp|corporation|gmbh|ag|"
    r"s\.?a\.?s?|s\.?à\.? ?r\.?l|s\.?r\.?l|b\.?v|n\.?v|plc|pty|pte|oy|ab|a/s|k\.?k|pvt|private limited|"
    r"co\.? ltd|company limited)\.?)+\s*$", re.I)
_ROLE_TAIL = re.compile(r",?\s+(management( company| co\.?)?|managers?|advis[eo]rs?|gp( [ivx]+| \d+)?|"
                        r"general partner)\s*$", re.I)


def fix_mojibake(s: str) -> str:
    """'CorporaciÃ³n' -> 'Corporación': UTF-8 text a source decoded as Latin-1."""
    if not s or not _MOJIBAKE.search(s):
        return s
    for enc in ("cp1252", "latin-1"):
        try:
            return s.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return s


def _shouting(s: str) -> bool:
    letters = [c for c in s if c.isalpha()]
    return len(letters) >= 5 and all(c.isupper() for c in letters)


def display_name(names: list[str | None], firm: bool = False) -> str | None:
    """The name to show for a merged record. `names` are its sources' names in
    priority order. Prefers one without a legal suffix and not in capitals, then
    drops what is left of a legal tail: 'Knopp Biosciences LLC' -> 'Knopp
    Biosciences'; for a firm also the filing entity's role, 'Acrew Capital
    Management, L.P.' -> 'Acrew Capital' (only after a legal suffix, so 'Excel
    Venture Management' stays)."""
    cands = [" ".join(fix_mojibake(n).split()) for n in names if n and n.strip()]
    if not cands:
        return None
    # a bare domain ("qfactor.com", a portfolio card with no name) is the last resort
    domainish = lambda c: bool(re.fullmatch(r"[\w-]+(\.[\w-]+)*\.[a-z]{2,}", c.lower()))
    best = min(range(len(cands)), key=lambda i: (domainish(cands[i]),
                                                 bool(_LEGAL_TAIL_DISPLAY.search(cands[i])),
                                                 _shouting(cands[i]), i))
    n = cands[best]
    m = _LEGAL_TAIL_DISPLAY.search(n)
    if m and m.start() >= 2:
        n = n[:m.start()].rstrip(" ,")
        if firm:
            r = _ROLE_TAIL.search(n)
            if r and r.start() >= 2:
                n = n[:r.start()].rstrip(" ,")
    return n
