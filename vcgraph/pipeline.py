"""Keep the graph and the index current, unattended.

    python -m vcgraph refresh     one nightly run (below)
    python -m vcgraph archives    the archive worker: runs continuously
    python -m vcgraph schedule    install both as macOS launchd agents
    python -m vcgraph status      what the last runs did

A nightly run, in order; a failing step is logged and the rest go on:

1. fetch each source whose turn has come (PLAN: how often, and whether to
   download it again or only add what is new). Fixed snapshots are never
   fetched again. Before a source is downloaded again its raw files are
   backed up; if the fetch fails, or the new data parses to under 70% of the
   records it gave last time, the backup is put back and the source keeps its
   last good data. A firm redesigning its portfolio page cannot empty it.
2. firm portfolio pages: a full live re-crawl once a week. A site that fails
   keeps its last good crawl for KEEP_DAYS (portfolios.py).
3. the DNS check of new company domains, then our website check: every new
   domain, plus a rolling recheck of verdicts older than WEB_MAX_AGE days
   (WEB_BUDGET a night, oldest first), so the whole set is revisited monthly.
4. resolve; acquisitions in SEC filings for companies now presumed dead
   (weekly); resolve again.
5. tests, then export to a candidate file and compare it with the published
   one. A candidate that loses more than a tenth of its firms, companies,
   investments or ranked firms, or whose dead share of checked websites moves
   more than five points, is held back at data/export_candidate.json for a
   person to look at; `python -m vcgraph accept --reason "..."` then publishes
   it. Otherwise it replaces site/data/vcindex.json, and the state records its
   checksum and the graph it came from: `publish` pushes nothing else.

After a manual rebuild (resolve, then `python -m vcindex.export`),
`python -m vcgraph accept` runs the tests and the gate on the site's data and
records it as the published export; `--reason` accepts one the gate holds back,
`--database` also releases the database now.

The archive worker looks up archived copies of firms' portfolio pages
(Wayback Machine and Common Crawl) at the pace those services allow, which
takes days for the first pass; each run of `refresh` parses whatever it has.

State: data/pipeline_state.json (last fetch and record counts per source);
data/status.json (the last run); data/archives_status.json; data/logs/.
Locks in data/locks/ keep scheduled and manual runs from writing the same
files at once.
"""

from __future__ import annotations

import contextlib
from collections import defaultdict
import datetime as dt
import gzip
import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

from .connectors import all_connectors
from .locks import Busy, held
from .records import RAW_DIR, ROOT

DATA = ROOT / "data"
STATE = DATA / "pipeline_state.json"
STATUS = DATA / "status.json"
ARCHIVE_STATUS = DATA / "archives_status.json"
LOGS = DATA / "logs"
BACKUP = DATA / "backup"
SITE_DATA = ROOT / "site" / "data" / "vcindex.json"
CANDIDATE = DATA / "export_candidate.json"

# source: (days between fetches, download again (True) or only add what is new (False));
# None: a fixed snapshot (pinned by checksum or a dated export), fetched once
PLAN: dict[str, tuple[int, bool] | None] = {
    "crunchbase2013": None, "crunchbase2015": None, "india_trakin": None, "curated": None,
    "ritter_ipo": None, "cbinsights_unicorns": None, "fliar": None, "sbir": None,
    "sec_adv": (30, False),     # new monthly roster files and ADV zips
    "sec_form_d": (1, False),   # new quarterly data sets, and every filing since from the daily indexes
    "wikidata": (30, True),
    "sec_tickers": (1, True),   # SEC's daily list of listed companies
    "techeu": (30, True),
    "yc": (7, True),
}
FIRM_PLAN = (7, True)          # the single-firm portfolio connectors
DERIVED = {"portfolios", "dns_liveness", "websites", "sec_acquisitions"}
BACKUP_PATHS = {"portfolios": "sites"}  # back up only this part of a source's raw folder
NO_BACKUP = {"websites", "dns_liveness", "sec_acquisitions", "sec_form_d"}  # incremental: nothing is deleted
PORTFOLIO_DAYS = 7
ACQUISITIONS_DAYS = 7
WEB_MAX_AGE = 30
WEB_BUDGET = 15000
MIN_KEEP = 0.7                 # a re-download giving under 70% of last time's records is rolled back
MAX_DROP = 0.10                # the export gate
MAX_DEAD_SHIFT = 0.05
# Steps whose failure means the graph or the export may not be what the tests and
# the gate saw: nothing is published after one until `accept` records an export.
CORE_STEPS = {"resolve", "resolve again", "tests", "export"}


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _seed_state() -> dict:
    """The first run starts from what is on disk: each source's last fetch date
    and its staged record count, so nothing is fetched again before its turn."""
    from .records import STAGING_DIR
    state: dict = {"fetched": {}, "counts": {}}
    for k in all_connectors():
        f = RAW_DIR / k / "_fetched.json"
        when = _load(f).get("fetched") if f.exists() else None
        if not when and (RAW_DIR / k).exists():
            when = dt.date.fromtimestamp((RAW_DIR / k).stat().st_mtime).isoformat()
        if when:
            state["fetched"][k] = when
        n = 0
        for j in (STAGING_DIR / k).glob("*.jsonl"):
            with open(j, "rb") as f:
                n += sum(1 for _ in f)
        if n:
            state["counts"][k] = n
    return state


