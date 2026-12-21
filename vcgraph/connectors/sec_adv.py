"""SEC Form ADV: venture capital advisers and the private funds they manage.

Three SEC bulk products, all from Form ADV Part 1A:

1. Monthly adviser rosters, "Information About Registered Investment Advisers
   and Exempt Reporting Advisers" (one file for SEC-registered advisers, one
   for exempt reporting advisers; ZIP of one CSV since 2026, XLSX before):
   https://www.sec.gov/data-research/sec-markets-data/information-about-registered-investment-advisers-exempt-reporting-advisers
   One row per current adviser: CRD, names, main office, website, regulatory
   AUM (Item 5.F.(2)(c)), Item 2.B exemptions, private fund counts by type.
2. Monthly "ADV Filing Data" on IAPD (2025-01 onward), every filing made that
   month with its full Schedule D:
   https://reports.adviserinfo.sec.gov/reports/foia/reports_metadata.json
3. The Form ADV Part 1 archive for 2011-11-05 to 2024-12-31 (two ZIPs of
   ~700 MB and ~430 MB): https://www.sec.gov/foia-services/frequently-requested-documents/form-adv-data
   Only the six tables used here are pulled, with HTTP range requests
   (about 200 MB compressed); if the server ignores ranges the whole archive
   is downloaded instead.

Advisers kept: those that claim the venture capital fund adviser exemption
(Item 2.B.(1), rule 203(l)-1) or report at least one "Venture Capital Fund" in
Schedule D 7.B.(1), now (roster) or in any filing since 2011. Firms that
stopped advising or deregistered stay in, from their latest filing.

type_hint: "vc" for 203(l) advisers; otherwise the fund type the adviser runs
most of when it clearly dominates (more than twice its VC fund count):
"private_equity", "hedge_fund" or "asset_manager" (real estate, securitized,
liquidity and other funds); else "vc".

Funds: every "Venture Capital Fund" and "Private Equity Fund" row of a kept
adviser's Schedule D 7.B.(1), one record per private fund ID (805-...), taken
from the newest filing that reports it. Form ADV gives no vintage or fund
size. Gross asset value is a different fact from fund size, so it is not
put in size_usd (the record contract has no field for it).

Side output for sec_form_d: data/raw/sec_adv/derived/formd_file_numbers.tsv
maps the Form D file numbers advisers list for their funds (7.B.(1) question
22) to the adviser, so Form D funds can be linked to their manager by CRD.
data/raw/sec_adv/derived/adviser_people.tsv lists the individuals each adviser
names on Schedule A (owners and executive officers) with the year each took the
role, so sec_form_d can match them to the directors startups name on Form D.

License: public domain (U.S. government work). Same fair-access rules as
sec_form_d: declared User-Agent via VCGRAPH_USER_AGENT, < 7 requests/second.
"""

from __future__ import annotations

import csv
import io
import json
import re
import struct
import sys
import urllib.error
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Iterator

from ..normalize import domain, name_key
from ..records import KINDS, RAW_DIR, StagingWriter
from .sec_form_d import (SecAccessDenied, amount, cik10, country_from_name, decode_line,
                         links_in, norm_file_num, parse_date, sec_download, sec_get,
                         sec_open, smart_title, title_city)

SOURCE = "sec_adv"
_RAW = RAW_DIR / SOURCE
_MANIFEST = _RAW / "manifest.json"
DERIVED_FORMD = _RAW / "derived" / "formd_file_numbers.tsv"
DERIVED_PEOPLE = _RAW / "derived" / "adviser_people.tsv"

ROSTER_PAGE = ("https://www.sec.gov/data-research/sec-markets-data/"
               "information-about-registered-investment-advisers-exempt-reporting-advisers")
DATA_JSON = "https://www.sec.gov/data.json"
IAPD_INDEX = "https://reports.adviserinfo.sec.gov/reports/foia/reports_metadata.json"
IAPD_FILES = "https://reports.adviserinfo.sec.gov/reports/foia/advFilingData"
ARCHIVE_PAGE = "https://www.sec.gov/foia-services/frequently-requested-documents/form-adv-data"
ARCHIVE_KNOWN = ("https://www.sec.gov/files/adv-filing-data-20111105-20241231-part1.zip",
                 "https://www.sec.gov/files/adv-filing-data-20111105-20241231-part2.zip")

TABLES = ("IA_ADV_BASE_A", "ERA_ADV_BASE", "IA_SCHEDULE_D_7B1", "ERA_SCHEDULE_D_7B1",
          "IA_SCHEDULE_D_7B1A22", "ERA_SCHEDULE_D_7B1A22", "IA_SCHEDULE_A_B", "ERA_SCHEDULE_A_B")


