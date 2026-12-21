"""SEC Form D data sets: every exempt-offering notice filed on EDGAR since 2008.

A Form D is the notice an issuer files within 15 days of the first sale in a
private placement (Rule 504/506, Section 4(a)(5)). The SEC publishes the XML
part of every filing as quarterly ZIPs of tab-separated tables
(FORMDSUBMISSION, ISSUERS, OFFERING, RELATEDPERSONS, ...), 2008Q1 to the
latest quarter, at https://www.sec.gov/data-research/sec-markets-data/form-d-data-sets.

Filings made since the latest data set are read from EDGAR's daily form
indexes (fetch_live) into live_d.zip, with the same tables and columns.

Two uses:

* Funds. Offerings whose industry group is "Pooled Investment Fund" and whose
  investment fund type is "Venture Capital Fund" or "Private Equity Fund"
  become ``fund`` records, one per issuer CIK. Amendments (D/A) supersede the
  earlier filings: name, type and size come from the issuer's latest VC/PE
  filing, so each fund is counted once. vintage = year of the first sale
  (earliest reported), else of the first filing. size_usd = total offering
  amount if stated, else total amount sold. Only the primary issuer of a
  filing becomes a fund; co-issuers (parallel vehicles) would double count.

* Companies. Issuers that never filed as a pooled investment fund (industry
  group, or "pooled investment fund interests" as the security type) become
  ``company`` records with an ``outcome`` of status "operating", basis
  "reported", as_of = latest filing date: raising money is evidence the
  company was alive then. funding_total_usd sums the latest total amount sold
  of each of the issuer's offerings (one per Form D file number).

Fund -> manager links, strongest first (see parse() output for counts):

1. "adv": the fund's Form D file number is listed by an adviser in Form ADV
   Schedule D 7.B.(1) (question 22). Needs ``parse sec_adv`` to have run (it
   writes data/raw/sec_adv/derived/formd_file_numbers.tsv); the firm record
   carries ids.sec_crd, so the resolver merges it with the sec_adv firm.
2. "gp_entity": a related person on the filing is an entity (the general
   partner / manager) whose name has the same stem as the fund's name, e.g.
   "4010 Royalty Fund GP, LLC" for "4010 Royalty Onshore Fund, LP".
3. "family": two or more funds share the same name stem and at least one
   related person (people who appear across many unrelated stems, such as
   SPV-platform officers, are ignored).

Funds named like SPVs or platform series ("..., a series of ...") are never
linked by stem. Firm names from stems are conservative (only fund designators
are cut), so a stem may fail to merge with the canonical firm name but should
rarely merge with the wrong firm.

License: public domain (U.S. government work). Requests follow SEC's
fair-access policy: at most ~7 requests/second and a declared User-Agent
(set VCGRAPH_USER_AGENT; SEC answers 403 to undeclared clients).
"""

from __future__ import annotations

import http.client
import json
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any, Iterator

from ..http import user_agent
from ..normalize import name_key
from ..records import _FIELDS, KINDS, RAW_DIR, StagingWriter

SOURCE = "sec_form_d"
_RAW = RAW_DIR / SOURCE

INDEX_URL = "https://www.sec.gov/data-research/sec-markets-data/form-d-data-sets"


def _latest_cached_quarter_end() -> str:
    best = None
    for p in _RAW.glob("*_d.zip"):
        m = re.match(r"^(\d{4})q([1-4])_d\.zip$", p.name)
        if m:
            best = max(best or (0, 0), (int(m.group(1)), int(m.group(2))))
    if not best:
        return "2026-09-30"  # latest quarter published when this connector was written
    y, q = best
    return f"{y}-{('03-31', '06-30', '09-30', '12-31')[q - 1]}"


def _as_of() -> str:
    """The last day read: from the daily indexes if any, else the latest data set's quarter end."""
    try:
        days = json.loads((_RAW / "live" / "days.json").read_text())
    except (OSError, ValueError):
        days = []
    quarter = _latest_cached_quarter_end()
    last = max(days, default="")
    return f"{last[:4]}-{last[4:6]}-{last[6:]}" if last and f"{last[:4]}-{last[4:6]}-{last[6:]}" > quarter else quarter


META = {
    "name": "SEC Form D data sets (exempt offering notices, 2008-present)",
    "url": INDEX_URL,
    "license": "Public domain (U.S. government work, SEC EDGAR)",
    "as_of": _as_of(),
}


# ---------------------------------------------------------------------------
# SEC HTTP access (shared with sec_adv)
# ---------------------------------------------------------------------------

class SecAccessDenied(RuntimeError):
    """SEC refused the request (HTTP 403). Fetching stops; nothing is retried."""

    def __init__(self, url: str):
        super().__init__(
            f"SEC refused {url} with HTTP 403. SEC's fair-access policy requires "
            "automated clients to declare who they are; the generic vcgraph "
            "User-Agent is not accepted. Set VCGRAPH_USER_AGENT to a name and "
            "contact address (for example 'Example Research data@example.org') "
            "and run fetch again. Already-downloaded files are kept.")
        self.url = url


_MIN_GAP = 0.15  # seconds between request starts: < 7 req/s, under SEC's 10/s cap
_last_request = [0.0]


_throttle_lock = threading.Lock()


def _throttle() -> None:
    with _throttle_lock:  # threads share the one SEC budget
        wait = _last_request[0] + _MIN_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.monotonic()


def sec_open(url: str, *, headers: dict[str, str] | None = None, timeout: float = 120,
             retries: int = 4) -> http.client.HTTPResponse:
    """Open a sec.gov URL (throttled, declared User-Agent, retries on 429/5xx).
    Raises SecAccessDenied on 403. The caller closes the response."""
    h = {"User-Agent": user_agent(url), "Accept-Encoding": "identity", **(headers or {})}
    delay = 2.0
    for attempt in range(retries + 1):
        _throttle()
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code == 403:
                e.close()
                raise SecAccessDenied(url) from None
            if e.code not in (429, 500, 502, 503, 504) or attempt == retries:
                raise
            ra = e.headers.get("Retry-After")
            e.close()
            time.sleep(min(float(ra), 600.0) if ra and ra.isdigit() else delay)  # SEC asks ~10 min at most
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == retries:
                raise
            time.sleep(delay)
        delay *= 2
    raise AssertionError("unreachable")


def sec_get(url: str, **kw: Any) -> bytes:
    with sec_open(url, **kw) as r:
        return r.read()


def sec_download(url: str, dest: Path, *, refresh: bool = False, expect_zip: bool = True,
                 attempts: int = 3) -> Path:
    """Stream ``url`` to ``dest`` (never held in memory) unless already cached."""
    if dest.exists() and not refresh and (not expect_zip or zipfile.is_zipfile(dest)):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    for attempt in range(attempts):
        try:
            with sec_open(url) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
                expected = r.headers.get("Content-Length")
            if expected and expected.isdigit() and tmp.stat().st_size != int(expected):
                raise ConnectionError(f"short read for {url}")
            break
        except SecAccessDenied:
            tmp.unlink(missing_ok=True)
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError,
                http.client.HTTPException) as e:
            tmp.unlink(missing_ok=True)
            if isinstance(e, urllib.error.HTTPError) or attempt == attempts - 1:
                raise
            time.sleep(5 * (attempt + 1))
    if expect_zip and not zipfile.is_zipfile(tmp):
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{url} did not return a ZIP file")
    tmp.replace(dest)
    return dest


def links_in(html: str, base: str = "https://www.sec.gov") -> list[str]:
    """Absolute href targets in a page, in document order."""
    out = []
    for m in re.finditer(r"""href\s*=\s*["']([^"'#]+)["']""", html, re.I):
        href = m.group(1).strip()
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/"):
            href = base + href
        out.append(href)
    return out


# ---------------------------------------------------------------------------
# Countries (shared with sec_adv)
# ---------------------------------------------------------------------------

_US_STATES = set(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV "
    "NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY X1".split())
_CANADA = set("A0 A1 A2 A3 A4 A5 A6 A7 A8 A9 B0 Z4".split())
# EDGAR state/country codes (Form D XML schema, formDStateCodes.xsd) -> ISO 3166 alpha-3.
_EDGAR_ISO3 = dict(pair.split(":") for pair in """
PR:PRI GU:GUM VI:VIR B5:ASM 1V:MNP 2J:UMI B2:AFG Y6:ALA B3:ALB B4:DZA B6:AND B7:AGO 1A:AIA
B8:ATA B9:ATG C1:ARG 1B:ARM 1C:ABW C3:AUS C4:AUT 1D:AZE C5:BHS C6:BHR C7:BGD C8:BRB 1F:BLR
C9:BEL D1:BLZ G6:BEN D0:BMU D2:BTN D3:BOL 1E:BIH B1:BWA D4:BVT D5:BRA D6:IOT D9:BRN E0:BGR
X2:BFA E2:BDI E3:KHM E4:CMR E8:CPV E9:CYM F0:CAF F2:TCD F3:CHL F4:CHN F6:CXR F7:CCK F8:COL
F9:COM G0:COG Y3:COD G1:COK G2:CRI L7:CIV 1M:HRV G3:CUB G4:CYP 2N:CZE G7:DNK 1G:DJI G9:DMA
G8:DOM H1:ECU H2:EGY H3:SLV H4:GNQ 1J:ERI 1H:EST H5:ETH H7:FLK H6:FRO H8:FJI H9:FIN I0:FRA
I3:GUF I4:PYF 2C:ATF I5:GAB I6:GMB 2Q:GEO 2M:DEU J0:GHA J1:GIB J3:GRC J4:GRL J5:GRD J6:GLP
J8:GTM Y7:GGY J9:GIN S0:GNB K0:GUY K1:HTI K4:HMD X4:VAT K2:HND K3:HKG K5:HUN K6:ISL K7:IND
K8:IDN K9:IRN L0:IRQ L2:IRL Y8:IMN L3:ISR L6:ITA L8:JAM M0:JPN Y9:JEY M2:JOR 1P:KAZ M3:KEN
J2:KIR M4:PRK M5:KOR M6:KWT 1N:KGZ M7:LAO 1R:LVA M8:LBN M9:LSO N0:LBR N1:LBY N2:LIE 1Q:LTU
N4:LUX N5:MAC 1U:MKD N6:MDG N7:MWI N8:MYS N9:MDV O0:MLI O1:MLT 1T:MHL O2:MTQ O3:MRT O4:MUS
2P:MYT O5:MEX 1K:FSM 1S:MDA O9:MCO P0:MNG Z5:MNE P1:MSR P2:MAR P3:MOZ E1:MMR T6:NAM P5:NRU
P6:NPL P7:NLD P8:ANT 1W:NCL Q2:NZL Q3:NIC Q4:NER Q5:NGA Q6:NIU Q7:NFK Q8:NOR P4:OMN R0:PAK
1Y:PLW 1X:PSE R1:PAN R2:PNG R4:PRY R5:PER R6:PHL R8:PCN R9:POL S1:PRT S3:QAT S4:REU S5:ROU
1Z:RUS S6:RWA Z0:BLM U8:SHN U7:KNA U9:LCA Z1:MAF V0:SPM V1:VCT Y0:WSM S8:SMR S9:STP T0:SAU
T1:SEN Z2:SRB T2:SYC T8:SLE U0:SGP 2B:SVK 2A:SVN D7:SLB U1:SOM T3:ZAF 1L:SGS U3:ESP F1:LKA
V2:SDN V3:SUR L9:SJM V6:SWZ V7:SWE V8:CHE V9:SYR F5:TWN 2D:TJK W0:TZA W1:THA Z3:TLS W2:TGO
W3:TKL W4:TON W5:TTO W6:TUN W8:TUR 2E:TKM W7:TCA 2G:TUV W9:UGA 2H:UKR C0:ARE X0:GBR X3:URY
2K:UZB 2L:VUT X5:VEN Q1:VNM D8:VGB X8:WLF U5:ESH T7:YEM Y4:ZMB Y5:ZWE
""".split())

