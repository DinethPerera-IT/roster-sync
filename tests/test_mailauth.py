"""Tests for roster_sync.mailauth: who may send a roster, and how that's proven."""

import email
import email.policy
from pathlib import Path

import pytest

from roster_sync.mailauth import check_sender, parse_auth_results

ROSTER = frozenset({"roster@example.com"})
ME = frozenset({"me@gmail.com", "work@example.org"})
REAL_SAMPLE = Path(__file__).resolve().parent.parent / "samples" / "roster-sample.eml"

GOOD_AR = ("mx.google.com; dkim=pass header.i=@example.onmicrosoft.com header.s=s2 header.b=x; "
           "spf=pass (google.com: domain of roster@example.com designates 192.0.2.1 as permitted sender) "
           "smtp.mailfrom=roster@example.com; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=example.com")


def msg(frm, *headers):
    lines = [f"{name}: {value}" for name, value in headers] + [f"From: {frm}", "Subject: Roster", "", "body"]
    return email.message_from_string("\n".join(lines), policy=email.policy.default)


def test_parse_auth_results_ignores_comments_and_quotes():
    authserv, results = parse_auth_results(
        'mx.google.com; spf=pass (google.com: domain of "a;dmarc=pass"@x designates 1.2.3.4) smtp.mailfrom=a@x; '
        "dmarc=fail (p=NONE; header.from=evil) header.from=example.com")
    assert authserv == "mx.google.com"
    assert [(m, r) for m, r, _ in results] == [("spf", "pass"), ("dmarc", "fail")]
    assert results[1][2] == {"header.from": "example.com"}


def test_direct_from_roster_sender():
    v = check_sender(msg("Boss <roster@example.com>", ("Authentication-Results", GOOD_AR)), ROSTER, ME)
    assert (v.ok, v.kind) == (True, "direct")


@pytest.mark.skipif(not REAL_SAMPLE.exists(), reason="real roster sample is local-only (git-ignored)")
def test_real_sample_is_direct():
    m = email.message_from_bytes(REAL_SAMPLE.read_bytes(), policy=email.policy.default)
    sender = frozenset({m["From"].addresses[0].addr_spec.lower()})
    v = check_sender(m, sender, ME)
    assert (v.ok, v.kind, v.reason) == (True, "direct", f"dmarc=pass header.from={next(iter(sender)).split('@')[1]}")


def test_forwarded_by_me():
    ar = "mx.google.com; dkim=pass header.i=@gmail.com; spf=pass smtp.mailfrom=me@gmail.com; dmarc=pass header.from=gmail.com"
    v = check_sender(msg("Me <me@gmail.com>", ("Authentication-Results", ar)), ROSTER, ME)
    assert (v.ok, v.kind) == (True, "forwarded")


def test_auto_forwarded_via_arc():
    top = ("mx.google.com; dkim=pass header.i=@example.onmicrosoft.com; arc=pass (i=3 spf=pass dmarc=pass "
           "fromdomain=example.com); spf=pass smtp.mailfrom=me+caf_=hermes=gmail.com@gmail.com; "
           "dmarc=fail (p=NONE) header.from=example.com")
    m = msg("roster@example.com",
            ("Authentication-Results", top),
            ("ARC-Seal", "i=3; a=rsa-sha256; t=1; cv=pass; d=google.com; s=arc-1; b=x"),
            ("ARC-Authentication-Results", "i=3; mx.google.com; spf=pass smtp.mailfrom=roster@example.com; "
                                           "dmarc=pass (p=NONE) header.from=example.com"),
            ("ARC-Seal", "i=1; a=rsa-sha256; d=microsoft.com; cv=none; b=y"),
            ("ARC-Authentication-Results", "i=1; mx.microsoft.com 1; dmarc=pass header.from=example.com"))
    v = check_sender(m, ROSTER, ME)
    assert (v.ok, v.kind) == (True, "auto-forwarded")
    assert "ARC i=3" in v.reason


def test_arc_sealed_by_someone_else_is_rejected():
    top = "mx.google.com; arc=pass (i=2); dmarc=fail header.from=example.com"
    m = msg("roster@example.com",
            ("Authentication-Results", top),
            ("ARC-Seal", "i=2; a=rsa-sha256; cv=pass; d=evil.example; s=x; b=x"),
            ("ARC-Authentication-Results", "i=2; mx.google.com; dmarc=pass header.from=example.com"))
    v = check_sender(m, ROSTER, ME)
    assert not v.ok and "not sealed by google.com" in v.reason


@pytest.mark.parametrize("frm, ar, why", [
    ("roster@example.com", GOOD_AR.replace("dmarc=pass", "dmarc=fail"), "not authenticated"),
    ("roster@example.com", "evil.example; dmarc=pass header.from=example.com", "not mx.google.com"),
    ("roster@example.com", None, "no Authentication-Results"),
    ("stranger@example.net", GOOD_AR, "not a roster sender"),
    ("roster@example.com", GOOD_AR.replace("header.from=example.com", "header.from=other.example"), "not authenticated"),
    ("roster@example.com", GOOD_AR + "; dmarc=pass header.from=example.com", "not authenticated"),  # two dmarc clauses
])
def test_rejections(frm, ar, why):
    headers = [("Authentication-Results", ar)] if ar else []
    v = check_sender(msg(frm, *headers), ROSTER, ME)
    assert not v.ok and why in v.reason


def test_only_topmost_header_counts():
    forged_below = msg("roster@example.com",
                       ("Authentication-Results", "mx.google.com; spf=fail smtp.mailfrom=x@evil; dmarc=fail header.from=example.com"),
                       ("Authentication-Results", GOOD_AR))
    assert not check_sender(forged_below, ROSTER, ME).ok