def _manifest() -> dict[str, Any]:
    try:
        return json.loads(_MANIFEST.read_text())
    except (OSError, ValueError):
        return {}


META = {
    "name": "SEC Form ADV (registered and exempt reporting advisers, Schedule D private funds)",
    "url": ROSTER_PAGE,
    "license": "Public domain (U.S. government work, SEC / IARD)",
    "as_of": _manifest().get("as_of", "2026-12-01"),
}


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------

def _label_date(name: str) -> str | None:
    """'ia120126-exempt.zip' (MMDDYY) / 'ia06012026-exempt_0.zip' (MMDDYYYY) -> ISO date."""
    m = re.match(r"^ia(\d{8}|\d{6})", name, re.I)
    if not m:
        return None
    d = m.group(1)
    mo, dd, yy = int(d[:2]), int(d[2:4]), d[4:]
    y = int(yy) if len(yy) == 4 else 2000 + int(yy)
    if not (1 <= mo <= 12 and 1 <= dd <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{dd:02d}"


def _discover_roster() -> dict[str, tuple[str, str]]:
    """Latest roster file per population: {'registered'|'exempt': (date, url)}."""
    best: dict[str, tuple[str, str]] = {}

    def offer(kind: str, d: str | None, url: str) -> None:
        if d and (kind not in best or d > best[kind][0]):
            best[kind] = (d, url)

    try:
        html = sec_get(ROSTER_PAGE).decode("utf-8", errors="replace")
        for url in links_in(html):
            name = url.rsplit("/", 1)[-1]
            if re.match(r"^ia\d{6,8}.*\.(zip|xlsx|xls|csv)$", name, re.I):
                offer("exempt" if "exempt" in name.lower() else "registered", _label_date(name), url)
    except SecAccessDenied:
        raise
    except Exception as e:
        print(f"  warning: roster page unreadable ({e}); trying {DATA_JSON}", file=sys.stderr)
    if len(best) < 2:
        try:
            cat = json.loads(sec_get(DATA_JSON))
            for ds in cat.get("dataset", []):
                if "exempt reporting advisers" not in str(ds.get("title", "")).lower():
                    continue
                for dist in ds.get("distribution", []):
                    title, url = str(dist.get("title", "")), str(dist.get("downloadURL", ""))
                    m = re.search(r"([A-Z][a-z]+) (\d{4})", title)
                    if not url or not m:
                        continue
                    try:
                        mo = ["January", "February", "March", "April", "May", "June", "July",
                              "August", "September", "October", "November", "December"
                              ].index(m.group(1)) + 1
                    except ValueError:
                        continue
                    d = f"{m.group(2)}-{mo:02d}-01"
                    if title.startswith("Registered"):
                        offer("registered", d, url)
                    elif title.startswith("Exempt"):
                        offer("exempt", d, url)
        except SecAccessDenied:
            raise
        except Exception as e:
            print(f"  warning: {DATA_JSON} unreadable ({e})", file=sys.stderr)
    return best


def _discover_monthly() -> list[tuple[str, str]]:
    """[(file name, url)] of every IAPD monthly ADV Filing Data ZIP."""
    out: dict[str, str] = {}
    try:
        idx = json.loads(sec_get(IAPD_INDEX))

        def walk(node: Any, year: str | None) -> None:
            if isinstance(node, dict):
                fn = node.get("fileName")
                if isinstance(fn, str) and fn.startswith("ADV_Filing_Data") and fn.endswith(".zip"):
                    y = str(node.get("year") or year or fn[16:20])
                    out[fn] = f"{IAPD_FILES}/{y}/{fn}"
                for k, v in node.items():
                    walk(v, k if re.fullmatch(r"\d{4}", str(k)) else year)
            elif isinstance(node, list):
                for v in node:
                    walk(v, year)

        walk(idx.get("advFilingData", idx), None)
    except SecAccessDenied:
        raise
    except Exception as e:
        print(f"  warning: IAPD index unreadable ({e}); trying month-by-month", file=sys.stderr)
        t = date.today()
        y, m = 2025, 1
        while (y, m) < (t.year, t.month):
            nxt = date(y + (m == 12), m % 12 + 1, 1)
            last = (nxt - date.resolution).day
            fn = f"ADV_Filing_Data_{y}{m:02d}01_{y}{m:02d}{last:02d}.zip"
            out[fn] = f"{IAPD_FILES}/{y}/{fn}"
            y, m = nxt.year, nxt.month
    return sorted(out.items())


def _discover_archive() -> tuple[str, list[str]]:
    """Newest Form ADV Part 1 archive cut that covers Schedule D 7.B.(1)."""
    cuts: dict[str, dict[str, str]] = defaultdict(dict)
    try:
        html = sec_get(ARCHIVE_PAGE).decode("utf-8", errors="replace")
        for url in links_in(html):
            m = re.search(r"adv-filing-data-(\d{8})-(\d{8})-part(\d+)\.zip$", url, re.I)
            if m and m.group(2) >= "20111105":
                cuts[f"{m.group(1)}-{m.group(2)}"][m.group(3)] = url
    except SecAccessDenied:
        raise
    except Exception as e:
        print(f"  warning: Form ADV data page unreadable ({e}); using known archive",
              file=sys.stderr)
    if not cuts:
        return "20111105-20241231", list(ARCHIVE_KNOWN)
    label = max(cuts, key=lambda k: k.split("-")[1])
    return label, [cuts[label][p] for p in sorted(cuts[label])]


def _table_of(member: str) -> str | None:
    base = member.rsplit("/", 1)[-1]
    if not base.lower().endswith(".csv"):
        return None
    m = re.match(r"^(.+?)_\d{8}_\d{8}(?:_\d+)?\.csv$", base, re.I)
    return (m.group(1) if m else base[:-4]).upper()


# Remote ZIP members via HTTP range requests ---------------------------------

class _NoRange(Exception):
    pass


def _range(url: str, start: int, end: int) -> bytes:
    with sec_open(url, headers={"Range": f"bytes={start}-{end}"}) as r:
        if r.status != 206:
            raise _NoRange(url)
        return r.read()


def _remote_entries(url: str) -> list[dict[str, Any]]:
    with sec_open(url, headers={"Range": "bytes=-1048576"}) as r:
        if r.status != 206:
            raise _NoRange(url)
        total = int(r.headers["Content-Range"].rsplit("/", 1)[1])
        tail = r.read()
    tail_start = total - len(tail)
    e = tail.rfind(b"PK\x05\x06")
    if e < 0:
        raise RuntimeError(f"no ZIP directory at the end of {url}")
    _, _, _, n, cd_size, cd_off, _ = struct.unpack("<HHHHIIH", tail[e + 4:e + 22])
    if 0xFFFFFFFF in (cd_size, cd_off) or n == 0xFFFF:
        loc = tail.rfind(b"PK\x06\x07", 0, e)
        z64 = struct.unpack("<Q", tail[loc + 8:loc + 16])[0]
        rec = tail[z64 - tail_start:z64 - tail_start + 56] if z64 >= tail_start \
            else _range(url, z64, z64 + 55)
        n, cd_size, cd_off = struct.unpack("<QQQ", rec[32:56])
    cd = tail[cd_off - tail_start:cd_off - tail_start + cd_size] if cd_off >= tail_start \
        else _range(url, cd_off, cd_off + cd_size - 1)
    out, pos = [], 0
    while pos + 46 <= len(cd) and cd[pos:pos + 4] == b"PK\x01\x02":
        (_sig, _vmade, _vneed, flags, method, _t, _d, _crc, csize, usize, nlen, xlen, clen,
         _disk, _iattr, _eattr, off) = struct.unpack("<4sHHHHHHIIIHHHHHII", cd[pos:pos + 46])
        name = cd[pos + 46:pos + 46 + nlen].decode("utf-8" if flags & 0x800 else "cp437")
        extra = cd[pos + 46 + nlen:pos + 46 + nlen + xlen]
        raw = cd[pos:pos + 46 + nlen + xlen + clen]
        vals = _zip64_values(extra) if 0xFFFFFFFF in (csize, usize, off) else []
        if usize == 0xFFFFFFFF and vals:  # ZIP64 extra order: usize, csize, offset
            usize = vals.pop(0)
        if csize == 0xFFFFFFFF and vals:
            csize = vals.pop(0)
        if off == 0xFFFFFFFF and vals:
            off = vals.pop(0)
        out.append({"name": name, "csize": csize, "usize": usize, "off": off, "raw": raw,
                    "method": method, "nlen": nlen, "xlen": xlen})
        pos += 46 + nlen + xlen + clen
    return out


def _zip64_values(extra: bytes) -> list[int]:
    p = 0
    while p + 4 <= len(extra):
        hid, size = struct.unpack("<HH", extra[p:p + 4])
        if hid == 1:
            body = extra[p + 4:p + 4 + size]
            return [struct.unpack("<Q", body[i:i + 8])[0] for i in range(0, len(body) - 7, 8)]
        p += 4 + size
    return []


def _rebased_central(e: dict[str, Any]) -> bytes:
    """The member's central directory record with its local header offset set to 0."""
    raw = bytearray(e["raw"])
    if struct.unpack("<I", raw[42:46])[0] != 0xFFFFFFFF:
        raw[42:46] = struct.pack("<I", 0)
        return bytes(raw)
    # offset stored in the ZIP64 extra field: rewrite it there
    nlen, xlen = e["nlen"], e["xlen"]
    csize32, usize32 = struct.unpack("<II", raw[20:28])
    p = 46 + nlen
    end = p + xlen
    while p + 4 <= end:
        hid, size = struct.unpack("<HH", raw[p:p + 4])
        if hid == 1:
            slot = p + 4 + 8 * ((usize32 == 0xFFFFFFFF) + (csize32 == 0xFFFFFFFF))
            raw[slot:slot + 8] = struct.pack("<Q", 0)
            break
        p += 4 + size
    return bytes(raw)


def _fetch_member(url: str, e: dict[str, Any], dest: Path) -> None:
    """Copy one member out of a remote ZIP into a standalone one-member ZIP."""
    if e["csize"] >= 0xFFFFFFFF:
        raise _NoRange(f"{e['name']} too large for a single-member copy")
    lh = _range(url, e["off"], e["off"] + 29)
    if lh[:4] != b"PK\x03\x04":
        raise RuntimeError(f"bad local header for {e['name']} in {url}")
    nlen, xlen = struct.unpack("<HH", lh[26:30])
    length = 30 + nlen + xlen + e["csize"]
    tmp = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with sec_open(url, headers={"Range": f"bytes={e['off']}-{e['off'] + length - 1}"}) as r, \
            open(tmp, "wb") as f:
        if r.status != 206:
            raise _NoRange(url)
        got = 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            got += len(chunk)
        if got != length:
            raise ConnectionError(f"short read for {e['name']} ({got} of {length} bytes)")
        central = _rebased_central(e)
        f.write(central)
        f.write(struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(central), length, 0))
    with zipfile.ZipFile(tmp) as z:  # full CRC check
        bad = z.testzip()
    if bad:
        tmp.unlink()
        raise RuntimeError(f"CRC mismatch extracting {e['name']}")
    tmp.replace(dest)


