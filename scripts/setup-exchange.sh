#!/usr/bin/env bash
# Create exchange/ (shared with the Hermes container) with the right permissions.
#
#   host-only writable : proposals/ needs-llm/ results/   (owner dinashomelab, others read-only)
#   Hermes writable    : llm-proposals/ approvals/       (ACL: UID 10000 = container user "hermes")
#
# Safe to re-run. Needs no sudo: these are your own directories.
set -euo pipefail
HERMES_UID="${HERMES_UID:-10000}"
EX="$(cd "$(dirname "$0")/.." && pwd)/exchange"

mkdir -p "$EX"/{proposals,needs-llm,results,llm-proposals,approvals}
chmod 755 "$EX" "$EX"/{proposals,needs-llm,results}
chmod 775 "$EX"/{llm-proposals,approvals}

for d in llm-proposals approvals; do
  # Hermes may create files here; files it creates stay readable and removable by you.
  setfacl -m "u:${HERMES_UID}:rwx" "$EX/$d"
  setfacl -d -m "u:${HERMES_UID}:rwx,u:$(id -un):rwx" "$EX/$d"
done

echo "exchange ready at $EX"
getfacl -p "$EX/approvals" 2>/dev/null | sed 's/^/  /'
