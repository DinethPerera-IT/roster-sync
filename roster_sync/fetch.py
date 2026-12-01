"""Find new roster emails in the Hermes mailbox, parse them, and propose the shifts to me.

Runs on the host (systemd timer). For each new message whose subject mentions "roster":
  1. sender check (mailauth): only the roster sender, or me forwarding, with DMARC/ARC pass
  2. deterministic parse (parser); on failure, save the table grid to exchange/needs-llm/ and
     email me so I can ask Hermes to read it
  3. validate, dry-run against the calendar (if iCloud is configured) to show what would change
  4. write exchange/proposals/<week_start>.json and email me the table; I reply YES to Hermes

The mailbox is opened read-only and messages are fetched with BODY.PEEK, so nothing is marked
read or moved and the Hermes gateway's own polling is unaffected. Processed messages are
remembered in state/seen.json by UIDVALIDITY:UID.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import json
import re
import ssl
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import events, exchange, parser
from .config import ConfigError, Settings
from .mailauth import check_sender
from .notify import TAG, Mailer, failure_message, proposal_message

ROSTER_SUBJECT = re.compile(r"\broster\b", re.IGNORECASE)
REPLY_PREFIX = re.compile(r"^\s*(?:(?:re|fw|fwd)\s*:\s*)+", re.IGNORECASE)  # so a manual forward and an
                                                                             # auto-forward give identical events
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MAX_GRID_ROWS = 80
MAX_CELL = 200


@dataclass
class Outcome:
    status: str  # proposed | duplicate | needs-llm | skipped | ignored
    detail: str
    week: str | None = None  # SMTP/IMAP errors aren't outcomes: they raise, and the message is retried next run


def _grid(raw: bytes) -> list[list[list[str]]]:
    """All tables in all HTML parts, trimmed: what Hermes reads in the LLM fallback."""
    grids = []
    for html in parser.html_parts(raw):
        for table in parser.tables_from_html(html):
            rows = [[c[:MAX_CELL] for c in row] for row in table[:MAX_GRID_ROWS] if any(row)]
            if rows:
                grids.append(rows)
    return grids


def _not_a_roster(err: Exception) -> bool:
    msg = str(err)
    return isinstance(err, parser.InputError) or "no <table>" in msg or "'DATE'" in msg


def process(raw: bytes, s: Settings, ex: Path, mailer, planner=None, today: date | None = None) -> Outcome:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    subject = " ".join(str(msg.get("Subject", "")).split())
    if TAG in subject:
        return Outcome("ignored", "a reply in a roster-sync thread (handled by Hermes)")
    if not ROSTER_SUBJECT.search(subject):
        return Outcome("ignored", "subject doesn't mention a roster")

    verdict = check_sender(msg, s.roster_senders, s.allowed_users, s.authserv_id, s.arc_sealer)
    if not verdict.ok:
        return Outcome("skipped", f"sender check failed: {verdict.reason}")

    try:
        roster = parser.parse_email(raw, s.roster_name).to_dict()
    except (parser.InputError, parser.RosterError) as e:
        if verdict.kind == "forwarded" and _not_a_roster(e):
            return Outcome("ignored", f"email from {verdict.sender} has no roster table ({e})")
        key = f"{datetime.now():%Y%m%d-%H%M%S}-{exchange.sha256(raw)[:8]}"
        meta = {"key": key, "created": exchange.now_iso(), "subject": subject, "from": verdict.sender,
                "message_id": str(msg.get("Message-ID", "")), "date": str(msg.get("Date", "")),
                "sender_check": f"{verdict.kind}: {verdict.reason}", "error": str(e), "name": s.roster_name,
                "timezone": parser.TIMEZONE, "tables": _grid(raw)}
        exchange.write_json(ex / "needs-llm" / f"{key}.json", meta)
        mailer.send(*failure_message(meta))
        return Outcome("needs-llm", str(e))

    roster["subject"] = REPLY_PREFIX.sub("", subject)
    warnings = roster.pop("warnings", [])
    try:
        roster = events.validate(roster, today=today)
    except events.ValidationError as e:
        return Outcome("skipped", f"roster rejected: {e}")
    week, rhash = roster["week_start"], exchange.roster_hash(roster)

    previous = exchange.read_json(ex / "proposals" / f"{week}.json")
    same_as_before = previous and previous.get("roster_hash") == rhash
    if same_as_before and verdict.kind != "forwarded":
        state = "already in the calendar" if exchange.applied_ok(ex, week, rhash) else "already proposed"
        return Outcome("duplicate", f"same roster as before ({state})", week)

    plan, plan_error = None, None
    if planner:
        try:
            plan = planner(roster)
        except Exception as e:  # calendar trouble shouldn't block the proposal
            plan_error = f"{type(e).__name__}: {str(e)[:150]}"

    proposal = {
        "id": f"{week}-{rhash[:8]}",
        "created": exchange.now_iso(),
        "roster_hash": rhash,
        "revision_of": previous["id"] if previous and not same_as_before else None,
        "email": {"subject": subject, "from": verdict.sender, "message_id": str(msg.get("Message-ID", "")),
                  "date": str(msg.get("Date", "")), "sender_check": f"{verdict.kind}: {verdict.reason}"},
        "calendar": s.get("CALDAV_CALENDAR", events.TITLE),
        "plan": plan,
        "plan_error": plan_error,
        "warnings": warnings,
        "roster": roster,
    }
    exchange.write_json(ex / "proposals" / f"{week}.json", proposal)
    subj, text, html_body = proposal_message(proposal)
    if proposal["revision_of"]:
        subj = subj.replace(f"{TAG} Roster", f"{TAG} UPDATED roster", 1)
    mailer.send(subj, text, html_body)
    return Outcome("proposed", f"{sum(1 for d in roster['days'] if d['start'])} shifts", week)


def calendar_planner(s: Settings):
    """A function roster -> [{date, action}] that dry-runs against iCloud (read-only)."""
    from . import caldav_writer
    cal = None

    def plan(roster):
        nonlocal cal
        cal = cal or caldav_writer.CalDAVCalendar(caldav_writer.load_config(settings=s), dry_run=True)
        return [{"date": a.day["date"], "action": a.kind} for a in caldav_writer.plan(roster, cal)]
    return plan


# --------------------------------------------------------------------------- IMAP


def _connect(s: Settings) -> imaplib.IMAP4_SSL:
    s.require("MAILBOX_ADDRESS", "MAILBOX_APP_PASSWORD")
    imap = imaplib.IMAP4_SSL(s.get("IMAP_HOST", "imap.gmail.com"), int(s.get("IMAP_PORT", "993")),
                             ssl_context=ssl.create_default_context(), timeout=30)
    imap.login(s.get("MAILBOX_ADDRESS"), s.get("MAILBOX_APP_PASSWORD"))
    status, _ = imap.select("INBOX", readonly=True)
    if status != "OK":
        raise ConfigError("can't open INBOX")
    return imap


def _search_since(imap, days: int) -> list[bytes]:
    since = date.today() - timedelta(days=days)
    status, data = imap.uid("SEARCH", None, "SINCE", f"{since.day}-{MONTHS[since.month - 1]}-{since.year}")
    return data[0].split() if status == "OK" and data and data[0] else []


def _fetch(imap, uid: bytes, what: str) -> bytes | None:
    status, data = imap.uid("FETCH", uid, f"({what})")
    if status != "OK":
        return None
    return next((part[1] for part in data if isinstance(part, tuple) and len(part) > 1), None)


def run(s: Settings, since_days: int = 21, dry_run: bool = False, verbose: bool = False) -> int:
    ex, state_file = s.exchange_dir, s.state_dir / "seen.json"
    exchange.ensure(ex)
    seen = exchange.read_json(state_file) or {}
    mailer = _DryMailer() if dry_run else Mailer(s)
    planner = calendar_planner(s) if s.has_icloud else None
    today = datetime.now(ZoneInfo(parser.TIMEZONE)).date()

    imap = _connect(s)
    try:
        validity = (imap.response("UIDVALIDITY")[1] or [b"0"])[0].decode()
        for uid in _search_since(imap, since_days):
            key = f"{validity}:{uid.decode()}"
            if key in seen:
                continue
            headers = _fetch(imap, uid, "BODY.PEEK[HEADER.FIELDS (SUBJECT)]") or b""
            subject = email.message_from_bytes(headers, policy=email.policy.default).get("Subject", "")
            if TAG in str(subject) or not ROSTER_SUBJECT.search(str(subject)):
                outcome = Outcome("ignored", "not a roster email")
            else:
                raw = _fetch(imap, uid, "BODY.PEEK[]")
                if raw is None:
                    print(f"roster-sync fetch: couldn't fetch UID {uid.decode()}, will retry", file=sys.stderr)
                    continue
                outcome = process(raw, s, ex, mailer, planner, today)
            if outcome.status != "ignored" or verbose:
                print(f"roster-sync fetch: {key} {str(subject)[:60]!r}: {outcome.status} ({outcome.detail})")
            if not dry_run:
                seen[key] = {"status": outcome.status, "detail": outcome.detail[:200], "week": outcome.week,
                             "at": exchange.now_iso()}
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    if not dry_run:
        s.state_dir.mkdir(parents=True, exist_ok=True)
        exchange.write_json(state_file, seen)
    return 0


class _DryMailer:
    def send(self, subject, text, html_body=None, to=None):
        print(f"--- would email: {subject}\n{text}")
        return "<dry-run>"


def check_auth(s: Settings, limit: int = 15, headers_out: Path | None = None) -> int:
    """Show how the newest messages in the mailbox would be judged (for testing the sender check)."""
    imap = _connect(s)
    dump = []
    try:
        for uid in _search_since(imap, 30)[-limit:]:
            raw = _fetch(imap, uid, "BODY.PEEK[HEADER]") or b""
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            v = check_sender(msg, s.roster_senders, s.allowed_users, s.authserv_id, s.arc_sealer)
            print(f"{uid.decode():>6}  {v.kind:<14} {v.sender:<34} {str(msg.get('Subject', ''))[:40]!r}\n"
                  f"        {v.reason}")
            dump.append({"uid": uid.decode(), "from": str(msg.get("From", "")), "subject": str(msg.get("Subject", "")),
                         "authentication_results": [str(h) for h in msg.get_all("Authentication-Results") or []],
                         "arc_seal": [str(h) for h in msg.get_all("ARC-Seal") or []],
                         "arc_authentication_results": [str(h) for h in msg.get_all("ARC-Authentication-Results") or []]})
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    if headers_out:
        headers_out.write_text(json.dumps(dump, indent=2))
        headers_out.chmod(0o600)
        print(f"auth headers saved to {headers_out}")
    return 0
