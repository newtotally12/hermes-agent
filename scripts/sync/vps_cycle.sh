#!/usr/bin/env bash
# One VPS sync cycle. Merges remote state, then restarts the gateway only when
# memory or skills changed and Hermes is idle. Never prints secrets.
set -euo pipefail

SYNC_HOME="${HERMES_SYNC_HOME:-$HOME/.hermes-sync}"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
APP_DIR="$SYNC_HOME/app"
RESTART_MODE="${HERMES_SYNC_RESTART:-idle}"

python3 "$APP_DIR/scripts/sync/hermes_sync.py" \
  --home "$HERMES_HOME_DIR" \
  --instance aria \
  --state-dir "$SYNC_HOME" \
  --ssh-key "$SYNC_HOME/deploy_key" \
  --repo "${HERMES_STATE_REPO:-git@github.com:newtotally12/hermes-state.git}"

if [ "$RESTART_MODE" = "off" ]; then
  exit 0
fi

CHANGED=$(python3 - << 'PY'
import json, os
from pathlib import Path
path = Path(os.environ.get("HERMES_SYNC_HOME", str(Path.home() / ".hermes-sync"))) / "last-cycle.json"
if not path.is_file():
    print("no")
    raise SystemExit
data = json.loads(path.read_text())
changed = data.get("changed") or {}
print("yes" if changed.get("skills") or changed.get("memories") else "no")
PY
)
if [ "$CHANGED" != "yes" ]; then
  exit 0
fi

idle=0
for port in ${HERMES_SYNC_PORTS:-8642 9119 9120}; do
  body=$(curl -fsS --max-time 3 "http://127.0.0.1:${port}/api/status" || true)
  if [ -n "$body" ]; then
    idle=$(printf '%s' "$body" | python3 -c 'import json,sys
try:
    data=json.load(sys.stdin)
except Exception:
    print(0); raise SystemExit
busy = data.get("gateway_busy") is True or int(data.get("active_agents") or 0) > 0
print(0 if busy else 1)')
    break
  fi
done

if [ "$idle" = "1" ] && command -v hermes >/dev/null 2>&1; then
  hermes gateway restart
  echo "[sync] Restarted Hermes gateway after idle memory/skill merge."
else
  echo "[sync] Memory or skills changed; gateway restart skipped because Hermes is busy or status was unreadable."
fi
