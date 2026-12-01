"""Deterministic parser for the weekly Mode Rentals roster email.

Reads a raw email (.eml), finds the HTML roster table, and returns one person's
shifts for every date column in the DATE row. Standard library only, so it runs
on the host and inside the Hermes container without extra packages.

Exit codes (CLI):
  0  parsed OK, JSON on stdout
  2  input problem (file missing, not an email, no text/html part)
  3  roster structure not recognised (no table / DATE row / person row, or a cell
     in the person's row that isn't a time range, OFF or blank). This is the
     signal for the LLM fallback.
"""

from __future__ import annotations

import argparse
import email
import email.policy
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

TIMEZONE = "Pacific/Auckland"
DEFAULT_NAME = "Dineth"
OFFICE_CLEANING_LABEL = "office cleaning"
DATE_LABEL = "date"

EXIT_INPUT = 2
EXIT_STRUCTURE = 3


class InputError(Exception):
    """The input can't be read as an email with an HTML body."""


class RosterError(Exception):
    """The HTML doesn't contain a roster we can parse with confidence."""


# --------------------------------------------------------------------------- HTML -> grid


class _TableGrid(HTMLParser):
    """Collects every <table> as a list of rows of cell text.

    Nested tables get their own grid. colspan is expanded so column positions
    stay aligned with the DATE row. Block-level tags inside a cell become spaces.
    """

    _BREAKS = {"p", "br", "div", "li"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._stack: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append({"rows": [], "row": None, "cell": None, "span": 1})
            return
        if not self._stack:
            return
        t = self._stack[-1]
        if tag == "tr":
            t["row"] = []
        elif tag in ("td", "th"):
            if t["row"] is None:  # tolerate a missing <tr>
                t["row"] = []
            t["cell"] = []
            try:
                t["span"] = max(1, int(dict(attrs).get("colspan") or 1))
            except ValueError:
                t["span"] = 1
        elif tag in self._BREAKS and t["cell"] is not None:
            t["cell"].append(" ")

    def handle_endtag(self, tag):
        if not self._stack:
            return
        t = self._stack[-1]
        if tag in ("td", "th") and t["cell"] is not None:
            self._close_cell(t)
        elif tag == "tr" and t["row"] is not None:
            if t["cell"] is not None:
                self._close_cell(t)
            t["rows"].append(t["row"])
            t["row"] = None
        elif tag == "table":
            if t["row"]:
                t["rows"].append(t["row"])
            self.tables.append(self._stack.pop()["rows"])

    def handle_data(self, data):
        if self._stack and self._stack[-1]["cell"] is not None:
            self._stack[-1]["cell"].append(data)

    @staticmethod
    def _close_cell(t):
        text = normalise("".join(t["cell"]))
        t["row"].extend([text] + [""] * (t["span"] - 1))
        t["cell"] = None


def normalise(text: str) -> str:
    """Collapse whitespace (incl. &nbsp; and newlines) and unify dashes to '-'."""
    text = text.replace(" ", " ")
    text = re.sub(r"[‐-―−]", "-", text)  # hyphen, en/em dash, minus
    return " ".join(text.split())


def tables_from_html(html: str) -> list[list[list[str]]]:
    p = _TableGrid()
    p.feed(html)
    p.close()
    return p.tables


# --------------------------------------------------------------------------- cell parsing

_TIME = r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?"
_RANGE_RE = re.compile(rf"^{_TIME}\s*-\s*{_TIME}$", re.IGNORECASE)
_NOTE_RE = re.compile(r"\(([^()]*)\)")
_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")


def _to_24h(hour: str, minute: str | None, ampm: str) -> tuple[int, int]:
    h, m = int(hour), int(minute or 0)
    if not (1 <= h <= 12 and 0 <= m <= 59):
        raise ValueError(f"invalid time {hour}:{minute or '00'}{ampm}m")
    if ampm.lower() == "a":
        h = 0 if h == 12 else h
    else:
        h = 12 if h == 12 else h + 12
    return h, m


def parse_cell(cell: str) -> dict | None:
    """Parse one roster cell.

    Returns None for OFF/blank, or {"start", "end", "note"}.
    Raises ValueError if the cell is something else (e.g. "Office", "Parking 9pm").
    """
    text = normalise(cell)
    if text == "" or text.upper() == "OFF":
        return None
    notes = [n.strip() for n in _NOTE_RE.findall(text) if n.strip()]
    times = normalise(_NOTE_RE.sub(" ", text))
    m = _RANGE_RE.match(times)
    if not m:
        raise ValueError(f"not a time range, OFF or blank: {cell.strip()!r}")
    sh, sm = _to_24h(*m.group(1, 2, 3))
    eh, em = _to_24h(*m.group(4, 5, 6))
    start_min, end_min = sh * 60 + sm, eh * 60 + em
    if end_min <= start_min:
        raise ValueError(f"shift ends before it starts: {cell.strip()!r}")
    return {
        "start": f"{sh:02d}:{sm:02d}",
        "end": f"{eh:02d}:{em:02d}",
        "note": "; ".join(notes) or None,
    }


# --------------------------------------------------------------------------- roster


@dataclass
class Day:
    date: str  # ISO yyyy-mm-dd
    weekday: str
    start: str | None  # "HH:MM" 24h local time, None = no shift
    end: str | None
    note: str | None
    office_cleaning: bool
    raw: str  # cell text (whitespace and dashes normalised), for the confirmation table


@dataclass
class Roster:
    name: str
    timezone: str
    week_start: str
    week_end: str
    days: list[Day]
    source: str = "parser"
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _first_cell(row: list[str]) -> str:
    return row[0].casefold() if row else ""


def _date_columns(row: list[str]) -> list[date]:
    """Dates from a DATE row: contiguous dd/mm/yyyy cells starting at column 1."""
    dates = []
    for cell in row[1:]:
        m = _DATE_RE.match(cell)
        if not m:
            break
        d, mth, y = map(int, m.groups())
        try:
            dates.append(date(y, mth, d))
        except ValueError as e:
            raise RosterError(f"invalid date {cell!r} in DATE row: {e}") from None
    return dates


def find_roster_table(tables: list[list[list[str]]]) -> tuple[list[list[str]], int]:
    """The first table that has a DATE row with at least one date; returns (table, row index)."""
    for table in tables:
        for i, row in enumerate(table):
            if _first_cell(row) == DATE_LABEL and _date_columns(row):
                return table, i
    if not tables:
        raise RosterError("no <table> found in the email's HTML body")
    raise RosterError("no row starting with 'DATE' followed by dd/mm/yyyy dates in any table")


def parse_roster_html(html: str, name: str = DEFAULT_NAME) -> Roster:
    table, date_idx = find_roster_table(tables_from_html(html))
    dates = _date_columns(table[date_idx])
    warnings: list[str] = []

    for a, b in zip(dates, dates[1:]):
        if b - a != timedelta(days=1):
            warnings.append(f"DATE row is not consecutive: {a:%d/%m/%Y} then {b:%d/%m/%Y}")

    wanted = name.casefold()
    rows = [r for r in table[date_idx + 1:] if _first_cell(r) == wanted]
    if not rows:
        raise RosterError(f"no row for {name!r} in the roster table")
    if len(rows) > 1:
        raise RosterError(f"{len(rows)} rows for {name!r} in the roster table; refusing to guess")
    my_row = rows[0]
    if len(my_row) - 1 < len(dates):
        raise RosterError(
            f"{name!r} row has {len(my_row) - 1} day cells but the DATE row has {len(dates)} dates")

    cleaning = [r for r in table[date_idx + 1:] if _first_cell(r) == OFFICE_CLEANING_LABEL]
    cleaning_row = cleaning[0] if cleaning else None
    if cleaning_row is None:
        warnings.append("no 'Office Cleaning' row found; office_cleaning is false for every day")

    days: list[Day] = []
    for col, d in enumerate(dates, start=1):
        raw = my_row[col]
        try:
            shift = parse_cell(raw)
        except ValueError as e:
            raise RosterError(f"{d:%a %d/%m/%Y}: {e}") from None
        on_duty = bool(cleaning_row and col < len(cleaning_row)
                       and cleaning_row[col].casefold() == wanted)
        if on_duty and shift is None:
            warnings.append(f"{d:%a %d/%m/%Y}: rostered for office cleaning but the shift is OFF/blank")
        days.append(Day(
            date=d.isoformat(),
            weekday=d.strftime("%a"),
            start=shift and shift["start"],
            end=shift and shift["end"],
            note=shift and shift["note"],
            office_cleaning=on_duty,
            raw=raw,
        ))

    return Roster(
        name=name,
        timezone=TIMEZONE,
        week_start=dates[0].isoformat(),
        week_end=dates[-1].isoformat(),
        days=days,
        warnings=warnings,
    )


# --------------------------------------------------------------------------- email input


def html_parts(raw: bytes) -> list[str]:
    """All text/html parts of an email, including ones inside attached/forwarded messages."""
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception as e:  # malformed MIME
        raise InputError(f"could not parse email: {e}") from None
    parts = []
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            try:
                parts.append(part.get_content())
            except (LookupError, ValueError):  # unknown charset or bad encoding
                payload = part.get_payload(decode=True) or b""
                parts.append(payload.decode("utf-8", errors="replace"))
    return parts


def parse_email(raw: bytes, name: str = DEFAULT_NAME) -> Roster:
    parts = html_parts(raw)
    if not parts:
        raise InputError("email has no text/html part (the plain-text part drops empty cells, so it isn't used)")
    errors = []
    for html in parts:
        try:
            return parse_roster_html(html, name)
        except RosterError as e:
            errors.append(str(e))
    raise RosterError(errors[0] if len(errors) == 1 else "; ".join(f"part {i}: {e}" for i, e in enumerate(errors)))


def parse_file(path: str | Path, name: str = DEFAULT_NAME) -> Roster:
    p = Path(path)
    if str(path) == "-":
        data = sys.stdin.buffer.read()
    else:
        try:
            data = p.read_bytes()
        except OSError as e:
            raise InputError(f"can't read {path}: {e.strerror}") from None
    if p.suffix.lower() in (".html", ".htm"):
        return parse_roster_html(data.decode("utf-8", errors="replace"), name)
    return parse_email(data, name)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="roster-sync parse", description=__doc__.split("\n\n")[0])
    ap.add_argument("path", help=".eml file, .html file, or - for a raw email on stdin")
    ap.add_argument("--name", default=DEFAULT_NAME, help=f"row to extract (default {DEFAULT_NAME})")
    args = ap.parse_args(argv)
    try:
        roster = parse_file(args.path, args.name)
    except InputError as e:
        print(f"roster-sync parse: input error: {e}", file=sys.stderr)
        return EXIT_INPUT
    except RosterError as e:
        print(f"roster-sync parse: roster not recognised: {e}", file=sys.stderr)
        print("roster-sync parse: fall back to reading the table manually (LLM) and flag it as LLM-extracted",
              file=sys.stderr)
        return EXIT_STRUCTURE
    for w in roster.warnings:
        print(f"roster-sync parse: warning: {w}", file=sys.stderr)
    json.dump(roster.to_dict(), sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
