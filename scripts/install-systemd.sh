#!/usr/bin/env bash
# Install roster-sync's systemd *user* units (no sudo) and start them.
# User units only keep running while you're logged out if lingering is on:
#   loginctl enable-linger "$USER"     (check: loginctl show-user "$USER" -p Linger)
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)/systemd"
DEST="$HOME/.config/systemd/user"
mkdir -p "$DEST"
for unit in "$SRC"/*.{service,timer,path}; do
  install -m 644 "$unit" "$DEST/"
  echo "installed $(basename "$unit")"
done
systemctl --user daemon-reload
systemctl --user enable --now roster-sync-fetch.timer roster-sync-apply.path
systemctl --user list-timers roster-sync-fetch.timer --no-pager
systemctl --user status roster-sync-apply.path --no-pager | head -5