def _fetch_archive(label: str, parts: list[str], refresh: bool) -> list[str]:
    """Pull the wanted tables of the archive cut; return paths (relative to _RAW)."""
    folder = _RAW / "archive" / label
    got: list[str] = []
    for url in parts:
        part_name = url.rsplit("/", 1)[-1]
        full = folder / part_name
        if full.exists() and not refresh and zipfile.is_zipfile(full):
            got.append(str(full.relative_to(_RAW)))
            continue
        try:
            entries = _remote_entries(url)
            for e in entries:
                if _table_of(e["name"]) not in TABLES:
                    continue
                dest = folder / (e["name"].rsplit("/", 1)[-1] + ".zip")
                if not dest.exists() or refresh:
                    print(f"  {part_name}: {e['name']} ({e['csize'] / 1e6:.0f} MB)", flush=True)
                    _fetch_member(url, e, dest)
                got.append(str(dest.relative_to(_RAW)))
        except _NoRange:
            print(f"  {part_name}: no range support, downloading the whole archive", flush=True)
            sec_download(url, full, refresh=refresh)
            got.append(str(full.relative_to(_RAW)))
    return got


def fetch(refresh: bool = False) -> None:
    _RAW.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"roster": {}, "zips": []}
    errors = []

    roster = _discover_roster()
    for kind, (d, url) in sorted(roster.items()):
        dest = _RAW / "roster" / url.rsplit("/", 1)[-1]
        try:
            sec_download(url, dest, refresh=refresh,
                         expect_zip=dest.suffix.lower() in (".zip", ".xlsx"))
            manifest["roster"][kind] = {"file": str(dest.relative_to(_RAW)), "url": url, "date": d}
        except SecAccessDenied:
            raise
        except Exception as e:
            errors.append(f"roster {kind}: {e}")
    if roster:
        manifest["as_of"] = max(d for d, _ in roster.values())

    monthly = _discover_monthly()
    for fn, url in monthly:
        dest = _RAW / "monthly" / fn
        try:
            sec_download(url, dest, refresh=refresh)
            manifest["zips"].append(str(dest.relative_to(_RAW)))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                errors.append(f"{fn}: {e}")
        except SecAccessDenied:
            raise
        except Exception as e:
            errors.append(f"{fn}: {e}")
    print(f"  {len(manifest['zips'])} monthly ADV filing data files", flush=True)

    label, parts = _discover_archive()
    try:
        manifest["zips"] = _fetch_archive(label, parts, refresh) + manifest["zips"]
        manifest["archive"] = {"label": label, "urls": parts}
    except SecAccessDenied:
        raise
    except Exception as e:
        errors.append(f"archive {label}: {e}")

    # drop files from superseded roster months and archive cuts
    keep = {(_RAW / v["file"]).resolve() for v in manifest["roster"].values()}
    for p in (_RAW / "roster").glob("*") if len(keep) == 2 else ():
        if p.is_file() and p.resolve() not in keep:
            p.unlink()
    for p in (_RAW / "archive").glob("*"):
        if p.is_dir() and p.name != label and manifest.get("archive"):
            for q in p.glob("*"):
                q.unlink()
            p.rmdir()

    _MANIFEST.write_text(json.dumps(manifest, indent=1))
    for err in errors:
        print(f"  warning: {err}", file=sys.stderr)
    if not manifest["roster"] and not manifest["zips"]:
        raise RuntimeError("no Form ADV data could be downloaded: " + "; ".join(errors))


