"""roster-sync: one command for every step.

  roster-sync parse FILE.eml            parse a roster email, print JSON
  roster-sync calendar ROSTER.json      write a roster to the calendar (--dry-run / --offline)
  roster-sync fetch                     check the mailbox for new rosters and propose them
  roster-sync apply                     apply approvals written by Hermes
  roster-sync approve WEEK [--llm]      approve a proposal from the shell (no Hermes needed) and apply it
  roster-sync status                    show proposals, approvals and results
  roster-sync check-auth                show how recent mailbox messages pass the sender check
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from . import apply, caldav_writer, exchange, fetch, parser
from .config import ConfigError, Settings


def status(s: Settings) -> int:
    ex = s.exchange_dir
    for folder in ("proposals", "llm-proposals", "approvals", "needs-llm", "results"):
        files = sorted((ex / folder).glob("*.json")) if (ex / folder).is_dir() else []
        print(f"{folder}/" + ("" if files else "  (empty)"))
        for f in files[-8:]:
            data = exchange.read_json(f) or {}
            info = data.get("status") or data.get("id") or data.get("error") or data.get("proposal") or ""
            print(f"  {f.name:<32} {str(info)[:70]}")
    return 0


def approve(s: Settings, week: str, llm: bool) -> int:
    """Standalone approval: same record Hermes writes, then apply straight away."""
    if not exchange.WEEK_FILE.match(f"{week}.json"):
        print("roster-sync approve: WEEK must be yyyy-mm-dd (the first day of the roster)", file=sys.stderr)
        return 2
    ref = f"{'llm-proposals' if llm else 'proposals'}/{week}.json"
    path = s.exchange_dir / ref
    if not path.exists():
        print(f"roster-sync approve: no proposal at {ref}", file=sys.stderr)
        return 2
    exchange.write_json(s.exchange_dir / "approvals" / f"{week}.json", {
        "proposal": ref, "sha256": exchange.sha256(path.read_bytes()),
        "approved_at": exchange.now_iso(), "approved_by": f"shell ({getpass.getuser()})"})
    return apply.run(s)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "parse":
        return parser.main(argv[1:])
    if argv and argv[0] == "calendar":
        return caldav_writer.main(argv[1:])

    ap = argparse.ArgumentParser(prog="roster-sync", description=__doc__.split("\n\n")[0],
                                 epilog=__doc__.split("\n\n", 1)[1], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", type=Path, help="env file (default: repo .env)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("parse", help="parse a roster email (see: roster-sync parse -h)")
    sub.add_parser("calendar", help="write a roster JSON to the calendar (see: roster-sync calendar -h)")
    f = sub.add_parser("fetch", help="check the mailbox for new rosters")
    f.add_argument("--since-days", type=int, default=21)
    f.add_argument("--dry-run", action="store_true", help="print the emails it would send; remember nothing")
    f.add_argument("-v", "--verbose", action="store_true")
    sub.add_parser("apply", help="apply approvals from Hermes")
    a = sub.add_parser("approve", help="approve a proposal from the shell and apply it")
    a.add_argument("week", help="first day of the roster week, yyyy-mm-dd")
    a.add_argument("--llm", action="store_true", help="approve the LLM-extracted proposal for that week")
    sub.add_parser("status", help="show the exchange folder")
    c = sub.add_parser("check-auth", help="show the sender-check verdict for recent messages")
    c.add_argument("--limit", type=int, default=15)
    c.add_argument("--headers-out", type=Path, help="save the auth headers as JSON (chmod 600)")
    args = ap.parse_args(argv)

    try:
        s = Settings.load(args.env)
        if args.cmd == "fetch":
            return fetch.run(s, args.since_days, args.dry_run, args.verbose)
        if args.cmd == "apply":
            return apply.run(s)
        if args.cmd == "approve":
            return approve(s, args.week, args.llm)
        if args.cmd == "status":
            return status(s)
        if args.cmd == "check-auth":
            return fetch.check_auth(s, args.limit, args.headers_out)
    except ConfigError as e:
        print(f"roster-sync {args.cmd}: {e}", file=sys.stderr)
        return caldav_writer.EXIT_CALENDAR
    return 2


if __name__ == "__main__":
    sys.exit(main())
