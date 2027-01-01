#!/usr/bin/env bash
# One VPS sync cycle. Merges remote state, then restarts the gateway only when
# memory or skills changed and Hermes is confirmed idle. Never prints secrets.
set -euo pipefail

SYNC_HOME="${HERMES_SYNC_HOME:-$HOME/.hermes-sync}"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
APP_DIR="$SYNC_HOME/app"
RESTART_MODE="${HERMES_SYNC_RESTART:-idle}"

SYNC_CMD=(
  python3 "$APP_DIR/scripts/sync/hermes_sync.py"
  --home "$HERMES_HOME_DIR"
  --instance aria
  --state-dir "$SYNC_HOME"
  --ssh-key "$SYNC_HOME/deploy_key"
  --repo "${HERMES_STATE_REPO:-git@github.com:newtotally12/hermes-state.git}"
  --idle-pause
)
if command -v ionice >/dev/null 2>&1; then
  ionice -c3 nice -n 10 "${SYNC_CMD[@]}"
else
  nice -n 10 "${SYNC_CMD[@]}"
fi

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

# idle: 1 confirmed idle, 0 busy, empty if status could not be read.
IDLE=$(HERMES_HOME_DIR="$HERMES_HOME_DIR" APP_DIR="$APP_DIR" python3 - << 'PY'
import json, os, subprocess, sys, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["APP_DIR"]) / "scripts" / "sync"))
from hermes_sync import status_ports

home = Path(os.environ["HERMES_HOME_DIR"])
body = ""
for port in status_ports(home):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as response:
            body = response.read().decode("utf-8", "replace")
            break
    except Exception:
        continue
if not body:
    raise SystemExit
try:
    data = json.loads(body)
except json.JSONDecodeError:
    raise SystemExit
busy = data.get("gateway_busy") is True or int(data.get("active_agents") or 0) > 0
print("0" if busy else "1")
PY
)

if [ "$IDLE" = "1" ] && command -v hermes >/dev/null 2>&1; then
  hermes gateway restart
  echo "[sync] Restarted Hermes gateway after idle memory/skill merge."
elif [ "$IDLE" = "0" ]; then
  echo "[sync] Memory or skills changed; gateway restart skipped because Hermes is busy."
fi