# Country names as written by EDGAR (STATEORCOUNTRYDESCRIPTION) and IARD
# (Form ADV "Main Office Country"), plus common variants.
_NAMES_RAW = """
USA:UNITED STATES|UNITED STATES OF AMERICA|USA|US|U S A|U S
CAN:CANADA|CANADA FEDERAL LEVEL
GBR:UNITED KINGDOM|UK|U K|GREAT BRITAIN|BRITAIN|ENGLAND|SCOTLAND|WALES|NORTHERN IRELAND|ENGLAND AND WALES
AFG:AFGHANISTAN
ALA:ALAND ISLANDS
ALB:ALBANIA
DZA:ALGERIA
ASM:AMERICAN SAMOA
AND:ANDORRA
AGO:ANGOLA
AIA:ANGUILLA
ATA:ANTARCTICA
ATG:ANTIGUA AND BARBUDA|ANTIGUA
ARG:ARGENTINA
ARM:ARMENIA
ABW:ARUBA
AUS:AUSTRALIA
AUT:AUSTRIA
AZE:AZERBAIJAN
BHS:BAHAMAS|BAHAMAS THE|THE BAHAMAS
BHR:BAHRAIN
BGD:BANGLADESH
BRB:BARBADOS
BLR:BELARUS
BEL:BELGIUM
BLZ:BELIZE
BEN:BENIN
BMU:BERMUDA
BTN:BHUTAN
BOL:BOLIVIA|BOLIVIA PLURINATIONAL STATE OF
BES:BONAIRE|BONAIRE SINT EUSTATIUS AND SABA|CARIBBEAN NETHERLANDS
BIH:BOSNIA AND HERZEGOVINA|BOSNIA
BWA:BOTSWANA
BVT:BOUVET ISLAND
BRA:BRAZIL
IOT:BRITISH INDIAN OCEAN TERRITORY
BRN:BRUNEI DARUSSALAM|BRUNEI
BGR:BULGARIA
BFA:BURKINA FASO
BDI:BURUNDI
KHM:CAMBODIA
CMR:CAMEROON
CPV:CAPE VERDE|CABO VERDE
CYM:CAYMAN ISLANDS|CAYMAN|GRAND CAYMAN
CAF:CENTRAL AFRICAN REPUBLIC
TCD:CHAD
CHL:CHILE
CHN:CHINA|PEOPLES REPUBLIC OF CHINA|PRC|CHINA PEOPLES REPUBLIC OF|MAINLAND CHINA
CXR:CHRISTMAS ISLAND
CCK:COCOS KEELING ISLANDS|COCOS ISLANDS
COL:COLOMBIA
COM:COMOROS
COG:CONGO|REPUBLIC OF THE CONGO|CONGO REPUBLIC OF THE|CONGO BRAZZAVILLE
COD:CONGO THE DEMOCRATIC REPUBLIC OF THE|DEMOCRATIC REPUBLIC OF THE CONGO|CONGO DEMOCRATIC REPUBLIC OF THE|CONGO DEMOCRATIC REPUBLIC|DR CONGO|CONGO KINSHASA
COK:COOK ISLANDS
CRI:COSTA RICA
CIV:COTE D IVOIRE|COTE DIVOIRE|IVORY COAST
HRV:CROATIA
CUB:CUBA
CUW:CURACAO
CYP:CYPRUS
CZE:CZECH REPUBLIC|CZECHIA
DNK:DENMARK
DJI:DJIBOUTI
DMA:DOMINICA
DOM:DOMINICAN REPUBLIC
ECU:ECUADOR
EGY:EGYPT
SLV:EL SALVADOR
GNQ:EQUATORIAL GUINEA
ERI:ERITREA
EST:ESTONIA
ETH:ETHIOPIA
FLK:FALKLAND ISLANDS MALVINAS|FALKLAND ISLANDS
FRO:FAROE ISLANDS
FJI:FIJI
FIN:FINLAND
FRA:FRANCE
GUF:FRENCH GUIANA
PYF:FRENCH POLYNESIA
ATF:FRENCH SOUTHERN TERRITORIES
GAB:GABON
GMB:GAMBIA|GAMBIA THE|THE GAMBIA
GEO:GEORGIA COUNTRY|GEORGIA|REPUBLIC OF GEORGIA
DEU:GERMANY|FEDERAL REPUBLIC OF GERMANY
GHA:GHANA
GIB:GIBRALTAR
GRC:GREECE
GRL:GREENLAND
GRD:GRENADA
GLP:GUADELOUPE
GUM:GUAM
GTM:GUATEMALA
GGY:GUERNSEY|GUERNSEY CHANNEL ISLANDS
GIN:GUINEA
GNB:GUINEA BISSAU
GUY:GUYANA
HTI:HAITI
HMD:HEARD ISLAND AND MCDONALD ISLANDS
VAT:HOLY SEE VATICAN CITY STATE|HOLY SEE|VATICAN CITY|VATICAN
HND:HONDURAS
HKG:HONG KONG|HONG KONG SAR|HONG KONG CHINA|HONG KONG SAR CHINA
HUN:HUNGARY
ISL:ICELAND
IND:INDIA
IDN:INDONESIA
IRN:IRAN ISLAMIC REPUBLIC OF|IRAN
IRQ:IRAQ
IRL:IRELAND|REPUBLIC OF IRELAND
IMN:ISLE OF MAN
ISR:ISRAEL
ITA:ITALY
JAM:JAMAICA
JPN:JAPAN
JEY:JERSEY|JERSEY CHANNEL ISLANDS
JOR:JORDAN
KAZ:KAZAKSTAN|KAZAKHSTAN
KEN:KENYA
KIR:KIRIBATI
PRK:KOREA DEMOCRATIC PEOPLES REPUBLIC OF|NORTH KOREA|KOREA NORTH
KOR:KOREA REPUBLIC OF|SOUTH KOREA|KOREA SOUTH|KOREA|REPUBLIC OF KOREA
XKX:KOSOVO
KWT:KUWAIT
KGZ:KYRGYZSTAN|KYRGYZ REPUBLIC
LAO:LAO PEOPLES DEMOCRATIC REPUBLIC|LAOS
LVA:LATVIA
LBN:LEBANON
LSO:LESOTHO
LBR:LIBERIA
LBY:LIBYAN ARAB JAMAHIRIYA|LIBYA
LIE:LIECHTENSTEIN
LTU:LITHUANIA
LUX:LUXEMBOURG|LUXEMBURG
MAC:MACAU|MACAO|MACAU SAR|MACAO SAR CHINA
MKD:MACEDONIA THE FORMER YUGOSLAV REPUBLIC OF|MACEDONIA|NORTH MACEDONIA
MDG:MADAGASCAR
MWI:MALAWI
MYS:MALAYSIA
MDV:MALDIVES
MLI:MALI
MLT:MALTA
MHL:MARSHALL ISLANDS
MTQ:MARTINIQUE
MRT:MAURITANIA
MUS:MAURITIUS
MYT:MAYOTTE
MEX:MEXICO
FSM:MICRONESIA FEDERATED STATES OF|MICRONESIA
MDA:MOLDOVA REPUBLIC OF|MOLDOVA
MCO:MONACO
MNG:MONGOLIA
MNE:MONTENEGRO
MSR:MONTSERRAT
MAR:MOROCCO
MOZ:MOZAMBIQUE
MMR:MYANMAR|BURMA
NAM:NAMIBIA
NRU:NAURU
NPL:NEPAL
NLD:NETHERLANDS|THE NETHERLANDS|NETHERLANDS THE|HOLLAND
ANT:NETHERLANDS ANTILLES
NCL:NEW CALEDONIA
NZL:NEW ZEALAND
NIC:NICARAGUA
NER:NIGER
NGA:NIGERIA
NIU:NIUE
NFK:NORFOLK ISLAND
MNP:NORTHERN MARIANA ISLANDS
NOR:NORWAY
OMN:OMAN
PAK:PAKISTAN
PLW:PALAU
PSE:PALESTINIAN TERRITORY OCCUPIED|PALESTINE|PALESTINIAN TERRITORIES|STATE OF PALESTINE
PAN:PANAMA
PNG:PAPUA NEW GUINEA
PRY:PARAGUAY
PER:PERU
PHL:PHILIPPINES
PCN:PITCAIRN
POL:POLAND
PRT:PORTUGAL
PRI:PUERTO RICO
QAT:QATAR
REU:REUNION
ROU:ROMANIA
RUS:RUSSIAN FEDERATION|RUSSIA
RWA:RWANDA
BLM:SAINT BARTHELEMY|ST BARTHELEMY
SHN:SAINT HELENA|ST HELENA
KNA:SAINT KITTS AND NEVIS|ST KITTS AND NEVIS|SAINT KITTS
LCA:SAINT LUCIA|ST LUCIA
MAF:SAINT MARTIN|ST MARTIN
SXM:SINT MAARTEN
SPM:SAINT PIERRE AND MIQUELON
VCT:SAINT VINCENT AND THE GRENADINES|ST VINCENT AND THE GRENADINES|SAINT VINCENT
WSM:SAMOA
SMR:SAN MARINO
STP:SAO TOME AND PRINCIPE
SAU:SAUDI ARABIA
SEN:SENEGAL
SRB:SERBIA
SYC:SEYCHELLES
SLE:SIERRA LEONE
SGP:SINGAPORE
SVK:SLOVAKIA|SLOVAK REPUBLIC
SVN:SLOVENIA
SLB:SOLOMON ISLANDS
SOM:SOMALIA
ZAF:SOUTH AFRICA
SGS:SOUTH GEORGIA AND THE SOUTH SANDWICH ISLANDS
SSD:SOUTH SUDAN
ESP:SPAIN
LKA:SRI LANKA
SDN:SUDAN
SUR:SURINAME
SJM:SVALBARD AND JAN MAYEN
SWZ:SWAZILAND|ESWATINI
SWE:SWEDEN
CHE:SWITZERLAND
SYR:SYRIAN ARAB REPUBLIC|SYRIA
TWN:TAIWAN|TAIWAN PROVINCE OF CHINA|TAIWAN ROC|REPUBLIC OF CHINA
TJK:TAJIKISTAN
TZA:TANZANIA UNITED REPUBLIC OF|TANZANIA
THA:THAILAND
TLS:TIMOR LESTE|EAST TIMOR
TGO:TOGO
TKL:TOKELAU
TON:TONGA
TTO:TRINIDAD AND TOBAGO
TUN:TUNISIA
TUR:TURKEY|TURKIYE
TKM:TURKMENISTAN
TCA:TURKS AND CAICOS ISLANDS
TUV:TUVALU
UGA:UGANDA
UKR:UKRAINE
ARE:UNITED ARAB EMIRATES|UAE|U A E
UMI:UNITED STATES MINOR OUTLYING ISLANDS
URY:URUGUAY
UZB:UZBEKISTAN
VUT:VANUATU
VEN:VENEZUELA|VENEZUELA BOLIVARIAN REPUBLIC OF
VNM:VIET NAM|VIETNAM
VGB:VIRGIN ISLANDS BRITISH|BRITISH VIRGIN ISLANDS|VIRGIN ISLANDS UK|BVI
VIR:VIRGIN ISLANDS U S|VIRGIN ISLANDS US|US VIRGIN ISLANDS|U S VIRGIN ISLANDS|VIRGIN ISLANDS
WLF:WALLIS AND FUTUNA
ESH:WESTERN SAHARA
YEM:YEMEN
ZMB:ZAMBIA
ZWE:ZIMBABWE
"""