# ---------------------------------------------------------------------------
# readers
# ---------------------------------------------------------------------------

def _hkey(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", h.lower())


def _intstr(v: str) -> str:
    v = (v or "").strip()
    return v[:-2] if re.fullmatch(r"\d+\.0", v) else v


def _xlsx_rows(src: Any) -> Iterator[list[str]]:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            with z.open("xl/sharedStrings.xml") as f:
                for _, el in ET.iterparse(f):
                    if el.tag == ns + "si":
                        shared.append("".join(t.text or "" for t in el.iter(ns + "t")))
                        el.clear()
        sheet = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        if not sheet:
            return
        with z.open("xl/worksheets/sheet1.xml" if "xl/worksheets/sheet1.xml" in names
                    else sheet[0]) as f:
            for _, el in ET.iterparse(f):
                if el.tag != ns + "row":
                    continue
                cells: dict[int, str] = {}
                for c in el.iter(ns + "c"):
                    ref = re.match(r"[A-Z]+", c.get("r", "")) if c.get("r") else None
                    col = 0
                    for ch in (ref.group(0) if ref else ""):
                        col = col * 26 + ord(ch) - 64
                    col = col - 1 if ref else len(cells)
                    t = c.get("t")
                    v = c.find(ns + "v")
                    if t == "s" and v is not None and (v.text or "").isdigit():
                        val = shared[int(v.text)]
                    elif t == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(ns + "t"))
                    else:
                        val = v.text if v is not None and v.text else ""
                    cells[col] = val
                el.clear()
                if cells:
                    yield [cells.get(i, "") for i in range(max(cells) + 1)]


