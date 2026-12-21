"""CLI: python -m vcgraph {sources|fetch|parse|resolve|all} [source ...]
       python -m vcgraph {refresh|archives|schedule|unschedule|status|accept|publish}   (see vcgraph/pipeline.py)
       python -m vcgraph accept [--reason "why"] [--database]
       python -m vcgraph publish [--database]"""

from __future__ import annotations

import argparse
import sys
import time

from .connectors import all_connectors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="vcgraph")
    ap.add_argument("command", choices=["sources", "fetch", "parse", "resolve", "all",
                                        "refresh", "archives", "schedule", "unschedule", "status", "accept", "publish"])
    ap.add_argument("only", nargs="*", help="limit to these sources")
    ap.add_argument("--refresh", action="store_true", help="re-download raw data")
    ap.add_argument("--database", action="store_true",
                    help="publish/accept: release the database now, not only when due")
    ap.add_argument("--reason", help="accept: why an export the gate holds back is fine to publish")
    args = ap.parse_args(argv)

    if args.command in ("refresh", "archives", "schedule", "unschedule", "status", "accept", "publish"):
        from . import pipeline
        kw = {"publish": {"database": args.database},
              "accept": {"reason": args.reason, "database": args.database}}.get(args.command, {})
        try:
            out = getattr(pipeline, args.command)(**kw)
        except Exception as e:  # noqa: BLE001 - say what went wrong, without a traceback
            if args.command not in ("publish", "accept"):
                raise
            print(pipeline._why(e), file=sys.stderr)
            return 3
        if isinstance(out, str):
            print(out)
            return 0
        return out

    from .locks import Busy, held
    conns = all_connectors()
    # Derived sources (ORDER > 50) read other sources' staging, so they go last.
    chosen = {k: v for k, v in sorted(conns.items(), key=lambda kv: (getattr(kv[1], "ORDER", 50), kv[0]))
              if not args.only or k in args.only}
    unknown = set(args.only) - set(conns)
    if unknown:
        print(f"unknown sources: {sorted(unknown)}; have {sorted(conns)}", file=sys.stderr)
        return 2

    if args.command == "sources":
        for k, m in sorted(conns.items()):
            print(f"{k:22} {m.META['name']}  [{m.META['license']}]")
        return 0
    if args.command in ("fetch", "all"):
        for k, m in chosen.items():
            t = time.time()
            print(f"fetch {k} ...", flush=True)
            try:
                with held(f"fetch-{k}"):
                    m.fetch(refresh=args.refresh)
            except Busy as e:
                print(f"  skipped: {e}", file=sys.stderr)
                continue
            print(f"  done in {time.time() - t:.0f}s", flush=True)
    if args.command in ("parse", "all"):
        for k, m in chosen.items():
            t = time.time()
            print(f"parse {k} ...", flush=True)
            with held(f"stage-{k}", wait=True):
                counts = m.parse()
            print(f"  {counts} in {time.time() - t:.0f}s", flush=True)
    if args.command in ("resolve", "all"):
        from .resolve import build
        with held("graph", wait=True):
            print(build())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
