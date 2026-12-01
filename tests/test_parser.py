"""Tests for roster_sync.parser.

The committed fixture is synthetic (tests/fixtures/synthetic-roster.eml). The real roster email
in samples/ is git-ignored; its golden test runs only when that file exists locally.
"""

import json
from pathlib import Path

import pytest

from roster_sync import parser
from roster_sync.parser import InputError, RosterError, parse_cell, parse_email, parse_roster_html

ROOT = Path(__file__).resolve().parent.parent
SYNTHETIC = ROOT / "tests" / "fixtures" / "synthetic-roster.eml"
REAL_SAMPLE = ROOT / "samples" / "roster-sample.eml"


def shifts(roster):
    """Compact view: (weekday, start, end, note, office_cleaning) per day."""
    return [(d.weekday, d.start, d.end, d.note, d.office_cleaning) for d in roster.days]


def table(rows, dates=("30/11/2026", "01/12/2026", "02/12/2026", "03/12/2026",
                       "04/12/2026", "05/12/2026", "06/12/2026")):
    """Minimal roster table HTML. rows: list of (label, [cells])."""
    def tr(label, cells):
        return "<tr><td>" + label + "</td>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
    body = tr("DATE", dates) + tr("Staff Name", ["Monday"] * len(dates))
    body += "".join(tr(label, cells) for label, cells in rows)
    return f"<html><body><table>{body}</table></body></html>"


# --------------------------------------------------------------------------- golden tests


@pytest.mark.skipif(not REAL_SAMPLE.exists(), reason="real roster sample is local-only (git-ignored)")
def test_real_sample_golden():
    r = parser.parse_file(REAL_SAMPLE)
    assert (r.week_start, r.week_end) == ("2026-11-30", "2026-12-06")
    assert shifts(r) == [
        ("Mon", "08:00", "17:30", None, False),
        ("Tue", None, None, None, False),
        ("Wed", "09:30", "18:30", None, False),
        ("Thu", "09:30", "18:30", None, False),
        ("Fri", "09:30", "17:30", None, True),
        ("Sat", "08:00", "17:30", None, False),
        ("Sun", None, None, None, False),
    ]
    assert r.warnings == []


def test_synthetic_fixture_golden():
    r = parser.parse_file(SYNTHETIC)
    assert (r.week_start, r.week_end, r.timezone, r.source) == (
        "2026-12-07", "2026-12-13", "Pacific/Auckland", "parser")
    assert shifts(r) == [
        ("Mon", "08:00", "17:30", None, False),
        ("Tue", None, None, None, False),
        ("Wed", "08:30", "17:00", None, False),
        ("Thu", "09:30", "18:30", "CBD start", False),
        ("Fri", "09:30", "17:30", "PM12345", True),
        ("Sat", None, None, None, False),
        ("Sun", "07:00", "16:00", "fleet training/CSR", False),
    ]
    assert r.warnings == []


def test_synthetic_plain_text_part_really_drops_empty_cells():
    """Guards the reason we parse HTML: the plain part can't be column-aligned."""
    import email
    import email.policy
    msg = email.message_from_bytes(SYNTHETIC.read_bytes(), policy=email.policy.default)
    plain = msg.get_body(("plain",)).get_content()
    lines = plain.splitlines()
    i = lines.index("Quinn")
    assert lines[i + 1] == "Parking PM18470 9pm"  # six empty cells around it are gone


# --------------------------------------------------------------------------- cell formats


@pytest.mark.parametrize("cell, expected", [
    ("8:00am – 5:30pm", ("08:00", "17:30", None)),             # en dash (&#8211; decoding: test_html_entities)
    ("9:30am - 6:30pm", ("09:30", "18:30", None)),              # hyphen
    ("08:30am-6:00pm", ("08:30", "18:00", None)),               # leading zero, no spaces
    ("9:30am -6:30pm", ("09:30", "18:30", None)),               # uneven spacing
    ("8:00am — 5:30pm", ("08:00", "17:30", None)),              # em dash
    ("8:00am(CBD start) – 5:30pm", ("08:00", "17:30", "CBD start")),
    ("7:30am - 5:00pm(fleet training/CSR)", ("07:30", "17:00", "fleet training/CSR")),
    ("9:30am - 7:00pm (PM18718)", ("09:30", "19:00", "PM18718")),
    ("6:00am(PM18722) – 3:30pm (early)", ("06:00", "15:30", "PM18722; early")),
    ("8:00AM - 5:30PM", ("08:00", "17:30", None)),              # upper case
    ("9am - 5pm", ("09:00", "17:00", None)),                    # no minutes
    ("11:30am - 12:30pm", ("11:30", "12:30", None)),            # noon boundary
    ("8:00am – 5:30pm\n", ("08:00", "17:30", None)),            # trailing newline
    (" 8:00am – 5:30pm ", ("08:00", "17:30", None)),  # nbsp
])
def test_parse_cell_time_formats(cell, expected):
    got = parse_cell(cell)
    assert (got["start"], got["end"], got["note"]) == expected