def _roster_rows(path: Path) -> Iterator[dict[str, str]]:
    """Rows of one roster file as {normalized header: value}."""
    def from_rows(rows: Iterator[list[str]]) -> Iterator[dict[str, str]]:
        header = None
        for row in rows:
            if header is None:
                header = [_hkey(" ".join(h.split())) for h in row]
                continue
            yield {h: (row[i] if i < len(row) else "") for i, h in enumerate(header) if h}

    def from_csv(raw: Any) -> Iterator[dict[str, str]]:
        # decoded line by line (UTF-8, else Windows-1252); line ends are kept so
        # quoted header cells with embedded newlines still parse
        yield from from_rows(csv.reader(decode_line(b).lstrip("﻿") for b in raw))

    if not zipfile.is_zipfile(path):
        with open(path, "rb") as f:
            yield from from_csv(f)
        return
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if "xl/workbook.xml" in names:
            yield from from_rows(_xlsx_rows(path))
            return
        for n in names:
            low = n.lower()
            if low.endswith(".csv"):
                with z.open(n) as f:
                    yield from from_csv(f)
            elif low.endswith(".xlsx"):
                with z.open(n) as f:
                    yield from from_rows(_xlsx_rows(io.BytesIO(f.read())))


def _repair(line: str, pair_closes: bool) -> str:
    """Re-escape stray quotes inside quoted fields (SEC files don't escape
    them consistently: '"FUND "X" LP"', '"... HEDGE FUND""', '"X" ,')."""
    out: list[str] = []
    i, n, in_q, start = 0, len(line), False, True
    while i < n:
        ch = line[i]
        if not in_q:
            if ch == '"' and start:
                in_q = True
            start = ch == ","
            out.append(ch)
            i += 1
            continue
        if ch != '"':
            out.append(ch)
            i += 1
            continue
        j = i + 1
        while j < n and line[j] == " ":
            j += 1
        if j == n or line[j] == ",":
            out.append('"')
            in_q, i = False, j
            continue
        if i + 1 < n and line[i + 1] == '"':
            k = i + 2
            if pair_closes and (k == n or line[k] == ","):
                out.append('"""')
                in_q, i = False, k
                continue
            out.append('""')
            i += 2
            continue
        out.append('""')
        i += 1
    if in_q:
        out.append('"')
    return "".join(out)