class Run:
    def __init__(self) -> None:
        self.started = _now()
        self.steps: list[dict] = []
        self.state = _load(STATE) or _seed_state()
        self.state.setdefault("fetched", {})
        self.state.setdefault("counts", {})
        self.held: str | None = None
        self.kept: list[str] = []

    def step(self, name: str, fn, *args, **kw):
        t = time.time()
        print(f"[{time.strftime('%H:%M:%S')}] {name} ...", flush=True)
        try:
            note, ok = fn(*args, **kw), True
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001 - one step failing must not stop the run
            ok, note = False, f"{type(e).__name__}: {e}"[:400]
            traceback.print_exc()
        rec = {"step": name, "ok": ok, "seconds": round(time.time() - t),
               "note": note if isinstance(note, str) else None}
        self.steps.append(rec)
        print(f"  {'ok' if ok else 'FAILED'} in {rec['seconds']}s{': ' + rec['note'] if rec['note'] else ''}",
              flush=True)
        return ok

    def due(self, key: str, days: int | None) -> bool:
        last = self.state["fetched"].get(key)
        if days is None:
            return last is None
        return last is None or (dt.date.today() - dt.date.fromisoformat(last[:10])).days >= days

    def save(self) -> None:
        # `accept` and `publish` may write while a run goes on: keep their newer records
        disk = _load(STATE)
        if disk.get("db_release", "") > self.state.get("db_release", ""):
            self.state["db_release"] = disk["db_release"]
            if disk.get("release_code"):
                self.state["release_code"] = disk["release_code"]
        if (disk.get("published") or {}).get("at", "") > (self.state.get("published") or {}).get("at", ""):
            self.state["published"] = disk["published"]
        STATE.write_text(json.dumps(self.state, indent=1, sort_keys=True))


def _ordered():
    return sorted(all_connectors().items(), key=lambda kv: (getattr(kv[1], "ORDER", 50), kv[0]))


def _total(counts) -> int:
    return sum(counts.values()) if isinstance(counts, dict) else int(counts or 0)


def _backup(source: str) -> Path | None:
    src = RAW_DIR / source / BACKUP_PATHS.get(source, "")
    if not src.exists():
        return None
    dest = BACKUP / source
    shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest)
    return dest


def _restore(source: str, backup: Path | None) -> None:
    if backup is None:
        return
    dest = RAW_DIR / source / BACKUP_PATHS.get(source, "")
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(backup, dest)


def update_source(run: Run, source: str, mod, refresh: bool, **kw) -> str:
    """Fetch one source and parse it; go back to the last good data if the
    fetch fails or the result shrinks below MIN_KEEP of last time."""
    backup = _backup(source) if source not in NO_BACKUP else None
    before = run.state["counts"].get(source)
    with held(f"fetch-{source}"):
        try:
            mod.fetch(refresh=refresh, **kw)
            counts = _parse_one(source, mod)
        except Exception as e:
            if backup is None:
                raise
            _restore(source, backup)
            with contextlib.suppress(Exception):
                _parse_one(source, mod)
            run.kept.append(source)
            raise RuntimeError(f"kept the last good data: {type(e).__name__}: {e}"[:300]) from e
        n = _total(counts)
        if before and n < MIN_KEEP * before and backup is not None:
            _restore(source, backup)
            _parse_one(source, mod)
            run.kept.append(source)
            raise RuntimeError(f"the new data gave {n} records, {before} last time: kept the last good data")
    run.state["counts"][source] = n
    run.state["fetched"][source] = _now()
    run.save()
    return f"{n} records"


def _parse_one(source: str, mod):
    """Parse one source. Parses of one source wait for each other; a parse never waits
    for a fetch, since fetches write each raw file whole (write, then rename)."""
    with held(f"stage-{source}", wait=True):
        return mod.parse()


def _parse(names: list[str]) -> str:
    conns = all_connectors()
    return ", ".join(f"{k}={_total(_parse_one(k, conns[k]))}" for k in names)


def _resolve() -> str:
    from .resolve import build
    with held("graph", wait=True):
        s = build()
    return f"firms={s['firms']} companies={s['companies']} investments={s['investments']}"


def _tests() -> str:
    # in a fresh interpreter: code edited during a long run is then tested as one version,
    # not new tests against the modules this process loaded hours ago
    r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                       cwd=ROOT, capture_output=True, text=True, timeout=1800)
    out = r.stderr.strip()
    if r.returncode:
        raise RuntimeError(out[-1500:])
    ran = next((ln.split()[1] for ln in out.splitlines() if ln.startswith("Ran ")), "?")
    return f"{ran} tests passed"


