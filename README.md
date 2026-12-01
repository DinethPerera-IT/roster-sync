# roster-sync

My weekly work roster arrives as an HTML table in an email. roster-sync reads it, finds my
shifts, asks me to confirm, and puts them in my iPhone calendar. It's a small standalone service
on my homelab server, with an optional [Hermes Agent](https://github.com/DinethPerera-IT/Homelab-hermes)
integration so I can confirm by replying **YES** to an email.

## What is roster-sync

- A **deterministic parser** (Python standard library only) that turns the roster email's HTML
  table into my shifts: dates, start/end times, notes like "(CBD start)", and office-cleaning duty.
- A **CalDAV writer** that creates, updates or removes events in a dedicated iCloud calendar,
  "Work – Mode Rentals", each with a reminder one hour before the shift.
- A **confirmation step**: nothing reaches the calendar until I've seen the week and said yes.
- An optional **Hermes Agent skill**: the AI handles my reply, and reads the table itself only
  if the parser can't (clearly marked "LLM-extracted").

## How does it work

```
 Manager (roster email, HTML table)
        │
        ▼
 my Gmail ──filter: auto-forward──► Hermes mailbox (Gmail)
                                          │ IMAP, read-only, every 15 min
 ┌──────────── HOST (holds the iCloud password, no AI) ────────────────────────┐
 │ roster-sync fetch                                                           │
 │   1. sender check: Gmail's DMARC result (or ARC for the forward)            │
 │   2. parser: HTML table → my row → 7 days of shifts (fail loudly)           │
 │   3. validate + dry-run against the calendar                                │
 │   4. exchange/proposals/2026-11-30.json  +  email me the table ─────────────┼──► me
 └─────────────────────────────────────────────────────────────────────────────┘     │
                                                                              reply YES
 ┌──────────── HERMES CONTAINER (optional, no iCloud password) ────────────────┐     │
 │ email gateway (allowlist: my addresses, DMARC checked) ◄────────────────────┼─────┘
 │ roster-sync skill → exchange/approvals/2026-11-30.json (sha256 of proposal) │
 └─────────────────────────────────────────────────────────────────────────────┘
        │ systemd path unit fires when an approval appears
 ┌──────────── HOST ───────────────────────────────────────────────────────────┐
 │ roster-sync apply: hash check → validate → CalDAV create/update/delete      │
 │                    → exchange/results/2026-11-30.json                       │
 └─────────────────────────────────────────────────────────────────────────────┘
        │ HTTPS (CalDAV)
        ▼
 iCloud "Work – Mode Rentals" ──push──► iPhone / Mac calendar
```

**Data flow for one week:** the email arrives → `fetch` proves it came from the roster sender →
the parser extracts my row → I get an email with the table → I reply YES → Hermes writes an
approval → `apply` writes the calendar → my phone shows the shifts with a 1-hour reminder.

### Design decisions

- **Parse the HTML, not the text.** The plain-text part of the email drops empty cells, so
  columns slide out of line. The HTML table keeps every `<td>`.
- **Code first, AI as fallback.** The parser is predictable and testable; the model only reads
  the table when the parser exits with code 3, and its result is flagged everywhere it appears.
- **Fail loudly.** A cell in my row that isn't a time range, `OFF` or blank stops the parse with
  the exact day and text, instead of guessing.
- **Idempotent calendar writes.** Each event's UID is `roster-YYYYMMDD@dinashomelab`, so a
  re-forwarded or revised roster updates the same events; a day that became OFF is deleted;
  nothing else in the calendar is touched.
- **Split by privilege.** The host has the iCloud password and does all writes. The AI container
  can only drop an approval file naming the exact proposal (by sha256) I said yes to.
- **Validate everything that reaches the calendar**: one week of consecutive dates, near today
  (14 days back to 60 ahead), `HH:MM` times with end after start, short notes without control
  characters, a fixed title and UID scheme.

## Setup (standalone)

```bash
cd ~/ops/roster-sync
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
cp .env.example .env && chmod 600 .env    # then fill it in (never commit it)
./scripts/setup-exchange.sh               # exchange/ folders + permissions
```

Try it without any accounts:

```bash
.venv/bin/roster-sync parse samples/roster.eml                     # JSON
.venv/bin/roster-sync parse samples/roster.eml | .venv/bin/roster-sync calendar - --offline
```

With credentials in `.env`:

```bash
.venv/bin/roster-sync calendar roster.json --dry-run    # reads iCloud, writes nothing
.venv/bin/roster-sync fetch --dry-run                    # reads the mailbox, prints the emails it would send
.venv/bin/roster-sync fetch                              # proposes new rosters by email
.venv/bin/roster-sync approve 2026-11-30                 # standalone: approve + write the calendar
.venv/bin/roster-sync status
./scripts/install-systemd.sh                             # fetch every 15 min, apply on approval
```

## Hermes Agent integration (optional)

See [docs/hermes-integration.md](docs/hermes-integration.md): two mounts, the skill in
[hermes-skill/roster-sync](hermes-skill/roster-sync/SKILL.md), the
[roster_sync plugin](hermes-plugin/roster_sync/) (the email channel gets only its five tools, no shell), the email gateway settings, and
**why the email allowlist matters**: an agent with shell access that reads inbound email is a
prompt-injection target, so only my own DMARC-authenticated addresses can reach it, and the
roster itself never goes through the model unless the parser fails.

## Testing

```bash
.venv/bin/pytest -q
```

142 tests, no network: the parser (real formats: en dash vs hyphen, `&#8211;`, `08:30am`, notes
before/after the dash, OFF, blank, 6 or 7 columns, office cleaning, every failure mode), the
sender check (DMARC, ARC, forged headers), the calendar logic against an in-memory calendar
(idempotency, revisions, partial failures), and the full email → proposal → approval → calendar
loop including the LLM fallback. The committed fixture `tests/fixtures/synthetic-roster.eml` is
generated by `build_synthetic.py` with fake names; the real roster stays in the git-ignored
`samples/` folder (it has coworkers' names and hours), and its golden test runs only locally.

## Project layout

```
roster_sync/
  parser.py          HTML roster → my shifts (stdlib only)
  events.py          validation + iCalendar events (VTIMEZONE, 1 h VALARM)
  caldav_writer.py   plan/apply against iCloud CalDAV, --dry-run / --offline
  mailauth.py        sender check from Authentication-Results / ARC
  fetch.py           mailbox → proposal → email to me
  apply.py           approval → calendar → result
  notify.py          proposal / failure emails
  cli.py             `roster-sync` command
hermes-skill/roster-sync/   SKILL.md for Hermes (how to handle the YES / READ IT replies)
hermes-plugin/roster_sync/  Hermes plugin: 5 narrow tools over exchange/ (stdlib, no shell)
systemd/             fetch timer, apply path unit (user units)
scripts/             setup-exchange.sh, install-systemd.sh
docs/                hermes-integration.md
```

Not in git: `.env`, `samples/`, `exchange/`, `state/`, `.venv/`.

## The tools, briefly

- **What is CalDAV / how does it work:** CalDAV is the open standard (RFC 4791) for calendars
  over HTTP. Each event is an iCalendar (`.ics`) file stored at a URL inside a calendar
  collection; clients `PUT` to create or replace, `DELETE` to remove, and `REPORT` to search.
  iCloud speaks CalDAV at `caldav.icloud.com`; third-party apps log in with an **app-specific
  password**, which can only access iCloud data, never the Apple ID itself, and can be revoked on
  its own.
- **What are DMARC and ARC / how do they work:** the `From:` header is just text, so receiving
  servers check it. SPF says which servers may send for a domain; DKIM signs the message with the
  domain's key; **DMARC** passes when one of them passes *and* matches the `From:` domain. Gmail
  writes the verdicts into an `Authentication-Results` header. Forwarding breaks SPF, so **ARC**
  lets each hop (here, Gmail) seal the results it saw, and the next hop can trust that record.
- **What is a systemd path unit / how does it work:** a `.path` unit watches the filesystem and
  starts a service when a file appears (`PathExistsGlob=…/approvals/*.json`). That makes `apply`
  run within a second of my YES, without polling.
- **What are POSIX ACLs / how do they work:** normal permissions have one owner and one group.
  An ACL (`setfacl -m u:10000:rwx dir`) adds a rule for one more user. Here the Hermes container's
  user may write to exactly two folders; default ACLs make the files it creates readable by me.

## License

MIT
