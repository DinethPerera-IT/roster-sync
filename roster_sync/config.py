"""Settings from the repo's .env file (chmod 600) plus environment variables.

Environment variables override the file, so systemd's Environment= or a one-off
`ICLOUD_USERNAME=... roster-sync ...` both work. Secrets are never printed.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_ENV = REPO / ".env"
PREFIXES = ("ICLOUD_", "CALDAV_", "MAILBOX_", "IMAP_", "SMTP_", "ROSTER_", "NOTIFY_", "ALLOWED_", "AUTHSERV_",
            "ARC_", "EXCHANGE_", "STATE_")


class ConfigError(Exception):
    """Missing or unsafe configuration."""


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; refuses a file other users can read."""
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(f"{path} is readable by other users (mode {stat.filemode(mode)}); run: chmod 600 {path}")
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _addresses(value: str) -> frozenset[str]:
    return frozenset(a.strip().lower() for a in value.split(",") if a.strip())


@dataclass
class Settings:
    env_path: Path
    values: dict = field(repr=False)

    @classmethod
    def load(cls, env_path: Path | None = None) -> "Settings":
        env_path = Path(env_path or os.environ.get("ROSTER_SYNC_ENV") or DEFAULT_ENV)
        values = read_env_file(env_path) if env_path.exists() else {}
        values.update({k: v for k, v in os.environ.items() if k.startswith(PREFIXES)})
        return cls(env_path, values)

    def get(self, key: str, default: str = "") -> str:
        return (self.values.get(key) or default).strip()

    def require(self, *keys: str) -> None:
        missing = [k for k in keys if not self.get(k)]
        if missing:
            raise ConfigError(f"missing {', '.join(missing)} (set them in {self.env_path})")

    # --- roster + people
    @property
    def roster_name(self) -> str:
        return self.get("ROSTER_NAME", "Dineth")

    @property
    def roster_senders(self) -> frozenset[str]:
        return _addresses(self.get("ROSTER_SENDERS"))

    @property
    def allowed_users(self) -> frozenset[str]:
        return _addresses(self.get("ALLOWED_USERS"))

    @property
    def notify_to(self) -> str:
        """Where proposals are emailed: NOTIFY_TO, else the first allowed user."""
        return self.get("NOTIFY_TO").lower() or min(self.allowed_users, default="")

    # --- mail
    @property
    def authserv_id(self) -> str:
        return self.get("AUTHSERV_ID", "mx.google.com").lower()

    @property
    def arc_sealer(self) -> str:
        return self.get("ARC_SEALER", "google.com").lower()

    @property
    def has_icloud(self) -> bool:
        return bool(self.get("ICLOUD_USERNAME") and self.get("ICLOUD_APP_PASSWORD"))

    # --- paths
    @property
    def exchange_dir(self) -> Path:
        return Path(self.get("EXCHANGE_DIR") or REPO / "exchange")

    @property
    def state_dir(self) -> Path:
        return Path(self.get("STATE_DIR") or REPO / "state")