def summary(doc: dict) -> dict:
    m = doc["meta"]
    v = (m.get("web") or {}).get("verdicts") or {}
    checked = sum(v.get(k, 0) for k in ("dead", "alive", "moved", "acquired", "repurposed"))
    return {"firms": m["totals"]["firms"], "companies": m["totals"]["companies"],
            "investments": m["totals"]["investments"], "ranked": len(doc["firms"]),
            "dead_share": round(v.get("dead", 0) / checked, 4) if checked else None}


def gate(old: dict | None, new: dict) -> str | None:
    """Why a new export should be held back, or None to publish it."""
    if not old:
        return None
    for k in ("firms", "companies", "investments", "ranked"):
        if old.get(k) and new[k] < (1 - MAX_DROP) * old[k]:
            return f"{k} fell from {old[k]} to {new[k]}"
    if old.get("dead_share") is not None and new.get("dead_share") is not None \
            and abs(new["dead_share"] - old["dead_share"]) > MAX_DEAD_SHIFT:
        return f"dead share of checked websites moved from {old['dead_share']} to {new['dead_share']}"
    return None


GRAPH = DATA / "vcgraph.sqlite"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _graph_built_at(path: Path | None = None) -> str | None:
    """When the graph at `path` was built (its meta table), or None without one."""
    path = path or GRAPH
    if not path.exists():
        return None
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = db.execute("SELECT v FROM meta WHERE k = 'built_at'").fetchone()
    except sqlite3.Error:
        row = None
    finally:
        db.close()
    return row[0] if row else None