def _norm_country_name(s: str) -> str:
    s = s.upper().replace("&", " AND ").replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", s).split())


_NAME_ISO3: dict[str, str] = {}
for _line in _NAMES_RAW.strip().splitlines():
    _iso, _names = _line.split(":", 1)
    for _n in _names.split("|"):
        _NAME_ISO3[_norm_country_name(_n)] = _iso


def country_from_name(name: str | None) -> str | None:
    """'United States' / 'KOREA, REPUBLIC OF' / 'Virgin Islands, British' -> ISO alpha-3."""
    if not name or not name.strip():
        return None
    n = _norm_country_name(name)
    if n in _NAME_ISO3:
        return _NAME_ISO3[n]
    if n.startswith("THE ") and n[4:] in _NAME_ISO3:
        return _NAME_ISO3[n[4:]]
    if n.endswith(" CANADA"):  # 'ONTARIO, CANADA'
        return "CAN"
    return None


def country_from_edgar(code: str | None, description: str | None = None) -> str | None:
    """EDGAR state/country code (US states and Canadian provinces included)."""
    c = (code or "").strip().upper()
    if c in _US_STATES:
        return "USA"
    if c in _CANADA:
        return "CAN"
    if c in _EDGAR_ISO3:
        return _EDGAR_ISO3[c]
    return country_from_name(description)


# ---------------------------------------------------------------------------
# Small text helpers (shared with sec_adv)
# ---------------------------------------------------------------------------

_KEEP_UPPER = {
    "LLC", "LP", "LLP", "LLLP", "GP", "L.P.", "L.L.C.", "L.L.P.", "USA", "U.S.", "US", "UK",
    "AG", "SA", "NV", "BV", "AB", "AS", "KK", "PLC", "SPV", "SCSP", "SICAV", "SARL", "SCS",
    "AI", "VC", "PE", "IP", "NYC", "SF", "LA", "DC", "QP", "AIV", "II", "III", "IV",
}
_LOWER_WORDS = {"OF", "AND", "THE", "FOR", "IN", "AT", "ON", "A", "AN", "DE", "DU", "DES",
                "LA", "LE", "VON", "VAN", "DA", "DEL", "DI", "TO", "BY", "OR"}
_COMMON_SHORT = set(
    "NEW ONE BAY SKY RED OAK SEA BIG TOP AIR BOX SUN ACE ART BIO CAR DAY EYE FOX FUN JET KEY LAB "
    "MAP OWL PAY PIE TWO TEN SIX WAY WEB ALL AGE FIG ELM ICE INK IVY MAX PRO RUN OLD ARC ARK BAR "
    "BEE BUD CUP DEN DOG EGG ELK END FAR FLY GEM HUB HUE JOY KIN LOG LUX MOM NET NOW OPT ORB OUR "
    "OUT PAL PAN PEN PET POD POP RAY RIM ROW SAN SET SHE SPY TAO TEA TOY TRI VIA WAR WIN YES ZEN "
    "ZOO HER HIS ITS YOU ANT APE ASH AXE BAT BOW CAB CAT COW CUB DEW DOT DUO EAR EBB ERA FAN "
    "FIR GAP GUT HAT HEN HIP HOP HOT HUT INN JAM JAY LAD LAP LEG LID LIT MAN MEN MIX MUD NAP "
    "NUT OAR ODE OIL OWN PEA PEG PIG PIN PIT RAM RAT RIB ROD ROE RUG SAP SAW SOW SUM TAN TAP "
    "TIP TOE TON TUG URN VAN VET WAX WIG WIT YAK YAM YEN".split())
_ROMAN = re.compile(r"^(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")


def is_roman(tok: str) -> bool:
    t = tok.strip(".,()").upper()
    return bool(t) and bool(_ROMAN.match(t))


def smart_title(s: str | None) -> str | None:
    """Title-case an ALL-CAPS name ('NEXT COAST VENTURES, LLC' -> 'Next Coast
    Ventures, LLC'); mixed-case names are returned unchanged."""
    if not s:
        return s
    s = " ".join(s.split())
    if any(ch.islower() for ch in s):
        return s
    out = []
    for i, tok in enumerate(s.split(" ")):
        bare = tok.strip(",;:()\"'")
        if bare in _KEEP_UPPER or is_roman(bare) or any(ch.isdigit() for ch in bare):
            out.append(tok)
        elif i > 0 and bare in _LOWER_WORDS:
            out.append(tok.lower())
        elif bare == "GMBH":
            out.append(tok.replace("GMBH", "GmbH"))
        elif len(bare) <= 3 and bare.isalpha() and bare not in _COMMON_SHORT and bare not in _LOWER_WORDS:
            out.append(tok)  # likely an acronym: GGV, DCM, NEA, IVP
        else:
            out.append(_LETTERS.sub(lambda m: m.group(0).capitalize(), tok))
    return " ".join(out)


_LETTERS = re.compile(r"[^\W\d_]+")


def title_city(s: str | None) -> str | None:
    if not s or not s.strip():
        return None
    s = " ".join(s.split())
    if any(ch.islower() for ch in s):
        return s
    return _LETTERS.sub(lambda m: m.group(0).capitalize(), s)


def norm_file_num(s: str | None) -> int | None:
    """Form D file number '021-519374 ' -> 519374. Placeholders (021-999999) -> None."""
    if not s:
        return None
    m = re.match(r"^0*21-0*(\d+)", re.sub(r"\s+", "", s))
    if not m:
        return None
    digits = m.group(1)
    if len(digits) >= 3 and len(set(digits)) == 1:
        return None
    return int(digits)


def cik10(s: str | None) -> str | None:
    s = (s or "").strip()
    return f"{int(s):010d}" if s.isdigit() and int(s) > 0 else None


_MONTHS = {m: i for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}


