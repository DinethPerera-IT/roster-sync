"""Write a week of roster shifts to an iCloud calendar over CalDAV.

Reads a roster JSON (the parser's output, or an approved proposal), validates it, then for
every date in the roster:
  shift     -> create the event, or update it if the content changed, or leave it alone
  no shift  -> delete that date's event if one exists (a revised roster changed it to OFF)
Event UIDs are deterministic (roster-YYYYMMDD@dinashomelab), so re-running is safe, and only
those UIDs are ever touched.

  --dry-run   connect and read the calendar, print the plan, write nothing
  --offline   don't connect at all (no credentials needed); assume the calendar is empty

Exit codes: 0 OK, 2 bad input or validation failure, 4 config/calendar/network error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import events
from .config import DEFAULT_ENV, ConfigError, Settings
from .events import ValidationError

EXIT_INPUT = 2
EXIT_CALENDAR = 4

DEFAULT_URL = "https://caldav.icloud.com/"


# --------------------------------------------------------------------------- config


@dataclass
class Config:
    url: str
    username: str
    password: str
    calendar_name: str

    def __repr__(self) -> str:  # never let the password reach a log or traceback
        return f"Config(url={self.url!r}, username={self.username!r}, calendar_name={self.calendar_name!r})"


def load_config(env_path: Path | None = None, settings: Settings | None = None) -> Config:
    s = settings or Settings.load(env_path)
    s.require("ICLOUD_USERNAME", "ICLOUD_APP_PASSWORD")
    return Config(
        url=s.get("CALDAV_URL", DEFAULT_URL),
        username=s.get("ICLOUD_USERNAME"),
        password=s.get("ICLOUD_APP_PASSWORD"),
        calendar_name=s.get("CALDAV_CALENDAR", events.TITLE),
    )


# --------------------------------------------------------------------------- calendars


@dataclass
class Existing:
    fields: dict | None  # None = unreadable, always rewrite
    sequence: int
    handle: object = None


class OfflineCalendar:
    """Stands in for the real calendar in --offline mode: always empty, never writes."""

    name = events.TITLE
    exists = True

    def get(self, uid):
        return None


class CalDAVCalendar:
    def __init__(self, cfg: Config, create: bool = False, dry_run: bool = True):
        import caldav
        from caldav.lib.error import DAVError, NotFoundError

        self._NotFound = NotFoundError
        self.name = cfg.calendar_name
        try:
            client = caldav.DAVClient(url=cfg.url, username=cfg.username, password=cfg.password, timeout=30)
            principal = client.principal()
        except DAVError as e:
            raise ConfigError(f"can't log in to {cfg.url} as {cfg.username}: {type(e).__name__}") from None
        try:
            self.cal = principal.calendar(name=cfg.calendar_name)
            self.exists = True
        except NotFoundError:
            self.cal, self.exists = None, False
        if not self.exists:
            if not create:
                names = ", ".join(repr(c.get_display_name()) for c in principal.calendars())
                raise ConfigError(f"no calendar named {cfg.calendar_name!r} (found: {names}); "
                                  "create it in the Calendar app or pass --create-calendar")
            if not dry_run:
                self.cal = principal.make_calendar(name=cfg.calendar_name)
                self.exists = True

    def get(self, uid: str) -> Existing | None:
        if self.cal is None:
            return None
        try:
            obj = self.cal.get_event_by_uid(uid)
        except self._NotFound:
            return None
        fields, seq = events.fields_from_ics(obj.data)
        return Existing(fields, seq, obj)

    def create(self, ics: str):
        self.cal.add_event(ics, no_overwrite=True, increase_seqno=False)

    def update(self, existing: Existing, ics: str):
        existing.handle.data = ics
        existing.handle.save(increase_seqno=False)

    def delete(self, existing: Existing):
        existing.handle.delete()


# --------------------------------------------------------------------------- plan + apply


@dataclass
class Action:
    kind: str  # create | update | unchanged | delete | none
    day: dict
    uid: str
    summary: str | None = None
    ics: str | None = None
    existing: Existing | None = None


def plan(roster: dict, calendar) -> list[Action]:
    actions = []
    for day in roster["days"]:
        uid = events.uid_for(day["date"])
        existing = calendar.get(uid)
        if day["start"] is None:
            actions.append(Action("delete" if existing else "none", day, uid, existing=existing))
            continue
        want = events.event_fields(day, roster)
        if existing is None:
            kind, seq = "create", 0
        elif existing.fields and events.comparable(existing.fields) == events.comparable(want):
            kind, seq = "unchanged", existing.sequence
        else:
            kind, seq = "update", existing.sequence + 1
        ics = events.build_ics(day, roster, sequence=seq) if kind != "unchanged" else None
        actions.append(Action(kind, day, uid, want["summary"], ics, existing))
    return actions


class ApplyError(Exception):
    """A write failed part-way; *done* lists what was already written."""

    def __init__(self, done: list[Action], failed: Action, cause: Exception):
        self.done, self.failed, self.cause = done, failed, cause
        super().__init__(f"{failed.kind} {failed.uid} failed: {type(cause).__name__}: {str(cause)[:200]}")


def apply(actions: list[Action], calendar) -> list[Action]:
    """Carry out the plan. Returns the actions done; raises ApplyError with partial progress."""
    done = []
    for a in actions:
        try:
            if a.kind == "create":
                calendar.create(a.ics)
            elif a.kind == "update":
                calendar.update(a.existing, a.ics)
            elif a.kind == "delete":
                calendar.delete(a.existing)
            else:
                continue
        except Exception as e:
            raise ApplyError(done, a, e) from e
        done.append(a)
    return done


def render(actions: list[Action], roster: dict, calendar, mode: str) -> str:
    first, last = date.fromisoformat(roster["week_start"]), date.fromisoformat(roster["week_end"])
    header = {
        "offline": "DRY RUN (offline: iCloud not contacted, assuming the calendar is empty). Nothing was written.",
        "dry-run": "DRY RUN (read the calendar, wrote nothing).",
        "apply": "APPLIED.",
    }[mode]
    out = [f"roster-sync calendar: {header}",
           f"Calendar: {calendar.name!r}{'' if calendar.exists else ' (does not exist yet; would be created)'}",
           f"Week:     {first:%a %d %b} to {last:%a %d %b %Y}   source: {roster['source']}"
           + ("   ⚠ LLM-extracted" if roster["source"] == "llm" else ""),
           ""]
    verbs = {"create": "CREATE", "update": "UPDATE", "unchanged": "same", "delete": "DELETE", "none": "-"}
    for a in actions:
        d = date.fromisoformat(a.day["date"])
        when = f"{a.day['start']}–{a.day['end']}" if a.day["start"] else "OFF"
        what = a.summary or ("(remove existing event)" if a.kind == "delete" else "(no event)")
        note = f"  [{a.day['note']}]" if a.day.get("note") else ""
        out.append(f"  {d:%a %d %b}  {verbs[a.kind]:<7} {when:<12} {what}{note}")
    counts = {k: sum(a.kind == k for a in actions) for k in ("create", "update", "unchanged", "delete")}
    out += ["", "  " + ", ".join(f"{n} {k}" for k, n in counts.items()),
            "  UIDs: " + ", ".join(sorted({a.uid for a in actions if a.kind != 'none'})) if any(
                a.kind != "none" for a in actions) else "  UIDs: none"]
    return "\n".join(out)


# --------------------------------------------------------------------------- CLI


def read_roster(path: str) -> dict:
    text = sys.stdin.read() if path == "-" else Path(path).read_text()
    return json.loads(text)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="roster-sync calendar", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("roster", help="roster JSON file, or - for stdin (e.g. piped from roster-sync-parse)")
    ap.add_argument("--dry-run", action="store_true", help="read the calendar and print the plan; write nothing")
    ap.add_argument("--offline", action="store_true", help="don't contact iCloud; implies --dry-run")
    ap.add_argument("--show-ics", action="store_true", help="also print the iCalendar data for each create/update")
    ap.add_argument("--create-calendar", action="store_true", help="create the calendar if it doesn't exist")
    ap.add_argument("--allow-any-date", action="store_true",
                    help=f"skip the {events.PAST_DAYS}-days-back / {events.FUTURE_DAYS}-days-ahead date check")
    ap.add_argument("--env", type=Path, default=Path(os.environ.get("ROSTER_SYNC_ENV", DEFAULT_ENV)),
                    help="env file with iCloud credentials (default: repo .env)")
    args = ap.parse_args(argv)
    mode = "offline" if args.offline else "dry-run" if args.dry_run else "apply"

    try:
        roster = events.validate(read_roster(args.roster), any_date=args.allow_any_date)
    except (OSError, json.JSONDecodeError) as e:
        print(f"roster-sync calendar: can't read roster: {e}", file=sys.stderr)
        return EXIT_INPUT
    except ValidationError as e:
        print(f"roster-sync calendar: roster rejected: {e}", file=sys.stderr)
        return EXIT_INPUT

    try:
        calendar = OfflineCalendar() if mode == "offline" else CalDAVCalendar(
            load_config(args.env), create=args.create_calendar, dry_run=mode != "apply")
        actions = plan(roster, calendar)
        if mode == "apply":
            apply(actions, calendar)
    except ConfigError as e:
        print(f"roster-sync calendar: {e}", file=sys.stderr)
        return EXIT_CALENDAR
    except ApplyError as e:
        written = ", ".join(f"{a.kind} {a.day['date']}" for a in e.done) or "nothing"
        print(f"roster-sync calendar: {e}. Already written: {written}. Re-run to finish (it's idempotent).",
              file=sys.stderr)
        return EXIT_CALENDAR
    except Exception as e:  # network/CalDAV errors: report the type, never the request (it has auth headers)
        print(f"roster-sync calendar: calendar error: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        return EXIT_CALENDAR

    print(render(actions, roster, calendar, mode))
    if args.show_ics:
        for a in actions:
            if a.ics:
                print(f"\n----- {a.kind.upper()} {a.uid} -----\n{a.ics.strip()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