def _older_than_graph(export: Path, doc: dict, built: str | None) -> str | None:
    """Why an export can't be the one built from the graph built at `built`, or None.
    An export naming its graph must name this one; one that doesn't must at least
    have been written after the graph was."""
    if not built:
        return "there is no graph"
    named = (doc.get("meta") or {}).get("graph_built_at")
    if named:
        return None if named == built else f"the export was built from the graph of {named}, not {built}"
    when = dt.datetime.fromisoformat(built.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.astimezone()
    if export.stat().st_mtime < when.timestamp():
        return f"the export predates the graph (built {built}): export again"
    return None


def _record(export_sha: str, built: str | None, new: dict, **extra) -> dict:
    return {"at": _now(), "sha256": export_sha, "graph_built_at": built, **extra, **new}


def _export(run: Run) -> str:
    from vcindex.export import build
    tests = [s for s in run.steps if s["step"] == "tests"]
    if tests and not tests[-1]["ok"]:
        # no candidate from broken code, and none left over for `accept` to publish
        CANDIDATE.unlink(missing_ok=True)
        run.held = "the tests failed"
        return f"held back: {run.held}; no candidate was built"
    with held("graph", wait=True):
        build(out=CANDIDATE)
        built = _graph_built_at()
    new = summary(json.loads(CANDIDATE.read_text()))
    old = summary(json.loads(SITE_DATA.read_text())) if SITE_DATA.exists() else None
    run.held = gate(old, new)
    if run.held:
        return f"held back: {run.held}; the candidate is at {CANDIDATE.relative_to(ROOT)}"
    with held("graph", wait=True):
        CANDIDATE.replace(SITE_DATA)
        sha = _sha256(SITE_DATA)
    run.state["published"] = _record(sha, built, new)
    run.save()
    return json.dumps(new)


def refresh() -> int:
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        with held("refresh"):
            return _refresh()
    except Busy:
        print("another refresh is running", file=sys.stderr)
        return 1


MIN_FREE_GB = 3.0  # the graph is rebuilt beside the old one (~0.5 GB), backups need room too


def free_gb() -> float:
    return shutil.disk_usage(DATA).free / 1e9


def _refresh() -> int:
    if free_gb() < MIN_FREE_GB:
        msg = f"the disk is nearly full ({free_gb():.1f} GB free, {MIN_FREE_GB:.0f} GB needed): nothing was run"
        STATUS.write_text(json.dumps({"started": _now(), "finished": _now(), "held": msg, "failed": [],
                                      "kept_last_good": [], "steps": []}, indent=1))
        print(msg, file=sys.stderr)
        return 3
    run = Run()
    conns = dict(_ordered())
    for k, m in conns.items():
        if k in DERIVED:
            continue
        plan = PLAN.get(k, FIRM_PLAN)
        if run.due(k, plan and plan[0]):
            run.step(f"update {k}", update_source, run, k, m, bool(plan and plan[1]))
        elif getattr(m, "incomplete", None) and m.incomplete():
            # the last pull stopped partway: resume it now, not at its next turn
            run.step(f"finish {k}", update_source, run, k, m, False)
    if run.due("portfolios", PORTFOLIO_DAYS):
        os.environ["VCGRAPH_WAYBACK"] = "0"  # archive lookups belong to the archive worker
        try:
            run.step("crawl firm portfolio pages", update_source, run, "portfolios", conns["portfolios"], True)
        finally:
            os.environ.pop("VCGRAPH_WAYBACK", None)
    else:
        run.step("parse firm portfolio pages and archived copies", _parse, ["portfolios"])
    run.step("DNS check of new company domains", update_source, run, "dns_liveness", conns["dns_liveness"], False)
    run.step("check company websites", update_source, run, "websites", conns["websites"], False,
             max_age=WEB_MAX_AGE, budget=WEB_BUDGET)
    run.step("resolve", _resolve)
    if run.due("sec_acquisitions", ACQUISITIONS_DAYS):
        if run.step("acquisitions in SEC filings", update_source, run, "sec_acquisitions",
                    conns["sec_acquisitions"], False):
            run.step("resolve again", _resolve)
    run.step("tests", _tests)
    if run.step("export", _export, run) and not run.held and _load(PUBLISH).get("pages"):
        run.step("publish to GitHub Pages", publish, run)

    status = {"started": run.started, "finished": _now(), "held": run.held,
              "failed": [s["step"] for s in run.steps if not s["ok"]],
              "kept_last_good": run.kept, "steps": run.steps,
              "published": run.state.get("published"), "archives": _load(ARCHIVE_STATUS)}
    STATUS.write_text(json.dumps(status, indent=1))
    print(json.dumps({k: status[k] for k in ("finished", "held", "failed", "kept_last_good")}), flush=True)
    return 0 if not status["failed"] and not run.held else 3


# --- the archive worker ---------------------------------------------------------

def archives(once: bool = False) -> int:
    """Look up archived copies of firms' portfolio pages, continuously."""
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        with held("archives"):
            while True:
                if free_gb() < 1.0:
                    ARCHIVE_STATUS.write_text(json.dumps({"paused": _now(), "why": f"disk nearly full: {free_gb():.2f} GB free"}))
                    time.sleep(3600)
                    continue
                left = _archive_pass()
                if once:
                    return 0
                time.sleep(3600 if left else 6 * 3600)
    except Busy:
        print("the archive worker is already running", file=sys.stderr)
        return 1


def _archive_pass() -> int:
    from .connectors import portfolios as p
    from .connectors._portfolio import load_json, raw_dir
    base = raw_dir(p.SOURCE)
    notes: dict = {"started": _now()}
    # firm sites whose live crawl found no portfolio page: look for one in the archive
    pending = [f.stem for f in (base / "sites").glob("*.json") if load_json(f).get("wb_pending")]
    notes["discovery_pending"] = len(pending)
    ARCHIVE_STATUS.write_text(json.dumps({"running": notes["started"], **notes}))
    if pending and p.archive_up():
        # no lock: this crawl can overlap the weekly one. Both write each site's file
        # whole, and a crawl that finds nothing keeps what archive discovery found.
        try:
            os.environ["VCGRAPH_PORTFOLIO_ONLY"] = ",".join(pending)
            os.environ["VCGRAPH_WAYBACK"] = "1"
            p.fetch()
        except Exception as e:  # noqa: BLE001 - the archive failing
            notes["discovery"] = repr(e)[:200]
        finally:
            os.environ.pop("VCGRAPH_PORTFOLIO_ONLY", None)
            os.environ.pop("VCGRAPH_WAYBACK", None)

    def wayback():
        p._archive_down.clear()
        p.wayback_until_done(12)

    def commoncrawl():
        notes["commoncrawl_left"] = p.commoncrawl_from_files()

    threads = [threading.Thread(target=f, daemon=True) for f in (wayback, commoncrawl)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    notes.update(finished=_now(),
                 sites_with_portfolio=sum(1 for f in (base / "sites").glob("*.json")
                                          if load_json(f).get("portfolio_urls")),
                 wayback_files=len(list((base / "wayback").glob("*.json"))),
                 commoncrawl_files=len(list((base / "commoncrawl").glob("*.json"))))
    ARCHIVE_STATUS.write_text(json.dumps(notes, indent=1))
    print(json.dumps(notes), flush=True)
    return int(notes.get("commoncrawl_left") or 0)


# --- the schedule (macOS launchd) -------------------------------------------------

AGENTS = {
    "com.vcindex.refresh": {"args": ["refresh"], "log": "refresh.log",
                           "when": "<key>StartCalendarInterval</key><dict><key>Hour</key><integer>2</integer>"
                                   "<key>Minute</key><integer>17</integer></dict>"},
    "com.vcindex.archives": {"args": ["archives"], "log": "archives.log",
                            "when": "<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>"
                                    "<key>ThrottleInterval</key><integer>1800</integer>"},
}
AGENT_DIR = Path.home() / "Library" / "LaunchAgents"


def _plist(label: str, spec: dict) -> str:
    env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "PYTHONUNBUFFERED": "1"}
    if os.environ.get("VCGRAPH_USER_AGENT"):  # sent to SEC hosts only (vcgraph/http.py)
        env["VCGRAPH_USER_AGENT"] = os.environ["VCGRAPH_USER_AGENT"]
    env_xml = "".join(f"<key>{k}</key><string>{v}</string>" for k, v in env.items())
    args = "".join(f"<string>{a}</string>" for a in [sys.executable, "-m", "vcgraph", *spec["args"]])
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{label}</string>
<key>ProgramArguments</key><array>{args}</array>
<key>WorkingDirectory</key><string>{ROOT}</string>
<key>EnvironmentVariables</key><dict>{env_xml}</dict>
{spec["when"]}
<key>StandardOutPath</key><string>{LOGS / spec["log"]}</string>
<key>StandardErrorPath</key><string>{LOGS / spec["log"]}</string>
<key>Nice</key><integer>10</integer>
<key>LowPriorityIO</key><true/>
</dict></plist>
"""


def schedule() -> str:
    """Install (or update) the nightly refresh and the archive worker as launchd agents."""
    LOGS.mkdir(parents=True, exist_ok=True)
    AGENT_DIR.mkdir(parents=True, exist_ok=True)
    uid = os.getuid()
    for label, spec in AGENTS.items():
        path = AGENT_DIR / f"{label}.plist"
        path.write_text(_plist(label, spec))
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(path)], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"launchctl bootstrap {label} failed: {r.stderr.strip()}")
    return (f"installed {', '.join(AGENTS)} in {AGENT_DIR}: the refresh runs nightly at 02:17, "
            f"the archive worker runs continuously; logs in {LOGS}")


def unschedule() -> str:
    uid = os.getuid()
    for label in AGENTS:
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
        with contextlib.suppress(FileNotFoundError):
            (AGENT_DIR / f"{label}.plist").unlink()
    return f"removed {', '.join(AGENTS)}"


def accept(reason: str | None = None, database: bool = False) -> str | int:
    """Make an export the published one, once a person has looked at it, then publish.
    The export is the candidate a refresh held back when it is the newer file, and
    otherwise the site's data as a manual rebuild left it (`python -m vcindex.export`).
    Refused when the tests fail now, when the export predates the graph, or when the
    gate holds it back and no `reason` says why it is fine. The only manual way to
    put an export on record; `publish` pushes nothing that isn't on record."""
    use_candidate = CANDIDATE.exists() and (
        not SITE_DATA.exists() or CANDIDATE.stat().st_mtime > SITE_DATA.stat().st_mtime)
    src = CANDIDATE if use_candidate else SITE_DATA
    if not src.exists():
        print("no export to accept: run python -m vcindex.export first", file=sys.stderr)
        return 1
    try:
        tests = _tests()
    except (RuntimeError, subprocess.SubprocessError) as e:
        print(f"not accepted: the tests fail now; fix them first\n{str(e)[-1200:]}", file=sys.stderr)
        return 1
    with held("graph", wait=True):
        built = _graph_built_at()
        doc = json.loads(src.read_text())
        why = _older_than_graph(src, doc, built)
        if why:
            print(f"not accepted: {why}", file=sys.stderr)
            return 1
        new = summary(doc)
        hold = gate(_load(STATE).get("published"), new)
        if hold and not reason:
            print(f"not accepted: {hold}. If that is explained (a fixed bug, a new source): "
                  f'python -m vcgraph accept --reason "why"', file=sys.stderr)
            return 1
        if use_candidate:
            CANDIDATE.replace(SITE_DATA)
        sha = _sha256(SITE_DATA)
    state = _load(STATE)
    state["published"] = _record(sha, built, new, accepted=reason or "passed the gate",
                                 **({"gate": hold} if hold else {}))
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True))
    out = f"accepted {json.dumps(new)} ({tests})"
    if _load(PUBLISH).get("pages"):
        try:
            out += f"; {publish(database=database)}"
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(f"{out}; {_why(e)}", file=sys.stderr)
            return 3
    return out