@pytest.mark.parametrize("cell", ["OFF", "off", " Off ", "", "   ", "\n", " "])
def test_parse_cell_off_and_blank(cell):
    assert parse_cell(cell) is None


@pytest.mark.parametrize("cell", [
    "Office", "Office(Timesheet QC)", "WR/Insurance", "Parking PM18470 9pm",
    "5:30pm - 8:00am",      # ends before it starts
    "13:00pm - 5:00pm",     # invalid 12h time
    "8:00am",               # no end
])
def test_parse_cell_rejects_non_shifts(cell):
    with pytest.raises(ValueError):
        parse_cell(cell)


# --------------------------------------------------------------------------- table structure


def test_html_entities():
    html = table([("Dineth", ["8:00am &#8211; 5:30pm", "9:00am&nbsp;&ndash;&nbsp;5:00pm",
                              "9:30am &#x2013; 6:30pm", "OFF", "OFF", "OFF", "OFF"])])
    r = parse_roster_html(html)
    assert [(d.start, d.end) for d in r.days[:3]] == [("08:00", "17:30"), ("09:00", "17:00"), ("09:30", "18:30")]


def test_seven_columns_includes_sunday():
    html = table([("Dineth", ["OFF"] * 6 + ["8:30am - 5:30pm"])])
    r = parse_roster_html(html)
    assert len(r.days) == 7
    assert (r.days[-1].weekday, r.days[-1].start) == ("Sun", "08:30")


def test_six_columns_without_sunday():
    dates = ("30/11/2026", "01/12/2026", "02/12/2026", "03/12/2026", "04/12/2026", "05/12/2026")
    html = table([("Dineth", ["8:00am - 5:30pm"] * 6)], dates=dates)
    r = parse_roster_html(html)
    assert [d.weekday for d in r.days] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    assert r.week_end == "2026-12-05"


def test_extra_cells_beyond_date_row_are_ignored():
    dates = ("30/11/2026", "01/12/2026")
    html = table([("Dineth", ["8:00am - 5:30pm", "OFF", "garbage", "more"])], dates=dates)
    assert len(parse_roster_html(html).days) == 2


def test_section_headers_and_spacer_rows_are_skipped():
    html = table([
        ("Branch Manager", [""] * 7),
        ("", [""] * 7),
        ("Shift Supervisor", [""] * 7),
        ("Dineth", ["8:00am - 5:30pm"] + ["OFF"] * 6),
        ("Shuttle Driver/Site maintenance Assistant", [""] * 7),
    ])
    assert parse_roster_html(html).days[0].start == "08:00"


def test_blank_cells_keep_columns_aligned():
    html = table([("Dineth", ["", "", "", "", "", "", "8:30am – 5:30pm"])])
    r = parse_roster_html(html)
    assert [d.start for d in r.days] == [None] * 6 + ["08:30"]


def test_colspan_is_expanded():
    html = table([]).replace("</table>",
        '<tr><td>Dineth</td><td colspan="2">OFF</td><td>9:00am - 5:00pm</td>'
        "<td>OFF</td><td>OFF</td><td>OFF</td><td>OFF</td></tr></table>")
    r = parse_roster_html(html)
    assert (r.days[2].weekday, r.days[2].start) == ("Wed", "09:00")


def test_name_match_is_case_and_whitespace_insensitive():
    html = table([("  DINETH\n", ["8:00am - 5:30pm"] + ["OFF"] * 6)])
    assert parse_roster_html(html, name="dineth").days[0].start == "08:00"


def test_other_tables_are_ignored():
    html = "<table><tr><td>Signature</td><td>logo</td></tr></table>" + table(
        [("Dineth", ["8:00am - 5:30pm"] + ["OFF"] * 6)])
    assert parse_roster_html(html).days[0].start == "08:00"


# --------------------------------------------------------------------------- office cleaning


def test_office_cleaning_flag():
    html = table([
        ("Dineth", ["8:00am - 5:30pm"] * 7),
        ("Office Cleaning", ["Avery", "Harper", "Riley", "Morgan", "Dineth", "Harper", "Avery"]),
    ])
    r = parse_roster_html(html)
    assert [d.office_cleaning for d in r.days] == [False] * 4 + [True] + [False] * 2
    assert r.warnings == []


