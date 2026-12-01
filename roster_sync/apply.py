"""Apply approved proposals to the calendar. Runs on the host when exchange/approvals/ changes.

An approval (written by Hermes after I reply YES) names a proposal file and the sha256 of its
exact bytes. apply re-reads that file, checks the hash (so nothing can change between my YES
and the write), validates the roster again, forces source=llm for anything under
llm-proposals/, writes the calendar, then records results/<week>.json and removes the
approval. The approval is always removed, even on failure, so the path unit doesn't loop;
Hermes can approve again after fixing the cause.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import caldav_writer, events, exchange
from .config import ConfigError, Settings


def process_approval(path: Path, ex: Path, calendar_factory, today=None) -> dict:
    result = {"approval": path.name, "status": "error", "finished": None}
    week = path.stem
    try:
        approval = json.loads(path.read_text())
        if not isinstance(approval, dict):
            raise ValueError("approval must be a JSON object")
        result["approval"] = {k: str(approval.get(k))[:200] for k in ("proposal", "sha256", "approved_at", "approved_by")}
        ref = str(approval.get("proposal", ""))
        if not exchange.PROPOSAL_REF.match(ref):
            raise ValueError(f"approval names {ref!r}; expected proposals/<date>.json or llm-proposals/<date>.json")
        if Path(ref).stem != week:
            raise ValueError(f"approval {path.name} names a different week ({ref})")
        body = (ex / ref).read_bytes()
        if exchange.sha256(body) != approval.get("sha256"):
            raise ValueError(f"{ref} changed after it was approved (sha256 mismatch); show it and ask again")
        proposal = json.loads(body)
        roster = dict(proposal["roster"])
        if ref.startswith("llm-proposals/"):
            roster["source"] = "llm"
        roster = events.validate(roster, today=today)
        result.update(proposal=ref, roster_hash=exchange.roster_hash(roster), source=roster["source"],
                      week_start=roster["week_start"], week_end=roster["week_end"])

        calendar = calendar_factory()
        actions = caldav_writer.plan(roster, calendar)
        result["actions"] = [{"date": a.day["date"], "action": a.kind} for a in actions]
        caldav_writer.apply(actions, calendar)
        result["status"] = "ok"
    except caldav_writer.ApplyError as e:
        result.update(status="partial", error=str(e),
                      done=[{"date": a.day["date"], "action": a.kind} for a in e.done])
    except (ValueError, KeyError, TypeError, OSError, events.ValidationError, ConfigError) as e:
        result["error"] = f"{type(e).__name__}: {e}"
    except Exception as e:  # CalDAV/network: type and message only, never request details
        result["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        result["finished"] = exchange.now_iso()
        exchange.write_json(ex / "results" / f"{week}.json", result)
        path.unlink(missing_ok=True)
    return result


def run(s: Settings) -> int:
    ex = s.exchange_dir
    approvals = sorted(p for p in (ex / "approvals").glob("*.json") if exchange.WEEK_FILE.match(p.name))
    if not approvals:
        return 0
    calendar = None

    def factory():
        nonlocal calendar
        calendar = calendar or caldav_writer.CalDAVCalendar(caldav_writer.load_config(settings=s), dry_run=False)
        return calendar

    failed = 0
    for path in approvals:
        r = process_approval(path, ex, factory)
        changes = ", ".join(f"{a['action']} {a['date']}" for a in r.get("actions", []) if a["action"] not in ("none", "unchanged"))
        print(f"roster-sync apply: {path.name}: {r['status']}"
              + (f" ({changes or 'no changes'})" if r["status"] == "ok" else f": {r.get('error')}"))
        failed += r["status"] != "ok"
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run(Settings.load()))