PUBLISH = DATA / "publish.json"  # local, untracked: {"pages": true, "release_days": 7}
RELEASE_TAG = "data-latest"
# Sources whose terms forbid passing their data on (no redistribution, personal use only,
# or permission first): the released database leaves their rows out. The index still
# uses them; only the bulk download omits them.
from .records import NOT_REDISTRIBUTED  # noqa: E402  (kept importable from here)
RELEASE_NOTES = ("The whole graph as one SQLite file (gunzip, then open with sqlite3 or run "
                 "`python3 -m vcgraph.api`), less the sources whose terms forbid redistribution "
                 "(listed in the meta table, key release_omits). Every row keeps its source; see DATA-LICENSE.md. "
                 "It contains Crunchbase's 2015 export (CC BY-NC 4.0), so as a whole it may be "
                 "used for non-commercial purposes only. Replaced weekly.")


def _git(*args: str, cwd: Path = ROOT) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _gh() -> str:
    return shutil.which("gh") or "/opt/homebrew/bin/gh"


class Incomplete(RuntimeError):
    """The site went out, but a later part of the publish (the database release) failed."""


class NotPublished(RuntimeError):
    """Nothing was pushed: the export isn't the recorded one, a run failed, or the
    API couldn't be built and checked."""


# Bump when the redistributable view changes in a way release_copy's own code
# doesn't show (the resolver's open views, a new restricted source): the next
# publish then releases the database again instead of waiting for release_days.
RELEASE_VERSION = 2
# the code that decides what the released database holds
_RELEASE_CODE = ("resolve.py", "records.py", "privacy.py")


