"""Validate a roster and turn its shifts into iCalendar events. Pure: no network, no secrets.

Everything that reaches the calendar goes through validate() first, whether the roster came
from the deterministic parser or from the Hermes LLM fallback. The checks keep the blast
radius small: a fixed title and UID scheme, at most one week of consecutive dates near today,
well-formed times, and short notes with control characters removed.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from icalendar import Alarm, Calendar, Event

TITLE = "Work – Mode Rentals"
CLEANING = "\U0001F9F9 Office cleaning"
UID_DOMAIN = "dinashomelab"
PRODID = "-//dinashomelab//roster-sync//EN"
ALARM_BEFORE = timedelta(hours=1)

SOURCES = ("parser", "llm")
MAX_DAYS = 7
MAX_NOTE = 200
MAX_RAW = 100
MAX_SUBJECT = 200
PAST_DAYS = 14    # a roster week may end at most this many days ago
FUTURE_DAYS = 60  # and start at most this many days ahead

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class ValidationError(ValueError):
    """The roster can't be trusted enough to write to the calendar."""


def uid_for(day: str | date) -> str:
    d = day if isinstance(day, date) else date.fromisoformat(day)
    return f"roster-{d:%Y%m%d}@{UID_DOMAIN}"


def _clean_text(value, field: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string or null")
    text = " ".join(_CONTROL.sub(" ", value).split())
    if len(text) > limit:
        raise ValidationError(f"{field} is longer than {limit} characters")
    return text or None


def _iso_date(value, field: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{field} must be an ISO date (yyyy-mm-dd), got {value!r}") from None


def _minutes(value: str, field: str) -> int:
    if not isinstance(value, str) or not (m := _HHMM.match(value)):
        raise ValidationError(f"{field} must be HH:MM (24h), got {value!r}")
    return int(m.group(1)) * 60 + int(m.group(2))


def validate(roster: dict, today: date | None = None, any_date: bool = False) -> dict:
    """Return a cleaned copy of *roster*, or raise ValidationError.

    *today* is the local date in the roster's timezone (defaults to now). *any_date* turns off
    the PAST_DAYS/FUTURE_DAYS window (for back-filling old weeks by hand).
    """
    if not isinstance(roster, dict):
        raise ValidationError("roster must be a JSON object")
    try:
        tz = ZoneInfo(roster.get("timezone") or "")
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError(f"unknown timezone {roster.get('timezone')!r}") from None
    source = roster.get("source")
    if source not in SOURCES:
        raise ValidationError(f"source must be one of {SOURCES}, got {source!r}")

    week_start = _iso_date(roster.get("week_start"), "week_start")
    week_end = _iso_date(roster.get("week_end"), "week_end")
    days = roster.get("days")
    if not isinstance(days, list) or not 1 <= len(days) <= MAX_DAYS:
        raise ValidationError(f"days must be a list of 1-{MAX_DAYS} entries")

    cleaned_days = []
    expected = week_start
    for i, day in enumerate(days):
        if not isinstance(day, dict):
            raise ValidationError(f"days[{i}] must be an object")
        d = _iso_date(day.get("date"), f"days[{i}].date")
        if d != expected:
            raise ValidationError(f"days[{i}].date is {d}, expected {expected} (dates must be consecutive from week_start)")
        expected += timedelta(days=1)
        start, end = day.get("start"), day.get("end")
        if (start is None) != (end is None):
            raise ValidationError(f"days[{i}] ({d}): start and end must both be set or both be null")
        if start is not None and _minutes(end, f"days[{i}].end") <= _minutes(start, f"days[{i}].start"):
            raise ValidationError(f"days[{i}] ({d}): end {end} is not after start {start}")
        cleaning = day.get("office_cleaning", False)
        if not isinstance(cleaning, bool):
            raise ValidationError(f"days[{i}].office_cleaning must be true or false")
        cleaned_days.append({
            "date": d.isoformat(),
            "weekday": d.strftime("%a"),
            "start": start,
            "end": end,
            "note": _clean_text(day.get("note"), f"days[{i}].note", MAX_NOTE),
            "office_cleaning": cleaning,
            "raw": _clean_text(day.get("raw"), f"days[{i}].raw", MAX_RAW),
        })
    if expected - timedelta(days=1) != week_end:
        raise ValidationError(f"week_end is {week_end} but the last day is {expected - timedelta(days=1)}")

    if not any_date:
        today = today or datetime.now(tz).date()
        if week_end < today - timedelta(days=PAST_DAYS) or week_start > today + timedelta(days=FUTURE_DAYS):
            raise ValidationError(
                f"week {week_start}..{week_end} is outside the allowed window "
                f"({PAST_DAYS} days back to {FUTURE_DAYS} days ahead of {today}); use --allow-any-date to override")

    return {
        "name": _clean_text(roster.get("name"), "name", 50),
        "timezone": str(tz),
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "source": source,
        "subject": _clean_text(roster.get("subject"), "subject", MAX_SUBJECT),
        "days": cleaned_days,
    }


# --------------------------------------------------------------------------- event content


def event_fields(day: dict, roster: dict) -> dict:
    """What an event for *day* should contain. Also used to compare with an existing event."""
    tz = ZoneInfo(roster["timezone"])
    d = date.fromisoformat(day["date"])
    start = datetime.combine(d, time.fromisoformat(day["start"]), tz)
    end = datetime.combine(d, time.fromisoformat(day["end"]), tz)

    summary = f"{TITLE} · {CLEANING}" if day["office_cleaning"] else TITLE
    lines = [f"Rostered: {day['raw'] or day['start'] + '–' + day['end']}"]
    if day["note"]:
        lines.append(f"Note: {day['note']}")
    if day["office_cleaning"]:
        lines.append(f"{CLEANING} today")
    if roster["source"] == "llm":
        lines.append("⚠ LLM-extracted: the parser couldn't read this roster, so Hermes read the table. "
                     "Check it against the email.")
    week = f"Roster week {roster['week_start']} to {roster['week_end']}"
    lines.append(f"{week} ({roster['subject']})" if roster.get("subject") else week)
    lines.append("Managed by roster-sync: changes made here are overwritten when a new roster arrives.")
    return {"summary": summary, "description": "\n".join(lines), "start": start, "end": end,
            "alarm": -ALARM_BEFORE}


def comparable(fields: dict) -> tuple:
    """Normalised view of event fields, so equal content compares equal after a server round-trip."""
    return (
        fields["summary"].strip(),
        " ".join(fields["description"].split()),
        fields["start"].astimezone(timezone.utc),
        fields["end"].astimezone(timezone.utc),
        fields["alarm"],
    )


def build_ics(day: dict, roster: dict, sequence: int = 0, now: datetime | None = None) -> str:
    f = event_fields(day, roster)
    ev = Event()
    ev.add("uid", uid_for(day["date"]))
    ev.add("dtstamp", now or datetime.now(timezone.utc))
    ev.add("dtstart", f["start"])
    ev.add("dtend", f["end"])
    ev.add("summary", f["summary"])
    ev.add("description", f["description"])
    ev.add("sequence", sequence)
    ev.add("transp", "OPAQUE")

    alarm = Alarm()
    alarm.add("action", "DISPLAY")
    alarm.add("description", f"{f['summary']} starts in 1 hour")
    alarm.add("trigger", f["alarm"])
    ev.add_component(alarm)

    cal = Calendar()
    cal.add("prodid", PRODID)
    cal.add("version", "2.0")
    cal.add_component(ev)
    # Only the DST rules around this event, not every transition since 1970.
    d = f["start"].date()
    cal.add_missing_timezones(first_date=d - timedelta(days=366), last_date=d + timedelta(days=366))
    return cal.to_ical().decode("utf-8")


def fields_from_ics(data: str | bytes) -> tuple[dict | None, int]:
    """Read (fields, sequence) back from an existing event's iCalendar data."""
    cal = Calendar.from_ical(data)
    for ev in cal.walk("VEVENT"):
        triggers = [a.get("trigger").dt for a in ev.walk("VALARM") if a.get("trigger") is not None]
        try:
            fields = {
                "summary": str(ev.get("summary", "")),
                "description": str(ev.get("description", "")),
                "start": ev.decoded("dtstart"),
                "end": ev.decoded("dtend"),
                "alarm": -ALARM_BEFORE if -ALARM_BEFORE in triggers else (triggers[0] if triggers else None),
            }
        except KeyError:
            return None, int(ev.get("sequence", 0))
        if not isinstance(fields["start"], datetime) or not isinstance(fields["end"], datetime):
            return None, int(ev.get("sequence", 0))  # all-day or malformed: treat as "needs update"
        return fields, int(ev.get("sequence", 0))
    return None, 0
