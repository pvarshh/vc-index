"""Contact details out of quoted text.

The graph quotes company websites and filings as evidence ("site says: we have
shut down"). Those pages carry people's email addresses and phone numbers, which
say nothing about a company's fate and must not be republished. `scrub` replaces
them with "[email]" and "[phone]" and leaves dates, amounts, years, IP addresses
and filing numbers alone.
"""
from __future__ import annotations

import html
import re
import unicodedata
from urllib.parse import unquote

_TLD = r"[a-z]{2,24}\b"
_EMAILS = [
    # name@site.com, also spaced out: 'name @ site . com'
    re.compile(r"[\w.+-]+\s*@\s*[\w-]+(?:\s*\.\s*[\w-]+)*\s*\.\s*" + _TLD, re.I),
    # name [at] site [dot] com, name (at) site.com
    re.compile(r"[\w.+-]+\s*[\[({<]\s*at\s*[\])}>]\s*[\w-]+"
               r"(?:\s*(?:\.|[\[({<]\s*dot\s*[\])}>])\s*[\w-]+)*?\s*(?:\.|[\[({<]\s*dot\s*[\])}>])\s*" + _TLD, re.I),
    # name at site dot com (both words spelled out: 'visit us at acme.com' stays)
    re.compile(r"\b[\w.+-]+\s+at\s+[\w-]+(?:\s+dot\s+[\w-]+)*?\s+dot\s+" + _TLD, re.I),
    # what's left of one cut short in a quote ('webmaster@acre...') or without a suffix
    re.compile(r"[\w.+-]*\w@\w[\w-]*(?:\.[\w-]*)*"),
]

# kept as they are: ISO dates and times, IP addresses, filing numbers ('File No.
# 021-123456', 'CIK 0001579091', 'CUSIP 682876105')
_KEEP = re.compile(
    r"(?<![\d.\-/])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?(?![\d\-/])"
    r"|(?<![\d.\-])\d{1,3}(?:\.\d{1,3}){3}(?![\d.\-])"
    r"|\b(?:cusip|cik|crd|isin|lei|ein|duns|uei|isbn(?:-1[03])?|issn|ean|upc|vat|nip|regon|krs)\.?:?\s*#?\s*[\w-]+"
    r"|\bfile\s*(?:no|number|#)\.?:?\s*#?\s*\d{3}-\d{5,6}(?![\d-])",
    re.I)

_SEP = r"[\s().\-/\[\]‐-―]"
_PHONE = re.compile(r"(?<![\w/=?&#%.])(?:\+|00)?[(\[]?\d(?:" + _SEP + r"{0,3}\d){6,}[)\]]?(?![\w/])")
_LABEL = re.compile(r"(?:tel|phone|fax|call|mobile|cell|main line|ph|t|f|m)\.?\s*[:#]?\s*$", re.I)
_MONEY = re.compile(r"(?:[$€£¥₹]|\b(?:usd|eur|gbp|inr|jpy|cny|rmb)|\brs\.?)\s*$", re.I)


def _looks_like_phone(m: re.Match, text: str) -> bool:
    s = m.group(0)
    digits = sum(c.isdigit() for c in s)
    before = text[max(0, m.start() - 16):m.start()]
    labelled = bool(_LABEL.search(before))
    if _MONEY.search(before):
        return False
    groups = [g for g in re.split(_SEP + "+", s.strip("+([])")) if g]
    if len(groups) > 1 and all(len(g) == 3 for g in groups[1:]) and 1 <= len(groups[0]) <= 3 \
            and len({c for c in s if not c.isdigit()}) == 1 and not labelled:
        return False  # grouped thousands: '250 000 000', '100.000.000'
    if len(groups) > 1 and all(re.fullmatch(r"(?:19|20)\d\d", g) for g in groups):
        return False  # a run of years: '2015 2016 2017'
    return digits >= 9 or (labelled and digits >= 7)


def scrub(text: str | None) -> str | None:
    """`text` without email addresses or phone numbers."""
    if not text:
        return text
    t = unicodedata.normalize("NFKC", html.unescape(text))
    if "%40" in t or "%2540" in t:
        t = unquote(unquote(t))
    for pat in _EMAILS:
        t = pat.sub("[email]", t)
    kept: list[str] = []

    def hold(m: re.Match) -> str:
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"
    t = _KEEP.sub(hold, t)
    t = _PHONE.sub(lambda m: "[phone]" if _looks_like_phone(m, t) else m.group(0), t)
    return re.sub("\x00(\\d+)\x00", lambda m: kept[int(m.group(1))], t)