def release_code() -> str:
    """A hash of what decides the released database's contents: release_copy itself,
    the resolver that writes the open views, the restricted-source list."""
    h = hashlib.sha256(f"{RELEASE_VERSION}|{','.join(NOT_REDISTRIBUTED)}|".encode())
    h.update(inspect.getsource(release_copy).encode())
    for name in _RELEASE_CODE:
        p = Path(__file__).with_name(name)
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _release_due(state: dict, cfg: dict, forced: bool) -> str | None:
    """Why the database should be released with this publish, or None."""
    if forced:
        return "asked for"
    last = (state.get("db_release") or "")[:10]
    if not last:
        return "never released"
    if state.get("release_code") != release_code():
        return "the release code changed"
    if (dt.date.today() - dt.date.fromisoformat(last)).days >= cfg.get("release_days", 7):
        return "due"
    return None


def published_matches(state: dict, data: bytes, graph_built_at: str | None) -> str | None:
    """Why the site's data isn't the export the state records as published, or None.
    Only `_export` and `accept` put an export in place, and both record its checksum
    and the graph it came from; data matching no record (a hand edit, a half-written
    file, a manual export nobody accepted) or a graph rebuilt since must not go out."""
    rec = state.get("published") or {}
    if not rec:
        return "no export is recorded as published"
    if not rec.get("sha256"):
        return "the published record has no checksum: record the export with python -m vcgraph accept"
    if hashlib.sha256(data).hexdigest() != rec["sha256"]:
        return ("site/data/vcindex.json is not the export recorded as published; "
                "after a manual rebuild, python -m vcgraph accept")
    if rec.get("graph_built_at") != graph_built_at:
        return (f"the graph was rebuilt ({graph_built_at}) after the published export was recorded "
                f"(from the graph of {rec.get('graph_built_at')})")
    return None


def _blocked(run: "Run | None", state: dict) -> str | None:
    """Why nothing may be published after the last refresh, or None. In a run: it was
    held back or a core step failed. By hand: the last run was so, and no export
    has been accepted since it finished."""
    if run is not None:
        if run.held:
            return f"this run was held back: {run.held}"
        bad = [s["step"] for s in run.steps if not s["ok"] and s["step"] in CORE_STEPS]
        return f"this run failed: {', '.join(bad)}" if bad else None
    last = _load(STATUS)
    bad = [s for s in last.get("failed") or [] if s in CORE_STEPS]
    if not (last.get("held") or bad):
        return None
    if (state.get("published") or {}).get("at", "") >= (last.get("finished") or ""):
        return None  # accepted since
    what = f"held back ({last['held']})" if last.get("held") else f"failed ({', '.join(bad)})"
    return (f"the last refresh, finished {last.get('finished')}, was {what}; "
            f"look at it, then python -m vcgraph accept")


def _why(e: BaseException) -> str:
    if isinstance(e, subprocess.CalledProcessError):
        tail = (e.stderr or e.stdout or "").strip()[-300:]
        return f"{' '.join(map(str, e.cmd[:3]))} ... failed ({e.returncode}){': ' + tail if tail else ''}"
    return str(e) if isinstance(e, (NotPublished, Incomplete)) else f"{type(e).__name__}: {e}"


def publish(run: "Run | None" = None, database: bool = False) -> str:
    """Push the published export to the gh-pages branch of `origin` (GitHub Pages
    serves it) and, when due, the database to the data-latest release. Off unless
    data/publish.json says {"pages": true}. One publish at a time. Pushes only
    index.html, data/vcindex.json and api/v1, and only after checking that the
    export is the recorded one (checksum and graph), that no refresh since failed or
    was held back, and that the API built from that graph is complete. Otherwise it
    raises NotPublished and pushes nothing. Due: every release_days, when the release
    code changed (release_code), or with `database`."""
    cfg = _load(PUBLISH)
    if not cfg.get("pages"):
        return 'publishing is off: data/publish.json lacks "pages": true'
    with held("publish", wait=True):
        return _publish(cfg, run, database)


