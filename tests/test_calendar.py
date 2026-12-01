"""Tests for roster_sync.events and roster_sync.caldav_writer, against an in-memory calendar."""

import json
import os
from datetime import date, timedelta

import pytest

from roster_sync import caldav_writer, events
from roster_sync.caldav_writer import ApplyError, ConfigError, Existing, OfflineCalendar, apply, plan
from roster_sync.events import ValidationError, validate

TODAY = date(2026, 12, 1)


def roster(**overrides):
    """Parser-shaped roster for the week of 30 Nov 2026 (same shifts as the real golden sample)."""
    days = [
        ("2026-11-30", "08:00", "17:30", None, False, "8:00am - 5:30pm"),
        ("2026-12-01", None, None, None, False, "OFF"),
        ("2026-12-02", "09:30", "18:30", None, False, "9:30am - 6:30pm"),
        ("2026-12-03", "09:30", "18:30", "CBD start", False, "9:30am(CBD start) - 6:30pm"),
        ("2026-12-04", "09:30", "17:30", None, True, "9:30am - 5:30pm"),
        ("2026-12-05", "08:00", "17:30", None, False, "8:00am - 5:30pm"),
        ("2026-12-06", None, None, None, False, "OFF"),
    ]
    r = {
        "name": "Dineth", "timezone": "Pacific/Auckland", "source": "parser",
        "week_start": "2026-11-30", "week_end": "2026-12-06", "warnings": [],
        "days": [dict(zip(("date", "start", "end", "note", "office_cleaning", "raw"), d)) for d in days],
    }
    r.update(overrides)
    return r


def valid(r=None):
    return validate(r or roster(), today=TODAY)


class FakeCalendar:
    """Stores .ics text by UID, like a CalDAV collection, and records every write."""

    name = events.TITLE
    exists = True

    def __init__(self, fail_on=None):
        self.objects: dict[str, str] = {"someone-else@icloud.com": "BEGIN:VCALENDAR\nEND:VCALENDAR"}
        self.writes: list[tuple[str, str]] = []
        self.fail_on = fail_on

    def get(self, uid):
        if uid not in self.objects:
            return None
        fields, seq = events.fields_from_ics(self.objects[uid])
        return Existing(fields, seq, uid)

    def _uid(self, ics):
        return next(line.split(":", 1)[1] for line in ics.splitlines() if line.startswith("UID:"))

    def create(self, ics):
        uid = self._uid(ics)
        if uid == self.fail_on:
            raise ConnectionError("iCloud went away")
        assert uid not in self.objects, "create must not overwrite"
        self.objects[uid] = ics
        self.writes.append(("create", uid))

    def update(self, existing, ics):
        self.objects[existing.handle] = ics
        self.writes.append(("update", existing.handle))

    def delete(self, existing):
        del self.objects[existing.handle]
        self.writes.append(("delete", existing.handle))


def kinds(actions):
    return [(a.day["date"][5:], a.kind) for a in actions]


# --------------------------------------------------------------------------- validation


def test_parser_output_validates():
    r = valid()
    assert [d["weekday"] for d in r["days"]] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert "warnings" not in r and r["subject"] is None


def test_real_parser_output_round_trips_through_validate():
    from pathlib import Path
    from roster_sync import parser
    fixture = Path(__file__).parent / "fixtures" / "synthetic-roster.eml"
    r = validate(parser.parse_file(fixture).to_dict(), today=date(2026, 12, 5))
    assert sum(d["start"] is not None for d in r["days"]) == 5


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r.update(source="email"), "source"),
    (lambda r: r.update(timezone="Mars/Olympus"), "timezone"),
    (lambda r: r.update(week_start="30/11/2026"), "week_start"),
    (lambda r: r["days"].append(dict(r["days"][-1], date="2026-12-07")), "1-7"),
    (lambda r: r.update(days=[]), "1-7"),
    (lambda r: r["days"][2].update(date="2026-12-09"), "consecutive"),
    (lambda r: r.update(week_end="2026-12-05"), "week_end"),
    (lambda r: r["days"][0].update(start="8:00"), "HH:MM"),
    (lambda r: r["days"][0].update(start="25:00"), "HH:MM"),
    (lambda r: r["days"][0].update(end=None), "both"),
    (lambda r: r["days"][0].update(start="18:00"), "not after"),
    (lambda r: r["days"][0].update(office_cleaning="yes"), "office_cleaning"),
    (lambda r: r["days"][0].update(note="x" * 201), "longer than 200"),
    (lambda r: r["days"][0].update(note=["list"]), "string"),
])
def test_validate_rejects(mutate, message):
    r = roster()
    mutate(r)
    with pytest.raises(ValidationError, match=message):
        valid(r)