def test_office_cleaning_on_off_day_warns():
    html = table([
        ("Dineth", ["OFF"] * 7),
        ("Office Cleaning", ["Dineth", "", "", "", "", "", ""]),
    ])
    r = parse_roster_html(html)
    assert r.days[0].office_cleaning is True
    assert any("office cleaning" in w and "OFF" in w for w in r.warnings)


def test_missing_office_cleaning_row_warns_but_parses():
    r = parse_roster_html(table([("Dineth", ["8:00am - 5:30pm"] * 7)]))
    assert not any(d.office_cleaning for d in r.days)
    assert any("Office Cleaning" in w for w in r.warnings)


def test_short_office_cleaning_row_does_not_crash():
    html = table([("Dineth", ["8:00am - 5:30pm"] * 7), ("Office Cleaning", ["Avery", "Dineth"])])
    assert [d.office_cleaning for d in parse_roster_html(html).days][:3] == [False, True, False]


# --------------------------------------------------------------------------- fail loudly


def test_no_table():
    with pytest.raises(RosterError, match="no <table>"):
        parse_roster_html("<html><body>Hi, roster attached</body></html>")


def test_no_date_row():
    with pytest.raises(RosterError, match="DATE"):
        parse_roster_html("<table><tr><td>Dineth</td><td>8:00am - 5:30pm</td></tr></table>")


def test_no_row_for_name():
    with pytest.raises(RosterError, match="no row for 'Dineth'"):
        parse_roster_html(table([("Someone", ["OFF"] * 7)]))


def test_duplicate_rows_for_name():
    with pytest.raises(RosterError, match="2 rows"):
        parse_roster_html(table([("Dineth", ["OFF"] * 7), ("Dineth", ["OFF"] * 7)]))


def test_unrecognised_cell_in_my_row_names_the_day():
    html = table([("Dineth", ["Office(Timesheet QC)"] + ["OFF"] * 6)])
    with pytest.raises(RosterError, match=r"Mon 30/11/2026: not a time range.*Office\(Timesheet QC\)"):
        parse_roster_html(html)


def test_my_row_shorter_than_date_row():
    with pytest.raises(RosterError, match="3 day cells but the DATE row has 7"):
        parse_roster_html(table([("Dineth", ["OFF"] * 3)]))


def test_invalid_date():
    with pytest.raises(RosterError, match="invalid date"):
        parse_roster_html(table([("Dineth", ["OFF"] * 7)], dates=("31/02/2026",) + ("01/03/2026",) * 6))


def test_non_consecutive_dates_warn():
    dates = ("30/11/2026", "01/12/2026", "03/12/2026")
    r = parse_roster_html(table([("Dineth", ["OFF"] * 3)], dates=dates))
    assert any("not consecutive" in w for w in r.warnings)


def test_email_without_html_part():
    raw = b"From: a@example.com\r\nSubject: Roster\r\nContent-Type: text/plain\r\n\r\nDATE 30/11/2026\r\n"
    with pytest.raises(InputError, match="no text/html part"):
        parse_email(raw)


def test_forwarded_as_attachment_is_found():
    """A roster forwarded as a message/rfc822 attachment is still parsed."""
    inner = SYNTHETIC.read_bytes()
    outer = (b"From: me@example.com\r\nSubject: Fwd: Roster\r\nMIME-Version: 1.0\r\n"
             b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
             b"--b\r\nContent-Type: text/plain\r\n\r\nsee attached\r\n"
             b"--b\r\nContent-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n"
             + inner + b"\r\n--b--\r\n")
    assert parse_email(outer).week_start == "2026-12-07"


# --------------------------------------------------------------------------- CLI


def test_cli_success_prints_json(capsys):
    assert parser.main([str(SYNTHETIC)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["week_start"] == "2026-12-07"
    assert set(out["days"][0]) >= {"date", "start", "end", "note", "office_cleaning"}
    assert "hours" not in out["days"][0] and "total_hours" not in out


def test_cli_structure_error_exit_3(tmp_path, capsys):
    f = tmp_path / "bad.html"
    f.write_text(table([("Someone", ["OFF"] * 7)]))
    assert parser.main([str(f)]) == parser.EXIT_STRUCTURE
    err = capsys.readouterr().err
    assert "roster not recognised" in err and "LLM" in err


def test_cli_missing_file_exit_2(tmp_path, capsys):
    assert parser.main([str(tmp_path / "nope.eml")]) == parser.EXIT_INPUT
    assert "input error" in capsys.readouterr().err


def test_cli_other_name(capsys):
    assert parser.main([str(SYNTHETIC), "--name", "Riley"]) == 0
    days = json.loads(capsys.readouterr().out)["days"]
    assert [d["start"] for d in days] == [None, "09:00", "09:00", "09:00", None, None, None]
