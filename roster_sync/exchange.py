"""The exchange/ folder shared with Hermes (mounted in the container at /opt/data/roster-sync).

  proposals/      host writes   parser proposals, one per week (<week_start>.json)
  needs-llm/      host writes   the table grid of a roster the parser couldn't read
  results/        host writes   what apply did for each approval
  llm-proposals/  Hermes writes LLM-extracted proposals (apply forces source=llm)
  approvals/      Hermes writes "YES" records naming a proposal file and its sha256

File permissions enforce the split: only llm-proposals/ and approvals/ carry an ACL that lets
the container user (UID 10000) write. See scripts/setup-exchange.sh.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HOST_DIRS = ("proposals", "needs-llm", "results")
AGENT_DIRS = ("llm-proposals", "approvals")
WEEK_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")
PROPOSAL_REF = re.compile(r"^(proposals|llm-proposals)/\d{4}-\d{2}-\d{2}\.json$")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(ex: Path) -> None:
    for d in HOST_DIRS + AGENT_DIRS:
        (ex / d).mkdir(parents=True, exist_ok=True)


def write_json(path: Path, data) -> bytes:
    """Atomic write (temp file + rename) so readers never see a half-written file."""
    body = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return body


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def roster_hash(roster: dict) -> str:
    """Identity of a roster's content (days + week), ignoring email metadata."""
    core = {k: roster[k] for k in ("week_start", "week_end", "days")}
    return sha256(json.dumps(core, sort_keys=True).encode())[:16]


def applied_ok(ex: Path, week: str, rhash: str) -> bool:
    result = read_json(ex / "results" / f"{week}.json")
    return bool(result and result.get("status") == "ok" and result.get("roster_hash") == rhash)
