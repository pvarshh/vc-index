"""Is the company's website domain still registered? A derived source.

Checks every company domain staged by the other sources. A domain that no
longer resolves (neither the bare domain nor www.) is weak evidence that the
company is gone: it emits a "presumed_closed" outcome with basis "inferred".
Rebrands and acquisitions also retire domains, so the index only counts these
in its "broad" mode, and any reported outcome takes precedence.

Run it after the other connectors (ORDER puts it last).
"""

from __future__ import annotations

import json
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .. import dnscheck
from ..normalize import domain as host_of
from ..records import NOT_REDISTRIBUTED, RAW_DIR, StagingWriter, read_staging, staged_sources

SOURCE = "dns_liveness"
ORDER = 100
META = {
    "name": "DNS liveness check of company domains",
    "url": None,
    "license": "Derived (own measurement)",
    "as_of": None,
}
_RAW = RAW_DIR / SOURCE
_RESULTS = _RAW / "results.json"
_WORKERS = 48


def _lookup(host: str) -> str:
    return dnscheck.status(host)


def _check(domain: str) -> str:
    a = _lookup(domain)
    if a != "gone":
        return a
    b = _lookup("www." + domain)
    return "gone" if b == "gone" else b


def _domains() -> set[str]:
    """Company domains from sources whose records may be passed on. The other
    derived checks only copy domains, and a domain that only a restricted source
    gives is neither checked nor staged."""
    out: set[str] = set()
    for s in staged_sources():
        if s in (SOURCE, "websites", "sec_acquisitions") or s in NOT_REDISTRIBUTED:
            continue
        for r in read_staging(s, "company"):
            # as the matcher reads it: asked as written, "entangl.com," never resolves
            if d := host_of(r.get("domain") or (r.get("ids") or {}).get("domain")):
                out.add(d)
    return out


def fetch(refresh: bool = False) -> None:
    _RAW.mkdir(parents=True, exist_ok=True)
    canary = f"{uuid.uuid4().hex}.com"
    if _lookup(canary) != "gone":
        raise RuntimeError("this network's resolver answers for nonexistent domains "
                           "(NXDOMAIN hijacking); liveness results would be meaningless")
    results = {} if refresh or not _RESULTS.exists() else json.loads(_RESULTS.read_text())
    # "v2": answered by DNS servers directly. Older "gone" came from the system resolver,
    # which says "no such name" when flooded, so each is asked again once.
    # "v3": address records counted, not answers (an alias to nothing is no address);
    # "ok" judged by v2, which counted aliases, is asked again once
    todo = sorted({d for d in _domains() if results.get(d, {}).get("status") in (None, "error")}
                  | {d for d, r in results.items() if r.get("status") == "gone" and not r.get("v2")}
                  | {d for d, r in results.items() if r.get("status") == "ok" and r.get("v2") and not r.get("v3")})
    today = time.strftime("%Y-%m-%d")
    print(f"  checking {len(todo)} domains ({len(results)} cached)", flush=True)
    with ThreadPoolExecutor(_WORKERS) as pool:
        for i, (d, st) in enumerate(zip(todo, pool.map(_check, todo)), 1):
            results[d] = {"status": st, "checked": today, "v2": True, "v3": True}
            if i % 5000 == 0:
                print(f"  {i}/{len(todo)}", flush=True)
    # A second look at every "gone" domain screens out transient failures.
    gone = [d for d, r in results.items() if r["status"] == "gone" and r.get("rechecked") != today]
    with ThreadPoolExecutor(_WORKERS) as pool:
        for d, st in zip(gone, pool.map(_check, gone)):
            results[d] = {"status": st, "checked": today, "rechecked": today, "v2": True, "v3": True}
    check_mail(results)
    _RESULTS.write_text(json.dumps(results, sort_keys=True))


def check_mail(results: dict[str, dict]) -> None:
    """Where each gone domain takes its mail: a name with no address but working mail
    (Cobham's, after Advent took it private) belongs to someone still."""
    today = time.strftime("%Y-%m-%d")
    todo = [d for d, r in results.items() if r["status"] == "gone" and r.get("mail_checked") != r["checked"]]
    with ThreadPoolExecutor(_WORKERS) as pool:
        for d, m in zip(todo, pool.map(dnscheck.mail, todo)):
            if m != "error":
                results[d]["mail"], results[d]["mail_checked"] = m, results[d]["checked"] or today


def parse() -> dict[str, int]:
    results = json.loads(_RESULTS.read_text()) if _RESULTS.exists() else {}
    known = _domains() if results else set()
    with StagingWriter(SOURCE) as w:
        for d, r in sorted(results.items()):
            if r["status"] != "gone" or d not in known or r.get("mail") == "yes":
                continue  # alive, no source we may pass on gives it now, or its mail still runs
            w.write({"kind": "company", "key": d, "name": d, "domain": d, "ids": {"domain": d}})
            w.write({"kind": "outcome", "company_key": d, "status": "presumed_closed",
                     "as_of": r["checked"], "basis": "inferred",
                     "detail": "website domain no longer resolves"})
        return w.counts