def _publish(cfg: dict, run: "Run | None", database: bool) -> str:
    from . import staticapi
    state = run.state if run else _load(STATE)
    why = _blocked(run, state)
    if why:
        raise NotPublished(f"not published: {why}")
    rec = state.get("published") or {}
    with tempfile.TemporaryDirectory(dir=DATA, prefix=".publish-") as t:
        t = Path(t)
        pages = t / "pages"
        (pages / "data").mkdir(parents=True)
        # the exact files that go out, then checked: nothing written after this matters
        with held("graph", wait=True):
            if not SITE_DATA.exists():
                raise NotPublished("not published: there is no site/data/vcindex.json")
            shutil.copyfile(SITE_DATA, pages / "data" / "vcindex.json")
            shutil.copyfile(ROOT / "site" / "index.html", pages / "index.html")
        why = published_matches(state, (pages / "data" / "vcindex.json").read_bytes(), _graph_built_at())
        if why:
            raise NotPublished(f"not published: {why}")
        rel = t / "release.sqlite"
        release_copy(rel)
        if _graph_built_at(rel) != rec.get("graph_built_at"):
            raise NotPublished("not published: the graph was rebuilt while publishing")
        try:  # built from that copy, then checked whole (staticapi.validate)
            api = staticapi.build(out=pages / "api", src=rel, index=pages / "data" / "vcindex.json")
        except Exception as e:  # noqa: BLE001 - any failure: push nothing
            raise NotPublished(f"not published: the API could not be built ({_why(e)}); "
                               f"nothing was pushed") from e
        notes = [f"API: {api['firms']} firms, {api['companies']} companies"]
        (pages / ".nojekyll").touch()
        remote = _git("remote", "get-url", "origin")
        who = ("-c", f"user.name={_git('config', 'user.name')}", "-c", f"user.email={_git('config', 'user.email')}")
        cred = ("-c", "credential.helper=", "-c", f"credential.helper=!{_gh()} auth git-credential")
        _git("init", "-q", "-b", "gh-pages", cwd=pages)
        _git("add", "-A", "--", "index.html", ".nojekyll", "data/vcindex.json", "api/v1", cwd=pages)
        _git(*who, "commit", "-q", "-m", f"Site build {_now()}", cwd=pages)
        # one commit, replaced each night: old builds don't pile up in the repository
        _git(*cred, "push", "-q", "--force", remote, "gh-pages", cwd=pages)
        notes.insert(0, "site pushed to gh-pages")
        with contextlib.suppress(OSError):  # the local copy of the API: what went out
            staticapi.install(pages / "api", staticapi.OUT)
        due = _release_due(state, cfg, database)
        if due:
            try:
                notes.append(_release_db(rel))
            except Exception as e:  # noqa: BLE001 - the site is out; say what didn't go
                raise Incomplete(f"{'; '.join(notes)}; the database was not released: {_why(e)}") from e
            state["db_release"], state["release_code"] = _now(), release_code()
            if run:
                run.save()
            else:
                disk = _load(STATE)
                disk.update(db_release=state["db_release"], release_code=state["release_code"])
                STATE.write_text(json.dumps(disk, indent=1, sort_keys=True))
    return "; ".join(notes)


