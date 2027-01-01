#!/usr/bin/env bash
# Idempotent VPS installer for Hermes state sync.
# Prints only the age public key and the deploy public key.
set -euo pipefail

REPO_RAW="${HERMES_AGENT_RAW:-https://raw.githubusercontent.com/newtotally12/hermes-agent/main}"
SYNC_HOME="${HERMES_SYNC_HOME:-$HOME/.hermes-sync}"
APP_DIR="$SYNC_HOME/app"

need_cmd() {
  command -v "$1" >/dev/null 2>&1
}

if ! need_cmd age || ! need_cmd git || ! need_cmd zstd || ! need_cmd python3; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq age git zstd python3 curl
fi

mkdir -p "$SYNC_HOME" "$APP_DIR/scripts/sync" "$APP_DIR/scripts/runner"
chmod 700 "$SYNC_HOME"

fetch() {
  local rel="$1"
  curl -fsSL "$REPO_RAW/$rel" -o "$APP_DIR/$rel"
}

fetch scripts/sync/hermes_sync.py
fetch scripts/sync/hermes_merge.py
fetch scripts/sync/vps_cycle.sh
fetch scripts/runner/import_legacy.py
chmod 755 "$APP_DIR/scripts/sync/vps_cycle.sh"

if [ ! -f "$SYNC_HOME/age.key" ]; then
  age-keygen -o "$SYNC_HOME/age.key" >/dev/null
  chmod 600 "$SYNC_HOME/age.key"
fi
AGE_PUBLIC=$(age-keygen -y "$SYNC_HOME/age.key")

if [ ! -f "$SYNC_HOME/deploy_key" ]; then
  ssh-keygen -t ed25519 -N "" -f "$SYNC_HOME/deploy_key" -C "hermes-sync-aria" >/dev/null
  chmod 600 "$SYNC_HOME/deploy_key"
fi

UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/hermes-sync.service" << EOF
[Unit]
Description=Hermes two-instance state sync

[Service]
Type=oneshot
Nice=10
CPUQuota=50%
TimeoutStartSec=15min
Environment=HERMES_SYNC_HOME=$SYNC_HOME
Environment=HERMES_HOME=${HERMES_HOME:-$HOME/.hermes}
ExecStart=$APP_DIR/scripts/sync/vps_cycle.sh
EOF

cat > "$UNIT_DIR/hermes-sync.timer" << 'EOF'
[Unit]
Description=Run Hermes state sync every 4 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=4min
Persistent=true

[Install]
WantedBy=timers.target
EOF

ensure_user_bus() {
  local err
  err=$(mktemp)
  if systemctl --user show-environment >/dev/null 2>"$err"; then
    rm -f "$err"
    return 0
  fi
  if grep -q "Failed to connect to bus" "$err"; then
    export XDG_RUNTIME_DIR="/run/user/$(id -u)"
    export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
    rm -f "$err"
    systemctl --user show-environment >/dev/null
    return 0
  fi
  cat "$err" >&2
  rm -f "$err"
  return 1
}

ensure_user_bus
systemctl --user daemon-reload
systemctl --user enable hermes-sync.timer
systemctl --user restart hermes-sync.timer

echo "HERMES_SYNC_AGE_PUBLIC_KEY=${AGE_PUBLIC}"
echo "HERMES_SYNC_DEPLOY_PUBLIC_KEY=$(cat "$SYNC_HOME/deploy_key.pub")"
echo "Add the age public key to recipients.txt on hermes-state main."
echo "Add the deploy public key as a write deploy key on newtotally12/hermes-state."
echo "If this user has no lingering systemd session, run: sudo loginctl enable-linger $USER"