def _parse_line(line: str, n: int) -> list[str]:
    if '"' not in line:
        parts = line.split(",")
        if len(parts) == n:
            return parts
    try:
        row = next(csv.reader([line], strict=True))
        if len(row) == n:
            return row
    except csv.Error:
        pass
    for fixed in (_repair(line, False), _repair(line, True)):
        try:
            row = next(csv.reader([fixed], strict=True))
            if len(row) == n:
                return row
        except csv.Error:
            pass
    return next(csv.reader([line]), [])


def _table_rows(zp: Path, member: str, cols: tuple[str, ...]) -> Iterator[list[str]]:
    """Requested columns of one Form ADV data table, one physical line per row."""
    with zipfile.ZipFile(zp) as z, z.open(member) as f:
        idx: list[int] | None = None
        n = 0
        for raw in f:
            line = decode_line(raw).rstrip("\r\n")
            if idx is None:
                header = [_hkey(h) for h in next(csv.reader([line.lstrip("﻿")]), [])]
                n = len(header)
                idx = [header.index(c) if c in header else -1 for c in cols]
                continue
            if not line.strip():
                continue
            row = _parse_line(line, n)
            yield [row[i].strip() if 0 <= i < len(row) else "" for i in idx]


# ---------------------------------------------------------------------------
# parse
# ---------------------------------------------------------------------------

_KIND = {"venture capital fund": 0, "private equity fund": 1, "hedge fund": 2}
_FUND_TYPE = {0: "venture_capital", 1: "private_equity"}
_PFID = re.compile(r"^805-\d{10}$")


def _fund_kind(t: str) -> int:
    return _KIND.get(t.strip().lower(), 3) if t.strip() else 3


def _num(v: str | None) -> int:
    a = amount(v)
    return a or 0


def _type_hint(vc: int, pe: int, hedge: int, other: int, b21: bool) -> str:
    if b21:
        return "vc"
    cats = {"private_equity": pe, "hedge_fund": hedge, "asset_manager": other}
    top = max(cats, key=lambda k: cats[k])
    if cats[top] > 2 * vc and (cats[top] >= 2 or vc == 0):
        return top
    return "vc"


