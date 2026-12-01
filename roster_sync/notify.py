"""Emails sent from the Hermes mailbox to me: a proposal to confirm, or a parser failure.

Replies go back to the Hermes mailbox, where the gateway hands them to the agent (the
roster-sync skill), so the subject tag "[roster-sync]" is how the skill recognises them.
"""

from __future__ import annotations

import html
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from .config import Settings

TAG = "[roster-sync]"

ACTION_WORDS = {"create": "add", "update": "update", "delete": "remove", "unchanged": "no change", "none": ""}


def _week_label(roster: dict) -> str:
    a, b = date.fromisoformat(roster["week_start"]), date.fromisoformat(roster["week_end"])
    return f"{a:%a %-d %b} to {b:%a %-d %b %Y}"


def _rows(proposal: dict) -> list[tuple[str, str, str, str]]:
    plan = {p["date"]: p["action"] for p in proposal.get("plan") or []}
    rows = []
    for d in proposal["roster"]["days"]:
        day = date.fromisoformat(d["date"])
        shift = f"{d['start']}–{d['end']}" if d["start"] else "OFF"
        extra = "; ".join(x for x in (d.get("note"), "\U0001F9F9 Office cleaning" if d["office_cleaning"] else None) if x)
        rows.append((f"{day:%a %-d %b}", shift, extra, ACTION_WORDS.get(plan.get(d["date"], ""), "")))
    return rows


def proposal_message(proposal: dict) -> tuple[str, str, str]:
    """(subject, plain text, html) for a proposal."""
    roster = proposal["roster"]
    shifts = sum(1 for d in roster["days"] if d["start"])
    llm = roster["source"] == "llm"
    subject = f"{TAG} Roster {_week_label(roster)}: {shifts} shifts, reply YES to add to calendar"
    plan = proposal.get("plan")
    counts = {}
    for p in plan or []:
        counts[p["action"]] = counts.get(p["action"], 0) + 1
    changes = ", ".join(f"{n} to {ACTION_WORDS[k]}" for k, n in counts.items() if k in ("create", "update", "delete"))
    plan_line = (f"Calendar changes: {changes or 'none, the calendar already matches'}." if plan is not None
                 else "Calendar not checked (iCloud not configured or unreachable).")
    warn = [f"⚠ LLM-extracted: the parser couldn't read this roster. Check every line against the email."] if llm else []
    warn += [f"Warning: {w}" for w in proposal.get("warnings") or []]
    footer = [plan_line, "",
              f"Reply YES to add these to \"{proposal.get('calendar', 'Work – Mode Rentals')}\", or NO to ignore them.",
              f"Proposal {proposal['id']} (from \"{roster.get('subject') or 'roster email'}\")"]

    rows = _rows(proposal)
    text = "\n".join([f"Roster for {_week_label(roster)} ({'LLM-extracted' if llm else 'parsed'}):", "", *warn,
                      *(f"  {d:<12} {s:<12} {x}" + (f"  [{a}]" if a else "") for d, s, x, a in rows), "", *footer]) + "\n"

    td = 'style="padding:4px 10px;border-bottom:1px solid #ddd"'
    body_rows = "".join(
        f"<tr><td {td}>{html.escape(d)}</td><td {td}><b>{html.escape(s)}</b></td>"
        f"<td {td}>{html.escape(x)}</td><td {td}>{html.escape(a)}</td></tr>" for d, s, x, a in rows)
    html_body = (
        f"<p>Roster for <b>{html.escape(_week_label(roster))}</b> "
        f"({'<b style=\"color:#b45309\">LLM-extracted</b>' if llm else 'parsed'}):</p>"
        + "".join(f"<p style=\"color:#b45309\">{html.escape(w)}</p>" for w in warn)
        + '<table style="border-collapse:collapse;font-family:sans-serif">'
        f'<tr><th align="left" {td}>Day</th><th align="left" {td}>Shift</th><th align="left" {td}>Notes</th>'
        f'<th align="left" {td}>Calendar</th></tr>{body_rows}</table>'
        + "".join(f"<p>{html.escape(line)}</p>" for line in footer if line)
    )
    return subject, text, html_body


def failure_message(meta: dict) -> tuple[str, str]:
    """(subject, plain text) when the parser couldn't read a roster."""
    subject = f"{TAG} Couldn't read roster: {meta.get('subject') or 'roster email'}"
    text = (f"roster-sync couldn't parse the roster email \"{meta.get('subject')}\".\n\n"
            f"Reason: {meta.get('error')}\n\n"
            "Reply READ IT and Hermes will read the table itself and send you the shifts to check. "
            "Those results will be marked LLM-extracted.\n\n"
            f"Reference: needs-llm {meta['key']}\n")
    return subject, text


class Mailer:
    def __init__(self, settings: Settings):
        settings.require("MAILBOX_ADDRESS", "MAILBOX_APP_PASSWORD")
        self.s = settings

    def send(self, subject: str, text: str, html_body: str | None = None, to: str | None = None) -> str:
        msg = EmailMessage()
        addr = self.s.get("MAILBOX_ADDRESS")
        msg["From"] = formataddr(("Hermes (roster-sync)", addr))
        msg["To"] = to or self.s.notify_to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=addr.rpartition("@")[2])
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(text)
        if html_body:
            msg.add_alternative(f"<html><body>{html_body}</body></html>", subtype="html")
        host, port = self.s.get("SMTP_HOST", "smtp.gmail.com"), int(self.s.get("SMTP_PORT", "587"))
        ctx = ssl.create_default_context()
        if port == 465:
            smtp = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
        else:
            smtp = smtplib.SMTP(host, port, timeout=30)
            smtp.starttls(context=ctx)
        with smtp:
            smtp.login(addr, self.s.get("MAILBOX_APP_PASSWORD"))
            smtp.send_message(msg)
        return msg["Message-ID"]
