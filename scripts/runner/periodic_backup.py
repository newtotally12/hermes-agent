#!/usr/bin/env python3
"""Periodic encrypted Hermes backups while the runner container stays up.

Every interval, wait until Hermes is not mid-turn when that is detectable,
snapshot with the SQLite online backup API, and replace this run's
``hermes-state-backup`` artifact. Secrets are never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_INTERVAL = 30 * 60
BUSY_RETRY_SECONDS = 60
BUSY_DEFER_LIMIT = 10 * 60


def _log(message: str) -> None:
    print(f"[periodic-backup] {message}", flush=True)


def hermes_busy(host: str, port: int, token: str) -> tuple[bool, str]:
    """Return (busy, reason). Unreadable status is not treated as a write lock."""

    def get(path: str):
        headers = {"Host": f"127.0.0.1:{port}"}
        if token:
            headers["X-Hermes-Session-Token"] = token
        request = urllib.request.Request(f"http://{host}:{port}{path}", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=4) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            return None

    status = get("/api/status")
    if not isinstance(status, dict):
        return False, "status_unreadable"
    if status.get("gateway_busy") is True or int(status.get("active_agents") or 0) > 0:
        return True, "gateway_busy"
    sessions = get("/api/sessions?limit=50&order=recent")
    rows = sessions.get("sessions") if isinstance(sessions, dict) else None
    if isinstance(rows, list) and any(isinstance(row, dict) and row.get("turn_started_at") for row in rows):
        return True, "session_turn"
    return False, "idle"


def _home_readable(home: Path) -> bool:
    try:
        next(home.iterdir(), None)
        return os.access(home, os.R_OK | os.X_OK)
    except OSError:
        return False


def snapshot(home: Path, out_enc: Path) -> None:
    out_enc.parent.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        str(SCRIPT_DIR / "state_backup.py"),
        "backup",
        "--live",
        "--home",
        str(home),
        "--out",
        str(out_enc),
    ]
    if not _home_readable(home):
        command = ["sudo", "-E", *command]
    subprocess.run(command, check=True)
    if not _home_readable(out_enc.parent) or not os.access(out_enc, os.R_OK):
        subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", str(out_enc)], check=True)
    if not out_enc.is_file() or out_enc.stat().st_size == 0:
        raise RuntimeError("periodic backup produced no encrypted archive")


def upload_and_prune(archive: Path, artifact_name: str) -> None:
    node = os.environ.get("HERMES_ARTIFACT_NODE", "node")
    uploader = os.environ.get(
        "HERMES_ARTIFACT_UPLOADER",
        str(SCRIPT_DIR / "upload_artifact.mjs"),
    )
    subprocess.run(
        [node, uploader, "--file", str(archive), "--name", artifact_name, "--replace", "--retention-days", "90"],
        check=True,
    )
    repo = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or ""
    if not repo or not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        _log("Skipping artifact prune; GH_TOKEN or repository is unset.")
        return
    listed = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repo}/actions/artifacts?name={artifact_name}&per_page=100",
            "--jq",
            "[.artifacts[] | select(.expired == false)] | sort_by(.created_at) | reverse | .[3:] | .[].id",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    for artifact_id in listed.stdout.split():
        _log(f"Deleting old backup artifact id={artifact_id}")
        subprocess.run(
            ["gh", "api", "-X", "DELETE", f"repos/{repo}/actions/artifacts/{artifact_id}"],
            check=False,
        )


def wait_until_idle(host: str, port: int, token: str, stop_file: Path | None) -> None:
    deadline = time.monotonic() + BUSY_DEFER_LIMIT
    while True:
        if stop_file and stop_file.exists():
            return
        busy, reason = hermes_busy(host, port, token)
        if not busy:
            if reason == "status_unreadable":
                _log("Hermes status unreadable; taking a consistent SQLite snapshot anyway.")
            return
        if time.monotonic() >= deadline:
            _log(f"Hermes still busy ({reason}) after deferral; taking a consistent SQLite snapshot.")
            return
        _log(f"Hermes busy ({reason}); deferring snapshot.")
        time.sleep(BUSY_RETRY_SECONDS)


def run_once(home: Path, out_enc: Path, artifact_name: str, upload: bool, host: str, port: int) -> None:
    token = (os.environ.get("HERMES_DASHBOARD_SESSION_TOKEN") or "").strip()
    wait_until_idle(host, port, token, None)
    snapshot(home, out_enc)
    _log(f"Snapshot ready: {out_enc.stat().st_size} bytes")
    if upload:
        upload_and_prune(out_enc, artifact_name)


def run_loop(args: argparse.Namespace) -> None:
    stop_file = args.stop_file
    _log(f"Loop started; interval {args.interval}s")
    next_due = time.monotonic() + args.interval
    while True:
        if stop_file and stop_file.exists():
            _log("Stop requested.")
            return
        now = time.monotonic()
        if now < next_due:
            time.sleep(min(5, next_due - now))
            continue
        try:
            token = (os.environ.get("HERMES_DASHBOARD_SESSION_TOKEN") or "").strip()
            wait_until_idle(args.host, args.port, token, stop_file)
            if stop_file and stop_file.exists():
                _log("Stop requested.")
                return
            snapshot(args.home, args.out)
            _log(f"Snapshot ready: {args.out.stat().st_size} bytes")
            if not args.no_upload:
                upload_and_prune(args.out, args.artifact_name)
        except Exception as exc:  # periodic failure must not stop the runner
            _log(f"Periodic backup failed: {type(exc).__name__}")
        next_due = time.monotonic() + args.interval


def main() -> None:
    parser = argparse.ArgumentParser(description="Periodic live Hermes state backup")
    parser.add_argument("mode", choices=("once", "loop"))
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL)
    parser.add_argument("--stop-file", type=Path, default=None)
    parser.add_argument("--artifact-name", default="hermes-state-backup")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9120)
    parser.add_argument("--no-upload", action="store_true")
    args = parser.parse_args()
    if args.mode == "once":
        run_once(args.home, args.out, args.artifact_name, not args.no_upload, args.host, args.port)
    else:
        run_loop(args)


if __name__ == "__main__":
    main()