def _read_roster(files: list[Path]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for p in files:
        for r in _roster_rows(p):
            crd = _intstr(r.get("organizationcrd") or r.get("organizationcrdnumber") or "")
            if not crd.isdigit():
                continue
            other = sum(_num(v) for k, v in r.items()
                        if k.startswith("totalnumberof") and k.endswith("funds")
                        and k not in ("totalnumberofvcfunds", "totalnumberofpefunds",
                                      "totalnumberofhedgefunds"))
            rec = {
                "name": (r.get("primarybusinessname") or r.get("legalname") or "").strip(),
                "city": r.get("mainofficecity", ""), "country": r.get("mainofficecountry", ""),
                "website": (r.get("websiteaddress") or "").strip(),
                "cik": _intstr(r.get("cik", "")), "aum": amount(r.get("5f2c")),
                "vc": _num(r.get("totalnumberofvcfunds")),
                "pe": _num(r.get("totalnumberofpefunds")),
                "hedge": _num(r.get("totalnumberofhedgefunds")), "other": other,
                "any_vc": (r.get("anyvcfunds") or "").strip().upper() == "Y",
                "b21": (r.get("2b1") or "").strip().upper() == "Y",
            }
            prev = out.get(crd)
            if prev:  # in both files (moving between populations): fill gaps, OR flags
                for k, v in rec.items():
                    if k in ("any_vc", "b21"):
                        prev[k] = prev[k] or v
                    elif not prev.get(k) and v:
                        prev[k] = v
            else:
                out[crd] = rec
    return out


def _sources() -> tuple[list[Path], list[Path]]:
    m = _manifest()
    roster = [_RAW / v["file"] for v in m.get("roster", {}).values()
              if (_RAW / v["file"]).exists()]
    zips = [_RAW / z for z in m.get("zips", []) if (_RAW / z).exists()]
    if not m:
        roster = sorted((_RAW / "roster").glob("ia*"))
        zips = sorted((_RAW / "archive").glob("*/*.zip")) + sorted((_RAW / "monthly").glob("*.zip"))
    return roster, zips


def parse() -> dict[str, int]:
    roster_files, zips = _sources()
    if not roster_files and not zips:
        print(f"  warning: no Form ADV data in {_RAW}; run `python3 -m vcgraph fetch {SOURCE}` "
              "first (needs VCGRAPH_USER_AGENT). Staging left unchanged.", file=sys.stderr)
        return {k: 0 for k in KINDS}

    roster = _read_roster(roster_files)
    print(f"  roster: {len(roster)} advisers", flush=True)

    tables: dict[str, list[tuple[Path, str]]] = defaultdict(list)
    for zp in zips:
        with zipfile.ZipFile(zp) as z:
            for n in z.namelist():
                t = _table_of(n)
                if t in TABLES:
                    tables[t].append((zp, n))

    def rows(prefix_tables: tuple[str, ...], cols: tuple[str, ...]) -> Iterator[list[str]]:
        for t in prefix_tables:
            for zp, member in tables.get(t, []):
                yield from _table_rows(zp, member, cols)

    sched = ("IA_SCHEDULE_D_7B1", "ERA_SCHEDULE_D_7B1")
    # pass 1: private funds per filing, by type [vc, pe, hedge, other]
    counts: dict[int, list[int]] = {}
    for fid, ftype in rows(sched, ("filingid", "fundtype")):
        if fid.isdigit():
            c = counts.get(int(fid))
            if c is None:
                c = counts[int(fid)] = [0, 0, 0, 0]
            c[_fund_kind(ftype)] += 1
    print(f"  schedule D 7.B.(1): {len(counts)} filings with private funds", flush=True)

    # pass 2: filings -> adviser
    kept = {crd for crd, r in roster.items() if r["b21"] or r["vc"] > 0 or r["any_vc"]}
    filing_crd: dict[int, tuple[str, str]] = {}
    latest: dict[str, list] = {}   # crd -> [date, fid, name, city, country, aum, b21]
    for table in ("IA_ADV_BASE_A", "ERA_ADV_BASE"):
        for fid, ds, a1, b1, crd, city, country, b21, aum in rows(
                (table,), ("filingid", "datesubmitted", "1a", "1b1", "1e1", "1f1city",
                           "1f1country", "2b1", "5f2c")):
            crd = _intstr(crd)
            if not fid.isdigit() or not crd.isdigit():
                continue
            f, d = int(fid), parse_date(ds) or ""
            c = counts.get(f)
            if c and (c[0] or c[1]):
                filing_crd[f] = (crd, d)
            claims = b21.upper() == "Y"
            if claims or (c and c[0]):
                kept.add(crd)
            lt = latest.get(crd)
            if lt is None or (d, f) > (lt[0], lt[1]):
                latest[crd] = [d, f, (b1 or a1).strip(), city, country, amount(aum),
                               claims or bool(lt and lt[6])]
            elif claims:
                lt[6] = True
    print(f"  base filings: {len(latest)} advisers, {len(kept)} kept", flush=True)

    def firm_info(crd: str) -> dict[str, Any]:
        r, lt = roster.get(crd), latest.get(crd)
        if r and any(r[k] for k in ("vc", "pe", "hedge", "other")):
            vc, pe, hedge, other = r["vc"], r["pe"], r["hedge"], r["other"]
        else:
            vc, pe, hedge, other = counts.get(lt[1], [0, 0, 0, 0]) if lt else [0, 0, 0, 0]
        b21 = bool((r and r["b21"]) or (lt and lt[6]))
        name = (r and r["name"]) or (lt and lt[2]) or ""
        website = (r and r["website"]) or None
        if website and website == website.upper():
            website = website.lower()
        cik = cik10(r["cik"]) if r and r["cik"].isdigit() else None
        ids: dict[str, str] = {"sec_crd": crd}
        if cik:
            ids["sec_cik"] = cik
        dom = domain(website)
        if dom:
            ids["domain"] = dom
        aum = (r and r["aum"]) or (lt and lt[5]) or None
        return {
            "kind": "firm", "key": crd, "name": smart_title(name) or f"CRD {crd}",
            "country": country_from_name((r and r["country"]) or (lt and lt[4]) or ""),
            "city": title_city((r and r["city"]) or (lt and lt[3]) or ""),
            "website": website, "type_hint": _type_hint(vc, pe, hedge, other, b21),
            "aum_usd": aum if aum and aum > 0 else None, "ids": ids,
        }

    # pass 3: VC and PE funds of kept advisers, newest filing per fund
    funds: dict[str, list] = {}
    for fid, fname, pfid, ftype in rows(sched, ("filingid", "fundname", "fundid", "fundtype")):
        k = _fund_kind(ftype)
        if k > 1 or not fid.isdigit():
            continue
        fc = filing_crd.get(int(fid))
        if not fc or fc[0] not in kept or not fname:
            continue
        crd, d = fc
        key = pfid if _PFID.match(pfid) else f"{crd}:{name_key(fname)}"
        cur = funds.get(key)
        if cur is None or (d, int(fid)) > (cur[0], cur[1]):
            funds[key] = [d, int(fid), fname, k, crd]

    # pass 4: Form D file numbers listed for those filings' funds
    fnmap: dict[int, tuple[str, str]] = {}
    for fid, fnum in rows(("IA_SCHEDULE_D_7B1A22", "ERA_SCHEDULE_D_7B1A22"),
                          ("filingid", "formdfilenumber")):
        fc = filing_crd.get(int(fid)) if fid.isdigit() else None
        fn = norm_file_num(fnum)
        if fc and fn and (fn not in fnmap or fc[1] > fnmap[fn][1]):
            fnmap[fn] = fc

    # pass 5: the people each adviser names as its owners and executive officers
    # (Schedule A), with the year each took the role: sec_form_d matches them to
    # the directors that startups name on their own Form D filings
    people: dict[tuple[str, str], list] = {}  # (crd, person key) -> [name, title, from, last filing]
    for fid, sched, full, kind, title, acquired in rows(
            ("IA_SCHEDULE_A_B", "ERA_SCHEDULE_A_B"),
            ("filingid", "schedule", "fulllegalname", "defei", "titleorstatus", "statusacquired")):
        fc = filing_crd.get(int(fid)) if fid.isdigit() else None
        # Schedule A: direct owners and officers; B: owners through other entities
        # (trustees there hold for someone else)
        if (not fc or fc[0] not in kept or kind.upper() != "I" or sched.upper() not in ("A", "B")
                or (sched.upper() == "B" and "TRUSTEE" in title.upper())):
            continue
        last, _, rest = full.partition(",")
        first = (rest.replace(",", " ").split() or [""])[0].strip(".")
        k = name_key(f"{first} {last}")
        if len(first) < 2 or len(k) < 6:
            continue
        crd, d = fc
        y = re.search(r"(19|20)\d\d", acquired)
        since = int(y.group(0)) if y else int(d[:4] or 0)
        cur = people.get((crd, k))
        if cur is None:
            people[(crd, k)] = [smart_title(f"{first} {last.strip()}"), title, since, d]
        else:
            cur[2] = min(cur[2], since)
            if d > cur[3]:
                cur[1], cur[3] = title, d

    with StagingWriter(SOURCE) as w:
        for crd in sorted(kept, key=int):
            w.write(firm_info(crd))
        for key, (d, fid, fname, k, crd) in funds.items():
            w.write({"kind": "fund", "key": key, "firm_key": crd, "name": smart_title(fname),
                     "fund_type": _FUND_TYPE[k]})
        counts_out = dict(w.counts)

    DERIVED_FORMD.parent.mkdir(parents=True, exist_ok=True)
    tmp = DERIVED_FORMD.with_name(DERIVED_FORMD.name + ".part")
    info_cache: dict[str, dict[str, Any]] = {}
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("file_num\tcrd\tname\tcountry\tcity\ttype_hint\tdate\n")
        for fn, (crd, d) in sorted(fnmap.items()):
            fi = info_cache.get(crd) or info_cache.setdefault(crd, firm_info(crd))
            cells = [str(fn), crd, fi["name"], fi["country"] or "", fi["city"] or "",
                     fi["type_hint"], d]
            f.write("\t".join(c.replace("\t", " ") for c in cells) + "\n")
    tmp.replace(DERIVED_FORMD)
    tmp = DERIVED_PEOPLE.with_name(DERIVED_PEOPLE.name + ".part")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("crd\tperson_key\tname\ttitle\tsince\tlast_filing\n")
        for (crd, k), (name, title, since, d) in sorted(people.items()):
            cells = [crd, k, name or "", title, str(since), d]
            f.write("\t".join(c.replace("\t", " ") for c in cells) + "\n")
    tmp.replace(DERIVED_PEOPLE)

    n_vc = sum(1 for v in funds.values() if v[3] == 0)
    print(f"  funds: {n_vc} venture capital, {len(funds) - n_vc} private equity; "
          f"{len(fnmap)} Form D file numbers -> {DERIVED_FORMD.relative_to(RAW_DIR.parent.parent)}; "
          f"{len(people)} owners and officers -> {DERIVED_PEOPLE.name}", flush=True)
    return counts_out