def release_copy(dest: Path, src: Path | None = None) -> None:
    """A copy of the graph without the sources that may not be redistributed:
    their rows go, and so do the values they alone supplied. The resolver keeps the
    redistributable view of each firm, company and status beside the full one
    (firm_open, company_open, status_open; release_drop for entities only those
    sources know); this applies it and removes the helper tables."""
    with held("graph", wait=True):
        shutil.copyfile(src or DATA / "vcgraph.sqlite", dest)
    db = sqlite3.connect(dest)
    have = {n for n, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    q = ",".join("?" * len(NOT_REDISTRIBUTED))
    # companies whose status may rest on a left-out source, found before those rows go
    restate = [r[0] for r in db.execute(f"SELECT DISTINCT company_id FROM outcome WHERE source IN ({q})",
                                        NOT_REDISTRIBUTED)]
    for t in ("investment", "outcome", "firm_ref", "company_ref", "fund", "company_status", "source"):
        db.execute(f"DELETE FROM {t} WHERE {'id' if t == 'source' else 'source'} IN ({q})", NOT_REDISTRIBUTED)
    if "release_drop" in have:  # firms and companies known only from left-out sources
        for kind, table, col, refs in (
                ("f", "firm", "firm_id", ("investment", "firm_ref", "fund")),
                ("c", "company", "company_id", ("investment", "company_ref", "outcome", "company_status"))):
            ids = "SELECT id FROM release_drop WHERE kind = ?"
            for t in refs:
                db.execute(f"DELETE FROM {t} WHERE {col} IN ({ids})", (kind,))
            db.execute(f"DELETE FROM {table} WHERE id IN ({ids})", (kind,))
    for table in ("firm", "company"):  # values coalesced from the remaining sources only
        if f"{table}_open" in have:
            cols = ",".join(c[1] for c in db.execute(f"PRAGMA table_info({table})"))
            db.execute(f"INSERT OR REPLACE INTO {table} ({cols}) SELECT {cols} FROM {table}_open "
                       f"WHERE id IN (SELECT id FROM {table})")
    if "status_open" in have:
        db.execute("DELETE FROM company_status WHERE company_id IN "
                   "(SELECT company_id FROM status_open WHERE status IS NULL)")
        cols = ",".join(c[1] for c in db.execute("PRAGMA table_info(company_status)"))
        db.execute(f"INSERT OR REPLACE INTO company_status ({cols}) SELECT {cols} FROM status_open "
                   "WHERE status IS NOT NULL AND company_id IN (SELECT id FROM company)")
    else:  # a graph built before status_open: pick each such status again from what remains
        from .resolve import resolve_status
        rows, gone_status = [], []
        for i in range(0, len(restate), 900):
            part = restate[i:i + 900]
            outs: dict[str, list[dict]] = defaultdict(list)
            for cid, src_, status, basis, as_of, date in db.execute(
                    f"SELECT company_id, source, status, basis, as_of, date FROM outcome "
                    f"WHERE company_id IN ({','.join('?' * len(part))})", part):
                outs[cid].append({"source": src_, "status": status, "basis": basis, "as_of": as_of or "",
                                  "date": date})
            gone_status += [cid for cid in part if cid not in outs]
            for cid, o in outs.items():
                best = resolve_status(o)
                if best is None:  # nothing recent enough to say
                    rows.append((cid, None, None, None, None, None, None))
                    continue
                rep = resolve_status([x for x in o if x["basis"] == "reported"])
                rows.append((cid, best["status"], best["basis"], best["as_of"], best.get("date"),
                             best["source"], rep["status"] if rep else None))
        db.executemany("DELETE FROM company_status WHERE company_id = ?", [(c,) for c in gone_status])
        db.executemany("INSERT OR REPLACE INTO company_status VALUES (?,?,?,?,?,?,?)", rows)
    # entities nothing redistributable mentions any more (NOT EXISTS: fund.firm_id is often NULL,
    # which would make NOT IN match nothing)
    db.execute("DELETE FROM company WHERE NOT EXISTS (SELECT 1 FROM company_ref r WHERE r.company_id = company.id) "
               "AND NOT EXISTS (SELECT 1 FROM investment i WHERE i.company_id = company.id) "
               "AND NOT EXISTS (SELECT 1 FROM outcome o WHERE o.company_id = company.id)")
    db.execute("DELETE FROM firm WHERE NOT EXISTS (SELECT 1 FROM firm_ref r WHERE r.firm_id = firm.id) "
               "AND NOT EXISTS (SELECT 1 FROM investment i WHERE i.firm_id = firm.id) "
               "AND NOT EXISTS (SELECT 1 FROM fund u WHERE u.firm_id = firm.id)")
    db.execute("DELETE FROM company_status WHERE company_id NOT IN (SELECT id FROM company)")
    gone = set(NOT_REDISTRIBUTED)
    for t in ("firm", "company"):
        rows = [(",".join(x for x in (v or "").split(",") if x not in gone), k)
                for k, v in db.execute(f"SELECT id, sources FROM {t}") if gone & set((v or "").split(","))]
        db.executemany(f"UPDATE {t} SET sources = ? WHERE id = ?", rows)
    for t in ("firm_open", "company_open", "status_open", "release_drop"):
        db.execute(f"DROP TABLE IF EXISTS {t}")
    db.execute("INSERT OR REPLACE INTO meta VALUES ('release_omits', ?)", (",".join(NOT_REDISTRIBUTED),))
    db.commit()
    db.execute("VACUUM")
    db.close()


def _release_db(plain: Path) -> str:
    """Upload a release copy (release_copy) to the data-latest release, gzipped."""
    gz, part = DATA / "vcgraph.sqlite.gz", DATA / "vcgraph.sqlite.gz.part"
    with open(plain, "rb") as src, gzip.open(part, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    part.replace(gz)
    gh = _gh()
    try:
        if subprocess.run([gh, "release", "view", RELEASE_TAG], cwd=ROOT, capture_output=True).returncode:
            subprocess.run([gh, "release", "create", RELEASE_TAG, "--title", "Graph database (latest)",
                            "--notes", RELEASE_NOTES, "--latest"], cwd=ROOT, check=True, capture_output=True)
        subprocess.run([gh, "release", "upload", RELEASE_TAG, str(gz), "--clobber"],
                       cwd=ROOT, check=True, capture_output=True)
        return f"database released ({gz.stat().st_size / 1e6:.0f} MB)"
    finally:
        gz.unlink(missing_ok=True)


def status() -> str:
    s, a, st = _load(STATUS), _load(ARCHIVE_STATUS), _load(STATE)
    lines = []
    if s:
        lines.append(f"last refresh {s['started']} to {s['finished']}: "
                     f"{'held back (' + s['held'] + ')' if s.get('held') else 'published'}"
                     f"{'; failed: ' + ', '.join(s['failed']) if s.get('failed') else ''}"
                     f"{'; kept last good data for: ' + ', '.join(s['kept_last_good']) if s.get('kept_last_good') else ''}")
    else:
        lines.append("no refresh has run yet")
    if st.get("published"):
        lines.append(f"published export: {json.dumps(st['published'])}")
    if a:
        lines.append(f"archive worker: {json.dumps(a)}")
    for k, v in sorted((st.get("fetched") or {}).items()):
        lines.append(f"  {k:22} fetched {v}  records {st.get('counts', {}).get(k, '?')}")
    return "\n".join(lines)
