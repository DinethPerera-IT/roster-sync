"""Decide whether an email really is a roster from a trusted sender.

The From: header is attacker-controlled. The only trustworthy signal is the topmost
Authentication-Results header written by our own receiving server (Gmail: authserv-id
"mx.google.com"); anything below it, or with another authserv-id, may have been written by
the sender. A message is accepted when one of these holds:

  direct         From is a roster sender and Gmail says dmarc=pass for that domain
  auto-forwarded From is a roster sender, Gmail says arc=pass, and the newest ARC set was
                 sealed by google.com and records dmarc=pass for that domain (a Gmail filter
                 forward breaks SPF, so the top-level DMARC result can fail)
  forwarded      From is one of my own addresses and Gmail says dmarc=pass for it
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from email.message import Message
from email.utils import parseaddr

_METHOD = re.compile(r"^\s*([a-z0-9_-]+)\s*=\s*([a-z]+)", re.IGNORECASE)
_PROP = re.compile(r'([a-z][a-z0-9_.-]*)\s*=\s*("[^"]*"|[^\s;]+)', re.IGNORECASE)
_TAG = re.compile(r"^\s*([a-z]+)\s*=\s*(.*?)\s*$", re.IGNORECASE | re.DOTALL)


@dataclass
class Verdict:
    ok: bool
    kind: str     # direct | auto-forwarded | forwarded | rejected
    reason: str
    sender: str


def _split(text: str) -> list[str]:
    """Split on ';' outside quotes and (comments); comments are dropped."""
    parts, buf, depth, quoted = [], [], 0, False
    for ch in text:
        if quoted:
            buf.append(ch)
            quoted = ch != '"'
        elif ch == '"' and depth == 0:
            buf.append(ch)
            quoted = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth:
            continue
        elif ch == ";":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return [" ".join(p.split()) for p in parts if p.strip()]


def parse_auth_results(value: str) -> tuple[str, list[tuple[str, str, dict]]]:
    """'mx.google.com; dkim=pass header.i=@x; dmarc=pass header.from=y' ->
    ('mx.google.com', [('dkim', 'pass', {...}), ('dmarc', 'pass', {'header.from': 'y'})])."""
    clauses = _split(str(value))
    if not clauses:
        return "", []
    authserv = clauses[0].split()[0].lower() if clauses[0].split() else ""
    results = []
    for clause in clauses[1:]:
        if m := _METHOD.match(clause):
            props = {k.lower(): v.strip('"').lower() for k, v in _PROP.findall(clause[m.end():])}
            results.append((m.group(1).lower(), m.group(2).lower(), props))
    return authserv, results


def _tags(value: str) -> dict[str, str]:
    return {m.group(1).lower(): m.group(2) for part in str(value).split(";") if (m := _TAG.match(part))}


def _dmarc_pass(results, domain: str) -> bool:
    dmarc = [(r, p) for method, r, p in results if method == "dmarc"]
    return len(dmarc) == 1 and dmarc[0][0] == "pass" and dmarc[0][1].get("header.from", domain) == domain


def _newest_arc(msg: Message, authserv_id: str, sealer: str) -> tuple[list, str]:
    """Results recorded in the newest ARC set, if google.com sealed it; else ([], why)."""
    sets: dict[int, dict] = {}
    for name, kind in (("ARC-Authentication-Results", "aar"), ("ARC-Seal", "seal")):
        for value in msg.get_all(name) or []:
            i_part, _, rest = str(value).partition(";")
            m = re.match(r"\s*i\s*=\s*(\d+)\s*$", i_part)
            if m:
                sets.setdefault(int(m.group(1)), {})[kind] = rest
    if not sets:
        return [], "no ARC headers"
    i = max(sets)
    newest = sets[i]
    if "aar" not in newest or "seal" not in newest:
        return [], f"ARC set i={i} is incomplete"
    if _tags(newest["seal"]).get("d", "").lower() != sealer:
        return [], f"ARC set i={i} was not sealed by {sealer}"
    authserv, results = parse_auth_results(newest["aar"])
    if authserv != authserv_id:
        return [], f"ARC set i={i} results are from {authserv!r}, not {authserv_id}"
    return results, f"ARC i={i}"


def check_sender(msg: Message, roster_senders: frozenset[str], allowed_users: frozenset[str],
                 authserv_id: str = "mx.google.com", arc_sealer: str = "google.com") -> Verdict:
    sender = parseaddr(str(msg.get("From", "")))[1].lower()
    domain = sender.rpartition("@")[2]
    if not sender or not domain:
        return Verdict(False, "rejected", "no usable From address", sender)
    if sender not in roster_senders and sender not in allowed_users:
        return Verdict(False, "rejected", f"{sender} is not a roster sender or an allowed user", sender)

    headers = msg.get_all("Authentication-Results") or []
    if not headers:
        return Verdict(False, "rejected", "no Authentication-Results header", sender)
    authserv, results = parse_auth_results(headers[0])
    if authserv != authserv_id:
        return Verdict(False, "rejected", f"topmost Authentication-Results is from {authserv!r}, not {authserv_id}",
                       sender)

    if _dmarc_pass(results, domain):
        kind = "direct" if sender in roster_senders else "forwarded"
        return Verdict(True, kind, f"dmarc=pass header.from={domain}", sender)

    if sender in roster_senders and any(m == "arc" and r == "pass" for m, r, _ in results):
        arc_results, where = _newest_arc(msg, authserv_id, arc_sealer)
        if _dmarc_pass(arc_results, domain):
            return Verdict(True, "auto-forwarded", f"arc=pass, {where} recorded dmarc=pass header.from={domain}",
                           sender)
        return Verdict(False, "rejected", f"arc=pass but {where}: no dmarc=pass for {domain}", sender)

    summary = ", ".join(f"{m}={r}" for m, r, _ in results) or "no results"
    return Verdict(False, "rejected", f"not authenticated ({summary})", sender)