def test_validate_date_window():
    with pytest.raises(ValidationError, match="outside the allowed window"):
        validate(roster(), today=TODAY + timedelta(days=30))   # week ended > 14 days ago
    with pytest.raises(ValidationError, match="outside the allowed window"):
        validate(roster(), today=TODAY - timedelta(days=90))   # week starts > 60 days ahead
    assert validate(roster(), today=TODAY + timedelta(days=30), any_date=True)


def test_validate_strips_control_characters():
    r = roster()
    r["days"][3]["note"] = "CBD\x00 start\r\nBEGIN:VEVENT"
    assert valid(r)["days"][3]["note"] == "CBD start BEGIN:VEVENT"


# --------------------------------------------------------------------------- event content


def test_uid_is_deterministic_per_date():
    assert events.uid_for("2026-12-04") == events.uid_for(date(2026, 12, 4)) == "roster-20261204@dinashomelab"


def test_event_fields():
    r = valid()
    plain, note, cleaning = (events.event_fields(r["days"][i], r) for i in (0, 3, 4))
    assert plain["summary"] == "Work – Mode Rentals"
    assert cleaning["summary"] == "Work – Mode Rentals · \U0001F9F9 Office cleaning"
    assert "\U0001F9F9 Office cleaning today" in cleaning["description"]
    assert "Note: CBD start" in note["description"]
    assert "Rostered: 8:00am - 5:30pm" in plain["description"]
    assert "LLM" not in plain["description"]
    assert plain["start"].isoformat() == "2026-11-30T08:00:00+13:00"   # NZDT
    assert plain["alarm"] == -timedelta(hours=1)


def test_llm_source_is_flagged_in_description():
    r = valid(roster(source="llm"))
    assert "⚠ LLM-extracted" in events.event_fields(r["days"][0], r)["description"]


def test_ics_round_trip():
    r = valid(roster(subject="Roster 30th Nov 2026 - 6th Dec 2026 Auckland"))
    day = r["days"][4]
    ics = events.build_ics(day, r, sequence=3)
    assert "UID:roster-20261204@dinashomelab" in ics
    assert "DTSTART;TZID=Pacific/Auckland:20261204T093000" in ics
    assert "TRIGGER:-PT1H" in ics and "BEGIN:VTIMEZONE" in ics
    fields, seq = events.fields_from_ics(ics)
    assert seq == 3
    assert events.comparable(fields) == events.comparable(events.event_fields(day, r))


@pytest.mark.parametrize("d", ["2027-04-04", "2026-09-27", "2028-02-29"])  # DST end, DST start, leap day
def test_build_ics_on_awkward_dates(d):
    r = {"timezone": "Pacific/Auckland", "source": "parser", "week_start": d, "week_end": d, "subject": None}
    day = {"date": d, "start": "08:00", "end": "17:30", "note": None, "office_cleaning": False, "raw": None}
    fields, _ = events.fields_from_ics(events.build_ics(day, r))
    assert (fields["end"] - fields["start"]) == timedelta(hours=9, minutes=30)


# --------------------------------------------------------------------------- plan / apply


def test_first_run_creates_shift_days_only():
    cal = FakeCalendar()
    actions = plan(valid(), cal)
    assert kinds(actions) == [("11-30", "create"), ("12-01", "none"), ("12-02", "create"), ("12-03", "create"),
                              ("12-04", "create"), ("12-05", "create"), ("12-06", "none")]
    assert cal.writes == []   # planning never writes (this is what --dry-run runs)
    apply(actions, cal)
    assert [w[0] for w in cal.writes] == ["create"] * 5


def test_second_run_is_a_no_op():
    cal = FakeCalendar()
    apply(plan(valid(), cal), cal)
    cal.writes.clear()
    actions = plan(valid(), cal)
    assert {a.kind for a in actions} == {"unchanged", "none"}
    apply(actions, cal)
    assert cal.writes == []