def parse_date(s: str | None) -> str | None:
    """'22-JUL-2024', '2019-03-01 00:00:00', '2023-07-06', '03/31/2026 10:47 AM' -> ISO date."""
    s = (s or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.match(r"^(\d{1,2})-([A-Za-z]{3})-(\d{4})", s)
        if m:
            d, mo, y = int(m.group(1)), _MONTHS.get(m.group(2).upper(), 0), int(m.group(3))
        else:
            m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", s)
            if not m:
                return None
            mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1900 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def amount(s: str | None, cap: float = 5e11) -> int | None:
    """'28320000' / '430,428,863.00' -> int; 'Indefinite', blanks, negatives and
    implausible values (typos above ``cap``) -> None."""
    s = (s or "").strip().replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if v != v or v < 0 or v > cap:
        return None
    return int(round(v))


def decode_line(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------

def _known_url(y: int, q: int) -> str:
    """The data set URLs as published (verified 2026-12 via the data.gov catalog):
    re-uploaded quarters carry a '_0' suffix; 2026Q2 on moved folders."""
    suffix = "_0" if ((2008, 2) <= (y, q) <= (2011, 4) or (2012, 2) <= (y, q) <= (2013, 4)) else ""
    folder = "datastandardsinnovation" if (y, q) >= (2026, 2) else "structureddata"
    return f"https://www.sec.gov/files/{folder}/data/form-d-data-sets/{y}q{q}_d{suffix}.zip"


def _last_complete_quarter() -> tuple[int, int]:
    t = date.today()
    q = (t.month - 1) // 3  # quarters fully ended this year
    return (t.year, q) if q else (t.year - 1, 4)


def _discover() -> dict[tuple[int, int], str]:
    found: dict[tuple[int, int], str] = {}
    try:
        html = sec_get(INDEX_URL).decode("utf-8", errors="replace")
        for url in links_in(html):
            m = re.search(r"form-d-data-sets/(\d{4})q([1-4])_d[^/]*\.zip$", url, re.I)
            if m:
                found.setdefault((int(m.group(1)), int(m.group(2))), url)
    except SecAccessDenied:
        raise
    except Exception as e:  # page moved or unreachable: fall back to known URLs
        print(f"  warning: could not read {INDEX_URL} ({e}); using known URLs", file=sys.stderr)
    probe = not found
    last = max(found) if found else (2026, 3)
    for y in range(2008, last[0] + 1):
        for q in range(1, 5):
            if (y, q) <= last:
                found.setdefault((y, q), _known_url(y, q))
    if probe:  # quarters newer than the known list: try both folders
        y, q = last
        end = _last_complete_quarter()
        while (y, q) < end:
            y, q = (y, q + 1) if q < 4 else (y + 1, 1)
            found[(y, q)] = _known_url(y, q)
    return found


def fetch(refresh: bool = False) -> None:
    _RAW.mkdir(parents=True, exist_ok=True)
    quarters = _discover()
    manifest_path = _RAW / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    got = 0
    for (y, q), url in sorted(quarters.items()):
        dest = _RAW / f"{y}q{q}_d.zip"
        cached = dest.exists() and not refresh and zipfile.is_zipfile(dest)
        try:
            sec_download(url, dest, refresh=refresh)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                alt = url.replace("/datastandardsinnovation/", "/structureddata/") \
                    if "/datastandardsinnovation/" in url else None
                try:
                    if not alt:
                        raise
                    sec_download(alt, dest, refresh=refresh)
                    url = alt
                except urllib.error.HTTPError:
                    print(f"  {y}q{q}: not published ({url})", file=sys.stderr)
                    continue
            else:
                raise
        manifest[f"{y}q{q}"] = url
        got += 0 if cached else 1
        manifest_path.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(f"  {len(manifest)} quarterly data sets cached ({got} downloaded) in {_RAW}")
    fetch_live()


# ---------------------------------------------------------------------------
# Filings since the last quarterly data set
# ---------------------------------------------------------------------------
# The data sets come out a few weeks after each quarter ends. Filings since then
# are read one by one from EDGAR's daily form indexes and written as live_d.zip,
# with the same tables and columns, so parse() reads them like another quarter.

LIVE_DIR = _RAW / "live"
LIVE_ZIP = _RAW / "live_d.zip"
LIVE_WORKERS = 4
DAILY_DIR = "https://www.sec.gov/Archives/edgar/daily-index"
_LIVE_TABLES = {
    "FORMDSUBMISSION": ("ACCESSIONNUMBER", "FILE_NUM", "FILING_DATE", "TESTORLIVE"),
    "OFFERING": ("ACCESSIONNUMBER", "INDUSTRYGROUPTYPE", "INVESTMENTFUNDTYPE",
                 "ISPOOLEDINVESTMENTFUNDTYPE", "SALE_DATE", "YETTOOCCUR",
                 "TOTALOFFERINGAMOUNT", "TOTALAMOUNTSOLD"),
    "ISSUERS": ("ACCESSIONNUMBER", "IS_PRIMARYISSUER_FLAG", "CIK", "ENTITYNAME", "CITY",
                "STATEORCOUNTRY", "STATEORCOUNTRYDESCRIPTION", "YEAROFINC_VALUE_ENTERED",
                "ENTITYTYPE", "YEAROFINC_TIMESPAN_CHOICE"),
    "RELATEDPERSONS": ("ACCESSIONNUMBER", "FIRSTNAME", "MIDDLENAME", "LASTNAME", "CITY",
                       "STATEORCOUNTRY", "STATEORCOUNTRYDESCRIPTION", "ZIPCODE",
                       "RELATIONSHIP_1", "RELATIONSHIP_2", "RELATIONSHIP_3"),
}


def submission_rows(acc: str, txt: str) -> dict[str, list[list[str]]] | None:
    """The data-set rows of one Form D, from its EDGAR submission text (SEC header
    plus the primary_doc XML). None when it holds no Form D XML."""
    import xml.etree.ElementTree as ET
    m = re.search(r"<edgarSubmission\b.*?</edgarSubmission>", txt, re.S)
    if not m:
        return None
    try:
        root = ET.fromstring(re.sub(r"\sxmlns(:\w+)?=\"[^\"]*\"", "", m.group(0)))
    except ET.ParseError:
        return None
    fnum = re.search(r"FILE NUMBER:\s*(\S+)", txt)
    filed = re.search(r"FILED AS OF DATE:\s*(\d{8})", txt)

    def t(node, path: str) -> str:
        el = node.find(path) if node is not None else None
        return re.sub(r"\s+", " ", el.text).strip() if el is not None and el.text else ""

    off = root.find("offeringData")
    out: dict[str, list[list[str]]] = {
        "FORMDSUBMISSION": [[acc, fnum.group(1) if fnum else "",
                             f"{filed.group(1)[:4]}-{filed.group(1)[4:6]}-{filed.group(1)[6:]}" if filed else "",
                             t(root, "testOrLive")]],
        "OFFERING": [[acc, t(off, "industryGroup/industryGroupType"),
                      t(off, "industryGroup/investmentFundInfo/investmentFundType"),
                      t(off, "typesOfSecuritiesOffered/isPooledInvestmentFundType"),
                      t(off, "typeOfFiling/dateOfFirstSale/value"),
                      t(off, "typeOfFiling/dateOfFirstSale/yetToOccur"),
                      t(off, "offeringSalesAmounts/totalOfferingAmount"),
                      t(off, "offeringSalesAmounts/totalAmountSold")]],
        "ISSUERS": [], "RELATEDPERSONS": []}
    issuers = [("YES", root.find("primaryIssuer"))] + [("NO", i) for i in root.findall("issuerList/issuer")]
    for flag, i in issuers:
        if i is not None:
            out["ISSUERS"].append([acc, flag, t(i, "cik"), t(i, "entityName"), t(i, "issuerAddress/city"),
                                   t(i, "issuerAddress/stateOrCountry"),
                                   t(i, "issuerAddress/stateOrCountryDescription"), t(i, "yearOfInc/value"),
                                   t(i, "entityType"), _inc_span(i)])
    for p in root.findall("relatedPersonsList/relatedPersonInfo"):
        rel = [r.text.strip() for r in p.findall("relatedPersonRelationshipList/relationship") if r.text]
        out["RELATEDPERSONS"].append([acc, t(p, "relatedPersonName/firstName"),
                                      t(p, "relatedPersonName/middleName"), t(p, "relatedPersonName/lastName"),
                                      t(p, "relatedPersonAddress/city"), t(p, "relatedPersonAddress/stateOrCountry"),
                                      t(p, "relatedPersonAddress/stateOrCountryDescription"),
                                      t(p, "relatedPersonAddress/zipCode"), *(rel + ["", "", ""])[:3]])
    return out


def _inc_span(issuer) -> str:
    """The data sets' YEAROFINC_TIMESPAN_CHOICE from a Form D XML issuer."""
    y = issuer.find("yearOfInc") if issuer is not None else None
    for tag in ("overFiveYears", "withinFiveYears", "yetToBeFormed"):
        el = y.find(tag) if y is not None else None
        if el is not None and (el.text or "").strip().lower() == "true":
            return tag
    return ""


def fetch_live() -> None:
    """Read every Form D filed since the end of the latest quarterly data set, up to
    yesterday, and rewrite live_d.zip. Filings already read are kept on disk."""
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    since = date.fromisoformat(_latest_cached_quarter_end()).strftime("%Y%m%d")
    today = date.today().strftime("%Y%m%d")
    done_path = LIVE_DIR / "days.json"
    done = set(json.loads(done_path.read_text())) if done_path.exists() else set()
    done = {d for d in done if d > since}  # older days are in a data set now
    got = 0
    for y, q in _quarters_since(since):
        # the days EDGAR has an index for (no weekends or holidays), from the quarter's listing
        listing = json.loads(sec_get(f"{DAILY_DIR}/{y}/QTR{q}/index.json"))
        days = sorted(m.group(1) for i in listing["directory"]["item"]
                      if (m := re.fullmatch(r"form\.(\d{8})\.idx", i["name"])))
        for ymd in days:
            if ymd <= since or ymd >= today or ymd in done:
                continue
            try:
                idx = sec_get(f"{DAILY_DIR}/{y}/QTR{q}/form.{ymd}.idx").decode("latin-1")
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
                if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                    raise
                print(f"  {ymd}: EDGAR did not serve the day's index ({e}); left for the next run", flush=True)
                continue
            todo = []
            for line in idx.splitlines():
                parts = line.split()
                if parts and parts[0] in ("D", "D/A") and parts[-1].endswith(".txt"):
                    acc = parts[-1].rsplit("/", 1)[-1][:-4]
                    if not (LIVE_DIR / f"{acc}.json").exists():
                        todo.append((acc, parts[-1]))
            # a few at once: they share the one SEC request budget (_throttle)
            with ThreadPoolExecutor(LIVE_WORKERS) as pool:
                ok = list(pool.map(lambda t: _read_filing(*t), todo))
            got += sum(ok)
            if all(ok):  # a day with a filing EDGAR failed to serve is read again next time
                done.add(ymd)
                done_path.write_text(json.dumps(sorted(done)))
            else:
                print(f"  {ymd}: {ok.count(False)} filings not served, left for the next run", flush=True)
    _write_live_zip(f"{since[:4]}-{since[4:6]}-{since[6:]}")
    print(f"  live filings since {since}: {got} read now, through {max(done, default='none')}")


def _quarters_since(ymd: str) -> list[tuple[int, int]]:
    y, q = int(ymd[:4]), (int(ymd[4:6]) - 1) // 3 + 1
    t = date.today()
    out = []
    while (y, q) <= (t.year, (t.month - 1) // 3 + 1):
        out.append((y, q))
        y, q = (y, q + 1) if q < 4 else (y + 1, 1)
    return out


def _read_filing(acc: str, path: str) -> bool:
    """Read one filing into LIVE_DIR; False when EDGAR fails to serve it this time."""
    url = "https://www.sec.gov/Archives/" + path
    try:
        txt = sec_get(url).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            return False
        if e.code != 404:
            raise
        txt = ""  # listed in the index but not on EDGAR (withdrawn): nothing to read
    except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
        return False
    except SecAccessDenied:
        # EDGAR answers 403 for some missing files too: only a refusal if a known file is refused
        sec_get(f"{DAILY_DIR}/index.json")
        txt = ""
    dest = LIVE_DIR / f"{acc}.json"
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_text(json.dumps(submission_rows(acc, txt)))
    tmp.replace(dest)
    return True


def _write_live_zip(after: str) -> None:
    """live_d.zip from the cached filings dated after `after`; older ones, now in a
    quarterly data set, are deleted."""
    tables: dict[str, list[str]] = {t: ["\t".join(cols)] for t, cols in _LIVE_TABLES.items()}
    n = 0
    for p in sorted(LIVE_DIR.glob("*.json")):
        if p.name == "days.json":
            continue
        rows = json.loads(p.read_text())
        if not rows:
            continue
        if (rows["FORMDSUBMISSION"][0][2] or "9999") <= after:
            p.unlink()
            continue
        n += 1
        for t, rs in rows.items():
            tables[t].extend("\t".join(c.replace("\t", " ") for c in r) for r in rs)
    tmp = LIVE_ZIP.with_name(LIVE_ZIP.name + ".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        for t, lines in tables.items():
            zf.writestr(f"live_d/{t}.tsv", "\n".join(lines) + "\n")
    tmp.replace(LIVE_ZIP)
    print(f"  {LIVE_ZIP.name}: {n} filings after {after}")


# ---------------------------------------------------------------------------
# parse
# ---------------------------------------------------------------------------

_ACC = re.compile(r"^\d{10}-\d{2}-\d{6}\t")
_FUND_TYPES = {"venture capital fund": "venture_capital", "private equity fund": "private_equity"}


def _tsv(zf: zipfile.ZipFile, table: str, cols: tuple[str, ...]) -> Iterator[list[str]]:
    """Rows of one table as lists of the requested columns ('' when absent).
    Records start with an accession number; other lines continue the previous
    record (a newline inside a free-text field)."""
    member = next((n for n in zf.namelist()
                   if n.rsplit("/", 1)[-1].upper() == f"{table}.TSV"), None)
    if member is None:
        return
    with zf.open(member) as f:
        idx: list[int] | None = None
        buf: str | None = None

        def emit(line: str) -> list[str]:
            parts = line.split("\t")
            return [parts[i].strip() if 0 <= i < len(parts) else "" for i in idx]

        for raw in f:
            line = decode_line(raw).rstrip("\r\n")
            if idx is None:
                header = [h.strip().lstrip("﻿").upper() for h in line.split("\t")]
                idx = [header.index(c) if c in header else -1 for c in cols]
                continue
            if _ACC.match(line):
                if buf is not None:
                    yield emit(buf)
                buf = line
            elif buf is not None and line.strip():
                buf += " " + line
        if buf is not None:
            yield emit(buf)


class _Fund:
    __slots__ = ("name", "last", "ftype", "size", "first_sale", "first_filing", "file_nums",
                 "people", "entities", "locs", "n_vc", "n_pe", "staff")

    def __init__(self) -> None:
        self.last = ("", "")
        self.name = ""
        self.ftype = ""
        self.size: int | None = None
        self.first_sale: str | None = None
        self.first_filing: str | None = None
        self.file_nums: set[int] = set()
        self.people: set[str] = set()
        self.entities: dict[str, str] = {}
        self.locs: Counter = Counter()
        self.n_vc = 0
        self.n_pe = 0
        self.staff: set[tuple[str, str, str]] = set()  # (person key, postal code, filing date)


_PLACEHOLDER = {"", "N/A", "NA", "N.A.", "N A", "-", "--", "---", ".", "NONE", "NOT APPLICABLE",
                "X", "*", "_", "0", "NULL", "NAN"}
_ENTITY_MARK = re.compile(
    r"\b(LLC|L\.L\.C|LP|L\.P|LLP|LLLP|LTD|LIMITED|INC|CORP|CORPORATION|COMPANY|PARTNERS|"
    r"MANAGEMENT|CAPITAL|VENTURES|GP|FUND|HOLDINGS|ADVISORS|ADVISERS|ASSOCIATES|TRUST|GROUP|"
    r"S\.A\.R\.L|SARL|GMBH|PTE|PTY)\b", re.I)


def _related(first: str, middle: str, last: str) -> tuple[str, str] | None:
    """('entity'|'person', name) for a RELATEDPERSONS row."""
    f, m, l_ = (x.strip() for x in (first, middle, last))
    if f.upper() in _PLACEHOLDER:
        f = ""
    if m.upper() in _PLACEHOLDER:
        m = ""
    if l_.upper() in _PLACEHOLDER:
        l_ = ""
    full = " ".join(x for x in (f, m, l_) if x)
    if not full:
        return None
    if not f or _ENTITY_MARK.search(full):
        return ("entity", full)
    return ("person", f"{f} {l_}")


# Fund-name stems -------------------------------------------------------------

_LEGAL = {"LP", "L.P.", "L.P", "LLC", "L.L.C.", "L.L.C", "LTD", "LTD.", "LIMITED", "INC", "INC.",
          "CORP", "CORP.", "CORPORATION", "CO", "CO.", "LLLP", "L.L.L.P.", "LLP", "L.L.P.",
          "SCSP", "SCS", "SICAV", "SCA", "SLP", "SARL", "S.A.R.L.", "GMBH", "AG", "SA", "S.A.",
          "BV", "B.V.", "NV", "N.V.", "PLC", "PTE", "PTE.", "PTY", "PTY.", "KG", "LIMITED.",
          "SPC", "SP", "PCC", "ICAV", "FCP", "SICAR", "RAIF", "LTDA", "SRL", "S.R.L."}
_BOUNDARY = {"FUND", "FUNDS", "PARALLEL", "ANNEX", "OFFSHORE", "ONSHORE", "FEEDER", "MASTER",
             "CO-INVEST", "COINVEST", "CO-INVESTMENT", "COINVESTMENT", "CO-INVESTORS",
             "COINVESTORS", "CO-INVESTMENTS", "SPV", "SIDECAR", "SIDE-CAR", "AIV", "SERIES",
             "VEHICLE", "OPPORTUNITY", "OPPORTUNITIES", "ENTREPRENEURS", "ENTREPRENEUR",
             "AFFILIATES", "PRINCIPALS", "EMPLOYEES", "EMPLOYEE", "INSTITUTIONAL", "QP",
             "Q.P.", "ACCREDITED", "CONTINUATION", "BLOCKER", "AGGREGATOR", "INTERMEDIATE",
             "HOLDCO", "TE", "QFPF", "ERISA", "CAYMAN", "DELAWARE", "LUXEMBOURG", "OVERAGE",
             "ROLLING"} | _LEGAL
_GP_WORDS = {"GP", "G.P.", "GENERAL", "MANAGEMENT", "MANAGER", "MANAGERS", "ASSOCIATES",
             "ADVISORS", "ADVISERS", "ADVISORY", "HOLDINGS", "PARTNER", "ULTIMATE", "UGP",
             "MANAGING", "MEMBER", "MEMBERS", "INVESTMENT", "OPERATIONS"}
_TRAILING = {"VENTURE", "GROWTH", "SEED", "EARLY", "STAGE", "EARLY-STAGE", "LATE", "SELECT",
             "LEADERS", "SCOUT", "EXPANSION", "CORE", "FLAGSHIP", "MAIN", "US", "U.S.", "USA",
             "THE", "OF", "AND", "&", "-", "/", "+", "A", "B", "C", "INTERNATIONAL", "GLOBAL",
             "SPECIAL", "SITUATIONS", "STRATEGIC", "PRIVATE", "EQUITY", "BUYOUT", "CREDIT",
             "ANGEL", "PRE-SEED"}
_GENERIC = {
    "capital", "partners", "ventures", "venture", "fund", "funds", "growth", "investments",
    "investment", "equity", "holdings", "management", "global", "group", "associates",
    "advisors", "advisers", "the", "and", "of", "opportunity", "opportunities", "technology",
    "technologies", "tech", "innovation", "innovations", "strategic", "private", "special",
    "situations", "real", "estate", "income", "credit", "emerging", "markets", "early", "stage",
    "seed", "series", "master", "feeder", "offshore", "onshore", "international", "us", "usa",
    "america", "american", "new", "first", "one", "impact", "healthcare", "health", "life",
    "sciences", "energy", "digital", "investors", "angel", "angels", "startup", "startups",
    "spv", "trust", "portfolio", "diversified", "select", "fintech", "ai", "access", "alpha",
    "value", "asset", "assets", "wealth", "family", "office", "financial", "finance", "multi",
    "strategy", "strategies", "opportunistic", "secondary", "secondaries", "infrastructure",
    "tactical", "co", "investor", "fintech", "partner", "network", "community", "frontier",
    "future", "next", "core", "direct", "lending", "debt", "structured", "solutions",
    "consumer", "enterprise", "software", "biotech", "medical", "climate", "sustainable",
    "sustainability", "media", "sports", "real-estate", "buyout", "mezzanine", "a", "b",
}
_SPV_MARK = re.compile(
    r"A SERIES OF|SERIES OF|\bSPV\b|-SPV|SPV-|CO-?INVEST|SIDE-?CAR|\bRUV\b|ROLLING FUND|"
    r"PROTECTED SERIES|SEGREGATED PORTFOLIO|PROTECTED CELL|\bSERIES [A-Z0-9-]+\b", re.I)


def _stem_tokens(name: str, gp: bool) -> tuple[list[str], bool]:
    s = re.sub(r"\([^)]*\)", " ", name)
    s = re.split(r",| - | – | — |;", s, maxsplit=1)[0]
    toks = s.replace("&", " & ").split()
    out: list[str] = []
    cut_at_fund = False
    for i, t in enumerate(toks):
        u = t.upper().strip(".,:'\"")
        u_dot = t.upper().strip(",:'\"")
        if i > 0:
            base = u.split("-")[0]
            if (u_dot in _BOUNDARY or u in _BOUNDARY or is_roman(base) or any(c.isdigit() for c in u)
                    or (gp and u in _GP_WORDS)):
                cut_at_fund = u in ("FUND", "FUNDS")
                break
        elif u_dot in _LEGAL:
            break
        out.append(t)
    while len(out) > 1 and out[-1].upper().strip(".,") in _TRAILING:
        out.pop()
    while len(out) > 1 and out[-1].upper().strip(".,") in _LEGAL:
        out.pop()
    return out, cut_at_fund


def _distinctive(tokens: list[str]) -> bool:
    words = [re.sub(r"[^a-z0-9]", "", t.lower()) for t in tokens]
    words = [w for w in words if w]
    return bool(words) and any(w not in _GENERIC for w in words)


def fund_stem(name: str) -> tuple[str, str] | None:
    """'Sequoia Capital Fund XV, L.P.' -> ('Sequoia Capital', 'sequoiacapital');
    None when the stem is generic ('Growth Fund I') or too short."""
    toks, cut_at_fund = _stem_tokens(name, gp=False)
    if not toks or not _distinctive(toks):
        return None
    if len(toks) == 1 and cut_at_fund:
        toks = toks + ["Fund"]  # 'Founders Fund VII' -> 'Founders Fund'
    disp = smart_title(" ".join(toks)) or ""
    k = name_key(disp)
    return (disp, k) if len(k) >= 4 else None


def entity_stem(name: str) -> tuple[str, str] | None:
    toks, _ = _stem_tokens(name, gp=True)
    if not toks or not _distinctive(toks):
        return None
    disp = smart_title(" ".join(toks)) or ""
    k = name_key(disp)
    return (disp, k) if len(k) >= 4 else None


def _agree(a: str, b: str) -> bool:
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 4 and long_.startswith(short)


def _load_adv_links() -> dict[int, tuple[str, ...]]:
    """Form D file number -> (crd, name, country, city, type_hint, date) from the
    sec_adv connector's derived table, when it has been parsed."""
    path = RAW_DIR / "sec_adv" / "derived" / "formd_file_numbers.tsv"
    out: dict[int, tuple[str, ...]] = {}
    if not path.exists():
        return out
    with open(path, encoding="utf-8") as f:
        next(f, None)
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 7 and parts[0].isdigit():
                out[int(parts[0])] = tuple(parts[1:7])
    return out


def _quarter_of(p: Path) -> tuple[int, int]:
    if p.name == LIVE_ZIP.name:
        return (9999, 9)  # filings since the latest quarterly data set, read last
    m = re.match(r"^(\d{4})q([1-4])_d\.zip$", p.name)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def parse() -> dict[str, int]:
    zips = sorted((p for p in _RAW.glob("*_d.zip") if _quarter_of(p) != (0, 0)), key=_quarter_of)
    if not zips:
        print(f"  warning: no Form D data sets in {_RAW}; run `python3 -m vcgraph fetch "
              f"{SOURCE}` first (needs VCGRAPH_USER_AGENT). Staging left unchanged.",
              file=sys.stderr)
        return {k: 0 for k in KINDS}

    funds: dict[str, _Fund] = {}
    # company CIK -> [name, last_key, city, country, category, founded, {file_num: sold}]
    comps: dict[str, list] = {}
    # company CIK -> {(person key, postal code): first filing date naming them a director}
    directors: dict[str, dict[tuple[str, str], str]] = defaultdict(dict)
    officer_at: set[int] = set()  # hash((person key, company CIK)) of executive officers or promoters
    officers: Counter = Counter()  # person key -> companies they are an executive officer of
    exec_seen: set[int] = set()
    issuer = _Issuers()
    fund_like: set[str] = set()
    stats: Counter = Counter()

    for zp in zips:
        with zipfile.ZipFile(zp) as zf:
            subs: dict[str, tuple[str, int | None]] = {}
            for acc, fnum, fdate, live in _tsv(zf, "FORMDSUBMISSION",
                                               ("ACCESSIONNUMBER", "FILE_NUM", "FILING_DATE",
                                                "TESTORLIVE")):
                d = parse_date(fdate)
                if d and live.upper() != "TEST":
                    subs[acc] = (d, norm_file_num(fnum))
            offs: dict[str, tuple] = {}
            for row in _tsv(zf, "OFFERING", ("ACCESSIONNUMBER", "INDUSTRYGROUPTYPE",
                                             "INVESTMENTFUNDTYPE", "ISPOOLEDINVESTMENTFUNDTYPE",
                                             "SALE_DATE", "YETTOOCCUR", "TOTALOFFERINGAMOUNT",
                                             "TOTALAMOUNTSOLD")):
                if row[0] in subs:
                    offs[row[0]] = tuple(row[1:])
            issuers: dict[str, list[list[str]]] = defaultdict(list)
            for row in _tsv(zf, "ISSUERS", ("ACCESSIONNUMBER", "IS_PRIMARYISSUER_FLAG", "CIK",
                                            "ENTITYNAME", "CITY", "STATEORCOUNTRY",
                                            "STATEORCOUNTRYDESCRIPTION",
                                            "YEAROFINC_VALUE_ENTERED", "ENTITYTYPE",
                                            "YEAROFINC_TIMESPAN_CHOICE")):
                if row[0] in offs:
                    issuers[row[0]].append(row[1:])
            fund_accs: dict[str, str] = {}
            comp_accs: dict[str, str] = {}
            order = sorted(offs, key=lambda a: (subs[a][0], a))
            for acc in order:
                fdate, fnum = subs[acc]
                industry, ftype, pooled, sale, yet, total_off, total_sold = offs[acc]
                rows = issuers.get(acc) or []
                if not rows:
                    continue
                rows.sort(key=lambda r: r[0].upper() != "YES")  # primary issuer first
                stats["filings"] += 1
                is_pif = industry.strip().lower() == "pooled investment fund"
                if is_pif or pooled.strip().lower() == "true":
                    for r in rows:
                        c = cik10(r[1])
                        if c:
                            fund_like.add(c)
                    kind = _FUND_TYPES.get(ftype.strip().lower()) if is_pif else None
                    pc = cik10(rows[0][1])
                    if not kind or not pc:
                        continue
                    stats[f"{kind}_filings"] += 1
                    f = funds.get(pc)
                    if f is None:
                        f = funds[pc] = _Fund()
                    if kind == "venture_capital":
                        f.n_vc += 1
                    else:
                        f.n_pe += 1
                    if (fdate, acc) > f.last:
                        size = amount(total_off) or amount(total_sold) or None
                        f.last, f.name, f.ftype, f.size = (fdate, acc), rows[0][2].strip(), kind, size
                    if f.first_filing is None or fdate < f.first_filing:
                        f.first_filing = fdate
                    sd = None if yet.strip().lower() == "true" else parse_date(sale)
                    if sd and sd >= "1970" and (f.first_sale is None or sd < f.first_sale):
                        f.first_sale = sd
                    if fnum:
                        f.file_nums.add(fnum)
                    fund_accs[acc] = pc
                    continue
                if cik10(rows[0][1]):
                    comp_accs[acc] = cik10(rows[0][1])
                for i, r in enumerate(rows):
                    c = cik10(r[1])
                    name = r[2].strip()
                    if not c:
                        continue
                    rec = comps.get(c)
                    if rec is None:
                        rec = comps[c] = [None, ("", ""), None, None, None, None, None]
                    if (fdate, acc) >= rec[1]:
                        rec[0] = name or rec[0]
                        rec[1] = (fdate, acc)
                        rec[2] = title_city(r[3]) or rec[2]
                        rec[3] = country_from_edgar(r[4], r[5]) or rec[3]
                        rec[4] = industry.strip() or rec[4]
                    y = r[6].strip()
                    if y.isdigit() and 1800 <= int(y) <= 2100:
                        rec[5] = int(y)
                    issuer.note(c, fdate, r[7], r[8])
                    if i == 0 and fnum:
                        sold = amount(total_sold)
                        if rec[6] is None:
                            rec[6] = {}
                        rec[6][fnum] = sold
            if fund_accs or comp_accs:
                for acc, first, middle, last, city, st, std, zc, r1, r2, r3 in _tsv(
                        zf, "RELATEDPERSONS", ("ACCESSIONNUMBER", "FIRSTNAME", "MIDDLENAME",
                                               "LASTNAME", "CITY", "STATEORCOUNTRY",
                                               "STATEORCOUNTRYDESCRIPTION", "ZIPCODE",
                                               "RELATIONSHIP_1", "RELATIONSHIP_2",
                                               "RELATIONSHIP_3")):
                    pc = fund_accs.get(acc)
                    cc = comp_accs.get(acc)
                    if not pc and not cc:
                        continue
                    rp = _related(first, middle, last)
                    if not rp:
                        continue
                    if cc:
                        rels = (r1, r2, r3)
                        if rp[0] == "person" and ("Executive Officer" in rels or "Promoter" in rels):
                            ok = name_key(rp[1])
                            h = hash((ok, cc))
                            officer_at.add(h)
                            if "Executive Officer" in rels and h not in exec_seen:
                                exec_seen.add(h)
                                officers[ok] += 1
                        # a director of a company, at an address: matched later with
                        # the people named on venture funds' own filings
                        pz = (name_key(rp[1]), _postal(zc))
                        if rp[0] == "person" and len(pz[0]) >= 6 and pz[1] and "Director" in (r1, r2, r3):
                            d = subs[acc][0]
                            if d < directors[cc].get(pz, "9999"):
                                directors[cc][pz] = d
                        continue
                    f = funds[pc]
                    k = name_key(rp[1])
                    if len(k) < 5:
                        continue
                    if rp[0] == "entity":
                        f.entities.setdefault(k, rp[1])
                        f.people.add("e:" + k)
                    else:
                        f.people.add("p:" + k)
                        if len(k) >= 6 and _postal(zc):
                            f.staff.add((k, _postal(zc), subs[acc][0]))
                    loc = (country_from_edgar(st, std), title_city(city))
                    if loc[0]:
                        f.locs[loc] += 1
        print(f"  {zp.name}: {len(subs)} filings", flush=True)

    # a name on the executive officers of several companies belongs to several
    # people ('Jason Smith'): matching such a name alone would join strangers
    common = {k for k, n in officers.items() if n >= COMMON_NAME_OFFICER}
    del officers, exec_seen
    stats["common_names"] = len(common)
    issuer.officer_at = officer_at
    with StagingWriter(SOURCE) as w:
        names = {c: rec[0] for c, rec in comps.items()}
        for c, rec in comps.items():
            issuer.industry[c] = rec[4]
            if rec[5]:
                issuer.founded[c] = rec[5]
        _emit_companies(w, comps, fund_like | set(funds), stats)
        del comps
        links, hubs, firm_names = _emit_funds(w, funds, stats)
        issuer.firm_names = firm_names
        _emit_board_seats(w, funds, links, hubs, directors, names, fund_like | set(funds), common,
                          stats, issuer)
        counts = dict(w.counts)
    print("  " + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())), flush=True)
    return counts


def _emit_companies(w: StagingWriter, comps: dict[str, list], skip: set[str],
                    stats: Counter) -> None:
    for c, (name, (last_date, last_acc), city, country, category, founded,
            offerings) in comps.items():
        if c in skip or not name:
            continue
        total = sum(v for v in (offerings or {}).values() if v) or None
        w.write({"kind": "company", "key": c, "name": name, "country": country, "city": city,
                 "category": category, "founded": founded, "funding_total_usd": total,
                 "ids": {"sec_cik": c}})
        w.write({"kind": "outcome", "company_key": c, "status": "operating",
                 "as_of": last_date, "basis": "reported", "detail": "filed Form D",
                 "url": f"https://www.sec.gov/Archives/edgar/data/{int(c)}/"
                        f"{last_acc.replace('-', '')}/"})
        stats["companies_after_2015"] += last_date >= "2016"


def _emit_funds(w: StagingWriter, funds: dict[str, _Fund], stats: Counter) -> tuple[dict, set]:
    adv = _load_adv_links()
    stats["adv_file_numbers_loaded"] = len(adv)

    # name stems and the people behind each fund
    stems: dict[str, tuple[str, str] | None] = {}
    for c, f in funds.items():
        stems[c] = None if (not f.name or _SPV_MARK.search(f.name)) else fund_stem(f.name)
    stems_of_person: dict[str, set[str]] = defaultdict(set)
    for c, f in funds.items():
        st = stems[c]
        for p in f.people:
            stems_of_person[p].add(st[1] if st else f"cik:{c}")
    hubs = {p for p, s in stems_of_person.items() if len(s) >= 15}
    del stems_of_person
    stats["hub_people_ignored"] = len(hubs)

    by_stem: dict[str, list[str]] = defaultdict(list)
    for c, st in stems.items():
        if st:
            by_stem[st[1]].append(c)

    links: dict[str, tuple[str, str]] = {}  # fund cik -> (firm key, tier)
    firms: dict[str, dict] = {}

    # tier 1: Form ADV Schedule D lists the fund's Form D file number
    for c, f in funds.items():
        best = None
        for fn in f.file_nums:
            hit = adv.get(fn)
            if hit and (best is None or hit[5] > best[5]):
                best = hit
        if best:
            crd, name, country, city, type_hint, _d = best
            key = f"crd:{crd}"
            links[c] = (key, "adv")
            if key not in firms:
                firms[key] = {"kind": "firm", "key": key, "name": name or f"CRD {crd}",
                              "country": country or None, "city": city or None,
                              "type_hint": type_hint or None, "ids": {"sec_crd": crd}}

    # tiers 2 and 3: name stems confirmed by the GP entity or by shared people
    stem_names: dict[str, Counter] = defaultdict(Counter)
    stem_members: dict[str, list[str]] = defaultdict(list)
    for k, members in by_stem.items():
        anchors = {}
        for c in members:
            for ek, ename in funds[c].entities.items():
                es = entity_stem(ename)
                if es and _agree(es[1], k):
                    disp = stems[c][0]
                    if (disp.endswith(" Fund") and k.startswith(es[1]) and es[1] != k
                            and not ek.startswith(k)):
                        # 'Floodgate Fund II' + GP 'Floodgate Management' -> 'Floodgate',
                        # but 'Founders Fund VII' + 'Founders Fund VII Management' keeps 'Founders Fund'
                        disp = es[0]
                    anchors[c] = disp
                    break
        shared: Counter = Counter()
        for c in members:
            for p in funds[c].people - hubs:
                shared[p] += 1
        for c in members:
            if c in links:
                continue
            if c in anchors:
                tier, disp = "gp_entity", anchors[c]
            elif len(members) > 1 and any(shared[p] >= 2 for p in funds[c].people - hubs):
                tier, disp = "family", stems[c][0]
            else:
                continue
            stem_names[k][disp] += 1
            stem_members[k].append(c)
            links[c] = (f"stem:{k}", tier)

    for k, members in stem_members.items():
        name = stem_names[k].most_common(1)[0][0]
        locs: Counter = Counter()
        n_vc = n_pe = 0
        for c in members:
            f = funds[c]
            if f.locs:
                locs[f.locs.most_common(1)[0][0]] += 1
            n_vc += f.ftype == "venture_capital"
            n_pe += f.ftype == "private_equity"
        country, city = locs.most_common(1)[0][0] if locs else (None, None)
        firms[f"stem:{k}"] = {"kind": "firm", "key": f"stem:{k}", "name": name,
                              "country": country, "city": city,
                              "type_hint": "vc" if n_vc >= n_pe else "private_equity"}

    before = {k: rec["name"] for k, rec in firms.items()}
    canon = _families(funds, links, firms, hubs)
    firm_names = every_name(firms, canon, before)
    stats["fund_families_merged"] = sum(k != v for k, v in canon.items())
    links = {c: (canon.get(k, k), tier) for c, (k, tier) in links.items()}
    firms = {k: rec for k, rec in firms.items() if canon.get(k, k) == k}

    for c, f in funds.items():
        if not f.name:
            continue
        link = links.get(c)
        vintage = int((f.first_sale or f.first_filing or "")[:4] or 0) or None
        w.write({"kind": "fund", "key": c, "firm_key": link[0] if link else None,
                 "name": f.name, "vintage": vintage, "size_usd": f.size,
                 "fund_type": f.ftype, "ids": {"sec_cik": c}})
        stats[f"funds_{f.ftype}"] += 1
        stats[f"funds_{f.ftype}_linked_{link[1] if link else 'none'}"] += 1
    for rec in firms.values():
        w.write(rec)
    stats["firms"] = len(firms)
    return links, hubs, firm_names


FAMILY_HUB = 15  # a person on this many firms' funds is a fund administrator, not a partner
# words that name one of a firm's fund programs, not the firm ('Redpoint Omega',
# 'Benchmark Founders'' Fund')
_PROGRAM = {"omega", "founders", "select", "growth", "seed", "scout", "annex", "opportunity",
            "opportunities", "expansion", "leaders", "entrepreneurs", "crossover", "infrastructure",
            "ai", "bio", "climate", "health", "excelsior", "parallel", "affiliates", "principals"}
# words that make a firm's own name of a family's shared words: 'Redpoint Ventures'
_FIRM_WORDS = {"capital", "partners", "ventures", "venture", "vc", "investments", "equity",
               "management", "group", "associates", "advisors", "advisers", "holdings"}


def every_name(firms: dict[str, dict], canon: dict[str, str],
               before: dict[str, str]) -> dict[str, set[str]]:
    """Firm key -> every name its merged families went by, for the board-seat rule
    that a firm is never credited with a company named like itself. `before`: the
    names before _families renamed each family's record ('Redpoint Omega', now
    'Redpoint Ventures')."""
    out: dict[str, set[str]] = defaultdict(set)
    for k, rec in firms.items():
        out[canon.get(k, k)] |= {before.get(k, rec["name"]), rec["name"], *(rec.get("aliases") or ())}
    return out


def _family_name(members: list[tuple[str, int]]) -> str:
    """The name a family of fund programs [(name, funds)] goes by. Where all their
    names start with the same distinctive words: those words if they end in a firm
    word ('Notable Capital' over 'Notable Capital Holdings'; 'SoGal Ventures' for
    'SoGal Ventures Nova' and 'SoGal Ventures Rise'), else the member named just
    those and firm words, with the most funds ('Redpoint Ventures' over 'Redpoint
    Omega'). Otherwise the shortest name not named for a program. Never a bare
    shared word: resolve merges firms on name alone, and 'Domain' would join every
    other Domain."""
    ordered = sorted(members, key=lambda x: (-x[1], len(x[0]), x[0]))
    toks = [n.split() for n, _ in ordered]
    low = [[re.sub(r"[^a-z0-9]", "", t.lower()) for t in ts] for ts in toks]
    k = 0
    while all(len(w) > k for w in low) and len({w[k] for w in low}) == 1:
        k += 1
    if any(len(w) >= 2 and w not in _GENERIC for w in low[0][:k]):
        exact = next((n for (n, _), w in zip(ordered, low) if len(w) == k), None)
        if low[0][k - 1] in _FIRM_WORDS:
            return exact or " ".join(toks[0][:k])
        for (n, _), w in zip(ordered, low):
            if all(x in _FIRM_WORDS for x in w[k:] if x) and len(w) > k:
                return n
        if exact:
            return exact

    def program(n: str) -> bool:
        return bool(set(re.findall(r"[a-z]+", n.lower())) & _PROGRAM)
    return min(ordered, key=lambda x: (program(x[0]), len(x[0]), -x[1], x[0]))[0]


def _first_word(name: str) -> str | None:
    words = re.findall(r"[a-z0-9]+", name.lower())
    if words[:1] == ["the"]:
        words = words[1:]
    return words[0] if words and len(words[0]) >= 3 and words[0] not in _GENERIC else None


def _families(funds: dict[str, _Fund], links: dict[str, tuple[str, str]],
              firms: dict[str, dict], hubs: set[str]) -> dict[str, str]:
    """One manager's fund families, read as separate firms, -> one firm key.

    'Benchmark Capital Partners IX' and 'Benchmark Founders' Fund IX' stem to two
    names, and a partner on both then fits two firms, so none of their board seats
    count. Two keys are one manager when their funds name the same people and their
    names agree: one a prefix of the other with a person in common, or the same
    first word with two. Two registered advisers (CRD numbers) are never joined.
    Returns key -> canonical key for keys that were joined: the adviser's key if
    there is one, else the shortest name. Unless it is an adviser, the canonical
    record is renamed for the family (_family_name: 'Redpoint Ventures', not
    'Redpoint Omega') and lists the other names as aliases."""
    people: dict[str, set[str]] = defaultdict(set)
    size: Counter = Counter()
    for c, (k, _tier) in links.items():
        people[k] |= funds[c].people - hubs
        size[k] += 1
    by_person: dict[str, list[str]] = defaultdict(list)
    for k, ps in people.items():
        for p in ps:
            by_person[p].append(k)
    shared: Counter = Counter()
    for ks in by_person.values():
        if len(ks) < FAMILY_HUB:
            ks.sort()
            for i, a in enumerate(ks):
                for b in ks[i + 1:]:
                    shared[(a, b)] += 1
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    crd_of = {k: k for k in people if k.startswith("crd:")}
    for (a, b), n in sorted(shared.items(), key=lambda x: (-x[1], x[0])):
        na, nb = firms[a]["name"], firms[b]["name"]
        same = (_agree(name_key(na), name_key(nb))
                or (n >= 2 and _first_word(na) is not None and _first_word(na) == _first_word(nb)))
        ra, rb = find(a), find(b)
        if not same or ra == rb or (ra in crd_of and rb in crd_of):
            continue
        if rb in crd_of:
            ra, rb = rb, ra
        parent[rb] = ra
    groups: dict[str, list[str]] = defaultdict(list)
    for k in people:
        groups[find(k)].append(k)
    canon: dict[str, str] = {}
    for root, ks in groups.items():
        if len(ks) > 1:
            best = root if root in crd_of else min(
                ks, key=lambda k: (len(firms[k]["name"]), -size[k], k))
            for k in ks:
                canon[k] = best
            name = firms[best]["name"] if best in crd_of else _family_name(
                [(firms[k]["name"], size[k]) for k in ks])
            others = sorted({firms[k]["name"] for k in ks} - {name})
            firms[best]["name"] = name
            if others and "aliases" in _FIELDS["firm"]:
                firms[best]["aliases"] = others
    return canon


def _postal(z: str) -> str:
    """'94025-7020' -> '94025'; other countries' codes as written, without spaces."""
    z = re.sub(r"\s", "", z or "").upper()
    return z[:5] if z[:5].isdigit() else ("" if z in _PLACEHOLDER else z)


# Issuers that are investment vehicles themselves, not companies
_VEHICLE = re.compile(r"\b(syndicate|spv|co-?invest\w*|funds?\d*|angels?|investors|series\s+\w+|"
                      r"ventures|capital|partners|investments|investco|acquisitions?)\b|"
                      r"\bholdings,?\s+l\.?\s?l\.?\s?c\b|\ba series of\b|techstars|y combinator|"
                      r"\s-\s(19|20)\d\d\s-\s\d+$|"
                      # a buyout's holding companies: no startup behind the name
                      r"\b(topco|holdco|bidco|midco|reit)\b|\bparent(,?\s+(inc|llc|corp|co)\.?)?$|\bdeal\s*\d+\b", re.I)
MAX_BOARDS = 60  # a "director" of more companies than this is a platform's officer
# Form D industry groups of issuers that are not startups: funds, banks, insurers,
# property, oil and gas wells, restaurants
_NON_STARTUP = {"investing", "pooled investment fund", "commercial banking", "banking",
                "investment banking", "insurance", "reits and finance", "residential", "commercial",
                "construction", "other real estate", "real estate", "oil and gas", "restaurants"}
# entity types that are not a startup's corporation
_NOT_CORPORATION = {"limited liability company", "limited partnership", "general partnership",
                    "business trust"}
_LLC_LP = re.compile(r"\b(l\.?\s?l\.?\s?c|l\.?\s?p|l\.?\s?l\.?\s?l\.?\s?p|limited partnership)\.?$", re.I)
OLD_CIK = 1_100_000  # CIKs below this were assigned before 2000: an established filer
ESTABLISHED_YEARS = 15  # incorporated this long before a seat: no startup round
NEW_FIRM_YEAR = 2016  # a first venture fund from this year on is the firm's first
_ADV_PEOPLE = RAW_DIR / "sec_adv" / "derived" / "adviser_people.tsv"
# Form ADV roles: partners and managing members invest; officers who only run the
# office (finance, compliance, legal, operations) rarely sit on startups' boards
_STRONG_ROLE = re.compile(r"PARTNER|FOUNDER|MANAGING|\bCEO\b|CHIEF EXECUTIVE|CHAIR", re.I)
_ROLE = re.compile(r"PRESIDENT|\bCIO\b|INVESTMENT|MEMBER|PRINCIPAL|OWNER|SHAREHOLDER|MANAGER|"
                   r"DIRECTOR|\bGP\b", re.I)
_OFFICE_ROLE = re.compile(r"COMPLIAN|\bCCO\b|\bCFO\b|FINANC|OPERAT|\bCOO\b|COUNSEL|LEGAL|"
                          r"SECRETARY|TREASURER|CONTROLLER|ACCOUNT|PEOPLE|CHIEF TECHNOLOGY|"
                          r"TECHNOLOGY OFFICER|\bCTO\b|HUMAN|ADMIN|RISK|\bTAX\b|RELATIONS|"
                          r"MARKETING|TRUSTEE", re.I)
_LEAD_ROLE = re.compile(r"MANAGING (MEMBER|PARTNER)|GENERAL PARTNER|FOUNDER|\bCEO\b|"
                        r"CHIEF EXECUTIVE|\bGP\b", re.I)
_PASSIVE = re.compile(r"\bLIMITED PARTNERS?\b", re.I)


def invests(title: str) -> bool:
    """A Form ADV Schedule A role held by someone who makes investments. A firm's
    lead (managing member, general partner, founder) invests whatever else they do:
    at a small firm the founder is its compliance officer too. Otherwise an office
    role outweighs a partner title ('PARTNER & GROUP COO' runs the office), and a
    limited partner only put money in the fund."""
    t = _PASSIVE.sub(" ", title)
    if _LEAD_ROLE.search(t):
        return True
    if _OFFICE_ROLE.search(t):
        return False
    return bool(_STRONG_ROLE.search(t)) or bool(_ROLE.search(t))


def _load_adv_people() -> tuple[dict[str, list[tuple[str, int, int]]],
                                 dict[tuple[str, str], tuple[int, int]]]:
    """From the sec_adv connector's side output:
    - adviser CRD -> [(person key, first year, last year)] for the owners and
      officers who invest, at advisers whose private funds are mostly venture
      funds (a multi-strategy adviser's Schedule A names its buyout and credit
      partners too);
    - (firm key 'crd:N', person key) -> (first year, last year) for everyone the
      adviser names, whatever the role: the years the person was at the firm."""
    out: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    tenure: dict[tuple[str, str], tuple[int, int]] = {}
    if not _ADV_PEOPLE.exists():
        return out, tenure
    venture = {v[0] for v in _load_adv_links().values() if v[4] == "vc"}
    with open(_ADV_PEOPLE, encoding="utf-8") as f:
        next(f, None)
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) < 6 or not p[4].isdigit() or not p[5][:4].isdigit():
                continue
            last = int(p[5][:4])
            first = max(int(p[4]), last - 30)
            fk = f"crd:{p[0]}"
            lo, hi = tenure.get((fk, p[1]), (first, last))
            tenure[(fk, p[1])] = (min(lo, first), max(hi, last))
            if p[0] in venture and invests(p[3]):
                out[p[0]].append((p[1], first, last))
    return out, tenure


NAME_MAX_BOARDS = 40  # a name on more boards than this is usually several people
COMMON_NAME_OFFICER = 4  # or an executive officer of this many companies
_NOT_A_NAME = {"llc", "lp", "llp", "lllp", "inc", "corp", "corporation", "co", "company", "ltd",
               "limited", "l", "p", "c", "plc", "gmbh"}


def _own_name(issuer: str, firm_names) -> bool:
    """A company named like the firm itself ('M13 Holdings Company, LLC' for M13,
    'Vitalize Investments, LLC' for VitalizeVC): its own entity, not a startup."""
    def words(n: str) -> set[str]:
        return {w for w in re.findall(r"[a-z0-9]+", n.lower()) if w not in _GENERIC and w not in _NOT_A_NAME}
    iw = words(issuer)
    if not iw:
        return False
    for fn in firm_names:
        fw = words(fn)
        if fw and all(w in fw or any(x.startswith(w) and x[len(w):] in ("vc", "ventures", "capital")
                                     for x in fw) for w in iw):
            return True
    return False


class _Issuers:
    """What the board-seat rules need to know about each issuing company (CIK)."""

    def __init__(self) -> None:
        self.etype: dict[str, str] = {}            # latest entity type, lower case
        self.over5: dict[str, int] = {}            # first filing year saying "incorporated over five years ago"
        self.filed: dict[str, set[str]] = defaultdict(set)  # filing dates
        self.industry: dict[str, str] = {}
        self.founded: dict[str, int] = {}          # year of incorporation, where given
        self.officer_at: set[int] = set()          # hash((person key, CIK)): its executive officers, promoters
        self.firm_names: dict[str, set[str]] = {}  # firm key -> every name its funds went by

    def note(self, c: str, fdate: str, etype: str, span: str) -> None:
        if etype.strip():
            self.etype[c] = etype.strip().lower()
        if span.strip().lower().startswith("over"):
            self.over5[c] = min(self.over5.get(c, 9999), int(fdate[:4]))
        self.filed[c].add(fdate)

    def established(self, c: str, year: int) -> bool:
        """Incorporated more than ESTABLISHED_YEARS before `year`."""
        f = self.founded.get(c)
        if f and year - f > ESTABLISHED_YEARS:
            return True
        o = self.over5.get(c)  # incorporated before o - 5
        return o is not None and o <= year - (ESTABLISHED_YEARS - 5)

    def corporation(self, c: str, name: str) -> bool:
        et = self.etype.get(c)
        if et:
            return et not in _NOT_CORPORATION
        return not _LLC_LP.search(name.strip().rstrip(".,"))


def _emit_board_seats(w: StagingWriter, funds: dict[str, _Fund], links: dict[str, tuple[str, str]],
                      hubs: set[str], directors: dict[str, dict[tuple[str, str], str]],
                      names: dict[str, str], skip: set[str], common: set[str],
                      stats: Counter, issuer: _Issuers | None = None) -> None:
    """Investments read from board seats: a company's Form D names a director who is
    one of the people a venture fund's own Form D names (formd:board, at the same
    postal code; formd:board_name, by name alone) or whom a venture adviser's Form
    ADV names (formd:board_adv), in the years the person was at that firm. Only when
    exactly one firm fits. A seat is dated at the company's Form D before the first
    that names the director, if the person was at the firm then: the filing that
    first names them often comes a round after the one that brought them on."""
    issuer = issuer or _Issuers()
    adv_people, adv_tenure = _load_adv_people()
    # the year of each manager's first venture fund: a partner's board seats from
    # before the firm existed came with them from somewhere else
    first_fund: dict[str, int] = {}
    for c, f in funds.items():
        y = (f.first_sale or f.first_filing or "")[:4]
        if f.ftype == "venture_capital" and c in links and y.isdigit():
            fk = links[c][0]
            first_fund[fk] = min(first_fund.get(fk, 9999), int(y))

    def window(k: str, fk: str, lo: int, hi: int) -> tuple[int, int]:
        """Years a seat can fall in: no later than the person's last appearance on
        the firm's Form ADV, and for a firm whose first venture fund came in
        NEW_FIRM_YEAR or later, not before it. Structured Form D data starts in 2009,
        so an older firm's first fund there is often not its first."""
        ff = first_fund.get(fk, 0)
        if ff >= NEW_FIRM_YEAR:
            lo = max(lo, ff)
        t = adv_tenure.get((fk, k))
        return lo, (min(hi, t[1]) if t else hi)

    # person at a postal code -> [(firm key, first year, last year)]: a fund filing
    # that names the person counts from 2 years before it to 5 after
    staff: dict[tuple[str, str], list[tuple[str, int, int]]] = defaultdict(list)
    staff_by_name: dict[str, set[str]] = defaultdict(set)
    for c, f in funds.items():
        link = links.get(c)
        if f.ftype != "venture_capital" or not link:
            continue
        fk = link[0]
        for k, z, d in f.staff:
            if "p:" + k in hubs:
                continue
            staff_by_name[k].add(fk)
            lo, hi = window(k, fk, int(d[:4]) - 2, int(d[:4]) + 5)
            staff[(k, z)].append((fk, lo, hi))  # an empty window still marks an address match

    by_issuer_name: dict[str, list[str]] = defaultdict(list)
    for c, n in names.items():
        nk = name_key(n or "")
        if len(nk) >= 8:
            by_issuer_name[nk].append(c)

    def round_before(c: str, lo: int, d: str) -> str:
        """The company's last Form D before `d` (on any of the few CIKs filed under
        its exact name) from year `lo` on: the round that put the director on the
        board, which a company often reports before its next filing names them."""
        same = by_issuer_name.get(name_key(names[c] or ""), ())
        prior = [fd for x in (same if c in same and len(same) <= 3 else (c,))
                 for fd in issuer.filed.get(x, ()) if f"{lo:04d}" <= fd < d]
        return max(prior, default=d)

    def not_startup(c: str) -> str | None:
        if _VEHICLE.search(names[c]):
            return "vehicle"
        if (issuer.industry.get(c) or "").strip().lower() in _NON_STARTUP:
            return "industry"
        return None

    drop: dict[tuple[str, str], str] = {}  # (firm, company) -> the first rule that removed it
    boards: Counter = Counter(pz for ds in directors.values() for pz in ds)
    seats: dict[tuple[str, str], str] = {}
    for c, ds in directors.items():
        if c in skip or not names.get(c):
            continue
        for pz, d in ds.items():
            if pz not in staff or boards[pz] > MAX_BOARDS:
                continue
            y = int(d[:4])
            wins = [(fk, lo) for fk, lo, hi in staff[pz] if lo <= y <= hi]
            fit = {fk for fk, _ in wins}
            if len(fit) != 1:
                stats["board_seats_ambiguous"] += bool(fit)
                continue
            fk = fit.pop()
            key = (fk, c)
            why = not_startup(c)
            d2 = round_before(c, min(lo for f2, lo in wins if f2 == fk), d)
            why = (why or ("established" if issuer.established(c, int(d2[:4])) else None)
                   or ("own_name" if _own_name(names[c], issuer.firm_names.get(fk, ())) else None))
            if why:
                drop.setdefault(key, why)
                continue
            if d2 < seats.get(key, "9999"):
                seats[key] = d2
    # Directors often give the company's address, not their firm's. The same match
    # by name alone, for names on few boards: names on more boards than
    # NAME_MAX_BOARDS, or of executive officers at several companies, mostly belong
    # to several people.
    by_name: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    for (k, _z), wins in staff.items():
        by_name[k].extend(x for x in wins if x[1] <= x[2])
    # Owners and officers that venture advisers name on Form ADV: the partners of
    # firms whose fund filings name only a general partner entity
    vc_keys = {links[c][0] for c, f in funds.items() if f.ftype == "venture_capital" and c in links}
    on_vc = {p for f in funds.values() if f.ftype == "venture_capital" for p in f.people}
    on_buyout = {p for f in funds.values() if f.ftype == "private_equity" for p in f.people} - on_vc
    from_adv: set[tuple[str, str]] = set()
    for crd, people in adv_people.items():
        fk = f"crd:{crd}"
        if fk not in vc_keys:
            continue
        for k, y0, y1 in people:
            # a partner named on buyout funds and no venture fund: its boards are buyouts
            if "p:" + k in hubs or "p:" + k in on_buyout:
                continue
            # the years Form ADV lists them at the firm, once it had a fund, a year
            # either side: Schedule A dates the role, not the arrival, and advisers
            # file once a year
            lo = max(y0, first_fund.get(fk, y0)) - 1
            if lo <= y1 + 1:
                by_name[k].append((fk, lo, y1 + 1))
                from_adv.add((k, fk))
    stats["adviser_people"] = len(from_adv)
    name_boards: Counter = Counter(k for ds in directors.values() for k in {k for k, _ in ds})
    named: dict[tuple[str, str], tuple[str, str]] = {}
    for c, ds in directors.items():
        if c in skip or not names.get(c):
            continue
        for (k, z), d in ds.items():
            if ((k, z) in staff or k not in by_name or name_boards[k] > NAME_MAX_BOARDS
                    or k in common):
                continue
            y = int(d[:4])
            wins = [(fk, lo) for fk, lo, hi in by_name[k] if lo <= y <= hi]
            fit = {fk for fk, _ in wins}
            if len(fit) != 1:
                continue
            fk = fit.pop()
            key = (fk, c)
            if key in seats:
                continue
            # a name match is weaker evidence: the company must look like a startup's
            # corporation, and the director must not be the one who runs it
            why = (not_startup(c)
                   or ("officer" if hash((k, c)) in issuer.officer_at else None)
                   or (None if issuer.corporation(c, names[c]) else "llc_or_lp")
                   or ("old_cik" if int(c) < OLD_CIK else None))
            d2 = round_before(c, min(lo for f2, lo in wins if f2 == fk), d)
            why = (why or ("established" if issuer.established(c, int(d2[:4])) else None)
                   or ("own_name" if _own_name(names[c], issuer.firm_names.get(fk, ())) else None))
            if why:
                drop.setdefault(key, why)
                continue
            if d2 < named.get(key, ("9999",))[0]:
                # named on the firm's fund filings, or only on its adviser's Form ADV
                adv_only = (k, fk) in from_adv and fk not in staff_by_name.get(k, ())
                named[key] = (d2, "formd:board_adv" if adv_only else "formd:board_name")
    for key, why in drop.items():
        if key not in seats and key not in named:
            stats[f"board_seats_dropped_{why}"] += 1
    for (fk, c), (d, rkey) in named.items():
        w.write({"kind": "investment", "firm_key": fk, "company_key": c, "date": d,
                 "round_type": None, "round_key": rkey})
        stats[f"board_seats_{rkey.split(':')[1]}"] += 1
    for (fk, c), d in seats.items():
        w.write({"kind": "investment", "firm_key": fk, "company_key": c, "date": d,
                 "round_type": None, "round_key": "formd:board"})
    stats["board_seats"] = len(seats)
    stats["board_seat_companies"] = len({c for _, c in seats})
