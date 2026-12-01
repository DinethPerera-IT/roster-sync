"""Build tests/fixtures/synthetic-roster.eml: a fake roster with the same shape as the real one.

The real roster email has coworkers' names and hours, so it stays out of git (samples/ is
ignored). This fixture copies its structure instead: Outlook "MsoNormal" markup, a 7-column
DATE row, section header and blank spacer rows, non-time cells in other people's rows, an
Office Cleaning row, and a multipart/related > multipart/alternative layout whose plain-text
part drops empty cells (which is why the parser reads the HTML).

Run from the repo root:  python tests/fixtures/build_synthetic.py
"""

import quopri
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.policy import SMTP
from pathlib import Path

OUT = Path(__file__).with_name("synthetic-roster.eml")

DATES = ["07/12/2026", "08/12/2026", "09/12/2026", "10/12/2026", "11/12/2026", "12/12/2026", "13/12/2026"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday (XMAS DO!)", "Saturday", "Sunday"]

# Cells are raw HTML fragments. Dineth's row exercises every format seen in real rosters.
ROWS = [
    ("Branch Manager", [""] * 7),
    ("Morgan", ["Office(Timesheet QC)", "WR/Insurance", "Office", "Office", "Office", "OFF", "OFF"]),
    ("Shift Supervisor", [""] * 7),
    ("Riley", ["OFF", "09:00am-6:00pm", "09:00am-6:00pm", "09:00am-6:00pm", "OFF", "OFF", "OFF"]),
    ("", [""] * 7),
    ("Dineth", [
        "8:00am &#8211; 5:30pm\n",               # en dash entity, trailing newline in the cell
        "OFF",
        "08:30am-5:00pm",                         # leading zero, no spaces
        "9:30am(CBD start) &#8211; 6:30pm",       # note before the dash
        "9:30am - 5:30pm (PM12345)",              # note after, with a space
        "",                                       # blank = no shift
        "7:00am&nbsp;&ndash;&nbsp;4:00pm(fleet training/CSR)",  # nbsp + named entity, note glued on
    ]),
    ("Avery", ["9:30am - 7:00pm", "OFF", "9:30am - 7:00pm(agent review/CSR)", "OFF", "8:30am - 5:30pm", "OFF", "OFF"]),
    ("Quinn", ["", "", "", "Parking PM18470 9pm", "", "", ""]),
    ("Rowan", ["", "", "", "", "", "", "8:30am &#8211; 5:30pm"]),
    ("Grooming Supervisor", [""] * 7),
    ("Harper", ["OFF", "7:30am - 5:00pm", "7:30am - 5:00pm", "7:30am - 5:00pm", "7:30am - 5:00pm", "7:30am - 5:00pm", "OFF"]),
    ("", [""] * 7),
    ("Shuttle Driver/Site maintenance Assistant", [""] * 7),
    ("Emerson", ["08:30am-5:30pm", "08:30am-5:30pm", "OFF", "OFF", "OFF", "OFF", "OFF"]),
    ("Office Cleaning", ["Avery", "Harper", "Riley", "Morgan", "Dineth", "Harper", "Avery"]),
]

TD = ('<td width="161" valign="bottom" style="width:120.5pt;border-top:none;border-left:none;'
      'border-bottom:solid black 1.0pt;border-right:solid black 1.0pt;padding:1.5pt 2.25pt 1.5pt 2.25pt">\n')
SPAN = '<span style="font-family:&quot;Calibri&quot;,sans-serif;color:black">'
EMPTY = '<span style="font-family:&quot;Calibri&quot;,sans-serif"><o:p></o:p></span>'


def cell(html: str, bold: bool = False) -> str:
    inner = f"{SPAN}{html}</span>" if html else ""
    if bold:
        inner = f"<b>{inner}</b>"
    return f'{TD}<p class="MsoNormal">{inner}{EMPTY}</p>\n</td>\n'


def row(label: str, cells: list[str], bold: bool = False) -> str:
    return "<tr>\n" + cell(label, bold=True) + "".join(cell(c, bold) for c in cells) + "</tr>\n"


def build_html() -> str:
    body = row("DATE", DATES, bold=True) + row("Staff Name", WEEKDAYS, bold=True)
    body += "".join(row(name, cells) for name, cells in ROWS)
    return (
        '<html xmlns:o="urn:schemas-microsoft-com:office:office"><head>'
        '<meta http-equiv="Content-Type" content="text/html; charset=us-ascii"></head>'
        '<body lang="EN-NZ"><div class="WordSection1">'
        '<p class="MsoNormal">Hi all,<o:p></o:p></p>'
        '<p class="MsoNormal">Please see the roster for next week below.<o:p></o:p></p>'
        '<table class="MsoNormalTable" border="0" cellspacing="0" cellpadding="0" width="1275" '
        'style="width:956.55pt;border-collapse:collapse">\n<tbody>\n'
        f"{body}</tbody>\n</table>"
        '<p class="MsoNormal"><img width="120" height="40" src="cid:image001.png@01DB0000.00000000"></p>'
        "</div></body></html>"
    )


def build_plain() -> str:
    """Like Outlook's plain-text part: one non-empty cell per line, empty cells dropped."""
    lines = ["Hi all,", "", "Please see the roster for next week below.", ""]
    for label, cells in [("DATE", DATES), ("Staff Name", WEEKDAYS), *ROWS]:
        lines += [c for c in [label, *cells] if c.strip()]
    return "\n".join(lines) + "\n"


def build() -> bytes:
    # Same nesting as the real email: related > [alternative > (plain, html), png]
    alt = MIMEMultipart("alternative")
    for text, subtype in ((build_plain(), "plain"), (build_html(), "html")):
        part = MIMEText(text, subtype, "us-ascii")
        del part["Content-Transfer-Encoding"]
        part.set_payload(quopri.encodestring(text.encode("ascii")).decode("ascii"))
        part["Content-Transfer-Encoding"] = "quoted-printable"
        alt.attach(part)
    # A tiny valid PNG standing in for the signature logo.
    png = MIMEImage(bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"), "png")
    png.add_header("Content-ID", "<image001.png@01DB0000.00000000>")
    png.add_header("Content-Disposition", "inline", filename="image001.png")

    msg = MIMEMultipart("related", _subparts=[alt, png])
    msg["Authentication-Results"] = (
        "mx.google.com; dkim=pass header.i=@example.onmicrosoft.com header.s=selector2 header.b=AbCdEfGh; "
        "spf=pass (google.com: domain of roster@example.com designates 192.0.2.10 as permitted sender) "
        "smtp.mailfrom=roster@example.com; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=example.com"
    )
    msg["From"] = "Roster Manager <roster@example.com>"
    msg["To"] = "Roster Manager <roster@example.com>"
    msg["Subject"] = "Roster 7th Dec 2026 - 13th Dec 2026 Auckland"
    msg["Date"] = "Fri, 04 Dec 2026 05:05:23 +0000"
    msg["Message-ID"] = "<synthetic-roster-2026-12-07@example.com>"
    msg.set_boundary("----=_roster_related")
    alt.set_boundary("----=_roster_alternative")
    return msg.as_bytes(policy=SMTP)


if __name__ == "__main__":
    OUT.write_bytes(build())
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