def test_revised_roster_updates_and_deletes():
    cal = FakeCalendar()
    apply(plan(valid(), cal), cal)
    cal.writes.clear()

    revised = roster()
    revised["days"][2].update(start=None, end=None, raw="OFF")            # Wed -> OFF
    revised["days"][3].update(start="10:00", raw="10:00am - 6:30pm")      # Thu -> new start
    revised["days"][6].update(start="08:30", end="17:30", raw="8:30am - 5:30pm")  # Sun -> new shift
    actions = plan(valid(revised), cal)
    assert kinds(actions) == [("11-30", "unchanged"), ("12-01", "none"), ("12-02", "delete"), ("12-03", "update"),
                              ("12-04", "unchanged"), ("12-05", "unchanged"), ("12-06", "create")]
    apply(actions, cal)
    assert "roster-20261202@dinashomelab" not in cal.objects
    fields, seq = events.fields_from_ics(cal.objects["roster-20261203@dinashomelab"])
    assert fields["start"].strftime("%H:%M") == "10:00" and seq == 1
    assert "someone-else@icloud.com" in cal.objects   # other events are never touched


def test_office_cleaning_change_is_an_update():
    cal = FakeCalendar()
    apply(plan(valid(), cal), cal)
    r = roster()
    r["days"][4]["office_cleaning"] = False
    assert kinds(plan(valid(r), cal))[4] == ("12-04", "update")


def test_unreadable_existing_event_is_rewritten():
    cal = FakeCalendar()
    cal.objects["roster-20261130@dinashomelab"] = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\nEND:VEVENT\nEND:VCALENDAR"
    assert kinds(plan(valid(), cal))[0] == ("11-30", "update")


def test_partial_failure_reports_progress():
    cal = FakeCalendar(fail_on="roster-20261203@dinashomelab")
    with pytest.raises(ApplyError) as e:
        apply(plan(valid(), cal), cal)
    assert [a.day["date"] for a in e.value.done] == ["2026-11-30", "2026-12-02"]
    assert "roster-20261203@dinashomelab" in str(e.value)
    # re-running after the outage finishes the job
    cal.fail_on = None
    actions = plan(valid(), cal)
    assert [k for _, k in kinds(actions)].count("create") == 3
    apply(actions, cal)


# --------------------------------------------------------------------------- config + CLI


def test_env_file_must_be_private(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ICLOUD_USERNAME=me@example.com\nICLOUD_APP_PASSWORD=abcd-efgh-ijkl-mnop\n")
    env.chmod(0o644)
    with pytest.raises(ConfigError, match="chmod 600"):
        caldav_writer.load_config(env)
    env.chmod(0o600)
    cfg = caldav_writer.load_config(env)
    assert cfg.calendar_name == "Work – Mode Rentals" and cfg.url == "https://caldav.icloud.com/"
    assert "abcd" not in repr(cfg)


def test_missing_credentials(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("ICLOUD_", "CALDAV_")):
            monkeypatch.delenv(k)
    with pytest.raises(ConfigError, match="ICLOUD_USERNAME, ICLOUD_APP_PASSWORD"):
        caldav_writer.load_config(tmp_path / "missing.env")


def test_cli_offline(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(events, "validate", lambda r, any_date=False: validate(r, today=TODAY, any_date=any_date))
    f = tmp_path / "roster.json"
    f.write_text(json.dumps(roster()))
    assert caldav_writer.main([str(f), "--offline"]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN (offline" in out and "5 create" in out and "Office cleaning" in out


def test_cli_rejects_invalid_roster(tmp_path, capsys):
    r = roster()
    r["days"][0]["start"] = "nope"
    f = tmp_path / "roster.json"
    f.write_text(json.dumps(r))
    assert caldav_writer.main([str(f), "--offline", "--allow-any-date"]) == caldav_writer.EXIT_INPUT
    assert "roster rejected" in capsys.readouterr().err


def test_cli_without_credentials_exits_4(tmp_path, capsys, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("ICLOUD_", "CALDAV_")):
            monkeypatch.delenv(k)
    f = tmp_path / "roster.json"
    f.write_text(json.dumps(roster()))
    rc = caldav_writer.main([str(f), "--dry-run", "--allow-any-date", "--env", str(tmp_path / "none.env")])
    assert rc == caldav_writer.EXIT_CALENDAR
    assert "missing ICLOUD_USERNAME" in capsys.readouterr().err
