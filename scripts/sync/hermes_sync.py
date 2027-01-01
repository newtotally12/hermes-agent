#!/usr/bin/env python3
"""Pull, merge, and publish encrypted Hermes state for one instance.

Snapshots live on the ``state`` branch of the private state repo. Each publish
rebuilds that branch as a single orphan commit containing every instance's
current snapshot. Secrets, decrypted archives, config.yaml, .env, and auth.json
are never printed or synced.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
from pathlib import Path

SYNC_DIR = Path(__file__).resolve().parent
RUNNER_DIR = SYNC_DIR.parent / "runner"
if str(SYNC_DIR) not in sys.path:
    sys.path.insert(0, str(SYNC_DIR))
if str(RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNER_DIR))

from hermes_merge import (  # noqa: E402
    ImportSummary,
    _hash_tree,
    copy_sqlite_file,
    copy_synced_tree,
    is_copyable_file,
    is_real_dir,
    merge_shared_tree,
    skip_sync_name,
)

MAX_SNAPSHOT_BYTES = 95 * 1024 * 1024
ZSTD_LEVEL = "3"
VPS_INTERVAL_SEC = 4 * 60
VPS_REMOTE_CHECK_SEC = 30 * 60
TOMBSTONE_TTL_SEC = 90 * 24 * 60 * 60
TOMBSTONE_NAME = ".hermes-session-sync.json"
SNAPSHOT_NAMES = ("memories", "skills", "cron", "sessions", "course", "SOUL.md", "profile.yaml", "state.db")
STATE_BRANCH = "state"
MAIN_BRANCH = "main"


def log(message: str) -> None:
    print(f"[sync] {message}", flush=True)


def redact(text: str, env: dict | None = None) -> str:
    redacted = text or ""
    source = env or os.environ
    for key in ("STATE_REPO_TOKEN", "STATE_AGE_KEY", "GITHUB_TOKEN", "GH_TOKEN"):
        secret = (source.get(key) or "").strip()
        if secret:
            redacted = redacted.replace(secret, "***")
    redacted = redacted.replace("x-access-token@", "x-access-token:***@")
    return redacted


def _decode_log(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", "replace")


def run(command: list[str], *, cwd: Path | None = None, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    # Capture bytes. Git and age output can include binary blobs; decoding those
    # as UTF-8 raises UnicodeDecodeError before the command result is usable.
    raw = subprocess.run(command, cwd=cwd, env=env, check=False, capture_output=True)
    result = subprocess.CompletedProcess(
        raw.args,
        raw.returncode,
        _decode_log(raw.stdout),
        _decode_log(raw.stderr),
    )
    if check and result.returncode != 0:
        log(f"git command failed ({result.returncode}): {redact(' '.join(command), env)}")
        detail = redact((result.stderr or result.stdout or "").strip(), env)
        if detail:
            log(detail)
        raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class SyncLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.handle:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


def git_env(token: str | None, ssh_key: Path | None) -> dict:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    # actions/checkout writes github.com credentials into the workspace repo.
    # A separate clone must not inherit that header or a global credential helper.
    clean_config = Path(tempfile.gettempdir()) / f"hermes-sync-gitconfig-{os.getpid()}"
    clean_config.write_text("", "utf-8")
    env["GIT_CONFIG_GLOBAL"] = str(clean_config)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_COUNT"] = "2"
    env["GIT_CONFIG_KEY_0"] = "http.extraheader"
    env["GIT_CONFIG_VALUE_0"] = ""
    env["GIT_CONFIG_KEY_1"] = "credential.helper"
    env["GIT_CONFIG_VALUE_1"] = ""
    if ssh_key:
        env["GIT_SSH_COMMAND"] = f"ssh -i {ssh_key} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
    if token:
        askpass = Path(tempfile.gettempdir()) / f"hermes-sync-askpass-{os.getpid()}.sh"
        askpass.write_text("#!/bin/sh\nprintf '%s\\n' \"$STATE_REPO_TOKEN\"\n", "utf-8")
        askpass.chmod(0o700)
        env["HERMES_SYNC_ASKPASS"] = str(askpass)
        env["STATE_REPO_TOKEN"] = token
        env["GIT_ASKPASS"] = str(askpass)
        env["GIT_USERNAME"] = "x-access-token"
    return env


def repo_url(raw: str, token: str | None) -> str:
    if token and raw.startswith("https://github.com/"):
        return "https://x-access-token@" + raw[len("https://") :]
    return raw


def git_cmd(*args: str) -> list[str]:
    return ["git", "-c", "http.extraheader=", "-c", "credential.helper=", *args]


def ensure_clone(url: str, dest: Path, env: dict) -> None:
    if (dest / ".git").is_dir():
        run(git_cmd("remote", "set-url", "origin", url), cwd=dest, env=env)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    # Partial clone: the legacy import blob is about 21 MB and is fetched only when needed.
    # --no-checkout is valid when the default branch exists; hermes-state main does.
    run(git_cmd("clone", "--filter=blob:none", "--no-checkout", url, str(dest)), env=env)


def fetch_branch(repo: Path, branch: str, env: dict) -> str | None:
    result = run(git_cmd("fetch", "origin", branch), cwd=repo, env=env, check=False)
    if result.returncode != 0:
        detail = redact((result.stderr or result.stdout or "").strip(), env)
        log(f"Fetch of {branch} failed: {detail or 'no stderr'}")
        return None
    sha = run(git_cmd("rev-parse", f"origin/{branch}"), cwd=repo, env=env, check=False)
    if sha.returncode != 0:
        return None
    return sha.stdout.strip()


def checkout_paths(repo: Path, ref: str, paths: list[str], dest: Path, env: dict) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    if not paths:
        return
    # checkout writes the blob bytes. Do not pipe `git show` of a .age file through a text decoder.
    run(git_cmd("checkout", ref, "--", *paths), cwd=repo, env=env, check=False)
    for rel in paths:
        source = repo / rel
        if source.exists():
            target = dest / rel
            if source.is_dir():
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(source, target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)


def list_tree(repo: Path, ref: str, prefix: str, env: dict) -> list[str]:
    result = run(git_cmd("ls-tree", "-r", "--name-only", ref, prefix), cwd=repo, env=env, check=False)
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line]


def recipients_digest(keys: list[str]) -> str:
    payload = "\n".join(sorted(keys)) + "\n"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_recipients(repo: Path, ref: str, env: dict) -> list[str]:
    result = run(git_cmd("show", f"{ref}:recipients.txt"), cwd=repo, env=env, check=False)
    if result.returncode != 0:
        raise RuntimeError("recipients.txt is missing on the state repo main branch")
    keys = []
    for line in result.stdout.splitlines():
        item = line.strip()
        if item and not item.startswith("#"):
            keys.append(item)
    if not keys:
        raise RuntimeError("recipients.txt has no age public keys")
    return keys


def write_identity(state_dir: Path) -> Path:
    existing = state_dir / "age.key"
    env_key = (os.environ.get("STATE_AGE_KEY") or "").strip()
    if env_key:
        existing.write_text(env_key + "\n", "utf-8")
        existing.chmod(0o600)
    if not existing.is_file():
        raise RuntimeError("age identity is missing")
    return existing


def age_decrypt(identity: Path, source: Path, dest: Path) -> None:
    result = subprocess.run(
        ["age", "-d", "-i", str(identity), "-o", str(dest), str(source)],
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError("age decrypt failed")


def build_snapshot_tree(home: Path, stage: Path) -> dict[str, int]:
    counts = {"files": 0, "skills": 0, "memory_files": 0, "cron_jobs": 0, "sessions": 0}
    for name in SNAPSHOT_NAMES:
        source = home / name
        dest = stage / name
        if name == "state.db" or source.suffix == ".db":
            if is_copyable_file(source):
                copy_sqlite_file(source, dest)
                counts["files"] += 1
            continue
        if is_real_dir(source):
            copy_synced_tree(source, dest)
        elif is_copyable_file(source):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
    if stage.exists():
        counts["files"] = sum(1 for path in stage.rglob("*") if path.is_file())
    skills = stage / "skills"
    if skills.is_dir():
        counts["skills"] = sum(1 for path in skills.rglob("SKILL.md") if path.is_file())
    memories = stage / "memories"
    if memories.is_dir():
        counts["memory_files"] = sum(1 for path in memories.rglob("*") if path.is_file())
    jobs = stage / "cron" / "jobs.json"
    if jobs.is_file():
        try:
            payload = json.loads(jobs.read_bytes().decode("utf-8"))
            rows = payload.get("jobs", payload) if isinstance(payload, dict) else payload
            counts["cron_jobs"] = len(rows) if isinstance(rows, list) else 0
        except (json.JSONDecodeError, UnicodeDecodeError):
            counts["cron_jobs"] = 0
    db = stage / "state.db"
    if db.is_file():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            counts["sessions"] = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        except sqlite3.DatabaseError:
            counts["sessions"] = 0
        finally:
            conn.close()
    return counts


def _run_pipeline(commands: list[list[str]], *, stdin_path: Path | None = None, stdout_path: Path | None = None) -> None:
    """Run commands with stdout piped to the next stdin. Does not buffer payloads in Python."""
    procs: list[subprocess.Popen] = []
    stdin_handle = stdin_path.open("rb") if stdin_path is not None else None
    stdout_handle = stdout_path.open("wb") if stdout_path is not None else None
    try:
        previous = stdin_handle
        for index, command in enumerate(commands):
            last = index == len(commands) - 1
            proc = subprocess.Popen(
                command,
                stdin=previous,
                stdout=(stdout_handle if stdout_handle is not None else subprocess.DEVNULL) if last else subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            # Close the parent's copy so the next process sees EOF.
            if previous is not None and previous is not stdin_handle:
                previous.close()
            procs.append(proc)
            previous = proc.stdout
        errors = []
        for proc in procs:
            stderr = proc.stderr.read() if proc.stderr is not None else b""
            code = proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
            if code != 0:
                errors.append(_decode_log(stderr).strip() or f"exit {code}")
        if errors:
            raise RuntimeError("snapshot pipeline failed: " + "; ".join(errors))
    finally:
        if stdin_handle is not None:
            stdin_handle.close()
        if stdout_handle is not None:
            stdout_handle.close()
        for proc in procs:
            if proc.stdout is not None and not proc.stdout.closed:
                proc.stdout.close()
            if proc.stderr is not None and not proc.stderr.closed:
                proc.stderr.close()
            if proc.poll() is None:
                proc.kill()


def pack_snapshot(home: Path, work: Path) -> tuple[Path, dict, str]:
    stage = work / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()
    counts = build_snapshot_tree(home, stage)
    tombstone_src = home / TOMBSTONE_NAME
    if tombstone_src.is_file():
        shutil.copy2(tombstone_src, stage / TOMBSTONE_NAME)
    # Hash file bytes, not the tar. Directory mtimes change on every pack.
    content_sha = _hash_tree(stage)
    zst_path = work / "snapshot.tar.zst"
    _run_pipeline(
        [
            ["tar", "-cf", "-", "-C", str(stage), "."],
            ["zstd", f"-{ZSTD_LEVEL}", "-q", "-c"],
        ],
        stdout_path=zst_path,
    )
    return zst_path, counts, content_sha


def _extract_tar_stream(stream, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    with tarfile.open(fileobj=stream, mode="r|*") as tf:
        for member in tf:
            if member.issym() or member.islnk() or not member.isreg():
                continue
            if skip_sync_name(Path(member.name).name):
                continue
            target = (dest / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise RuntimeError("snapshot member escaped destination")
            tf.extract(member, dest)


def extract_snapshot(zst_path: Path, dest: Path) -> None:
    proc = subprocess.Popen(
        ["zstd", "-d", "-q", "-c", str(zst_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    try:
        _extract_tar_stream(proc.stdout, dest)
    finally:
        proc.stdout.close()
        stderr = proc.stderr.read() if proc.stderr is not None else b""
        if proc.stderr is not None:
            proc.stderr.close()
        code = proc.wait()
        if code != 0:
            raise RuntimeError(f"zstd decompress failed: {_decode_log(stderr).strip()}")


def age_encrypt(recipients: list[str], source: Path, dest: Path) -> None:
    command = ["age", "-o", str(dest)]
    for key in recipients:
        command.extend(["-r", key])
    _run_pipeline([command], stdin_path=source)


def encrypt_staged_snapshot(stage: Path, recipients: list[str], dest: Path) -> None:
    command = ["age", "-o", str(dest)]
    for key in recipients:
        command.extend(["-r", key])
    _run_pipeline(
        [
            ["tar", "-cf", "-", "-C", str(stage), "."],
            ["zstd", f"-{ZSTD_LEVEL}", "-q", "-c"],
            command,
        ],
    )


def decrypt_snapshot(identity: Path, source: Path, dest: Path) -> None:
    proc = subprocess.Popen(
        ["age", "-d", "-i", str(identity), "-o", "-", str(source)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    zstd = subprocess.Popen(
        ["zstd", "-d", "-q", "-c"],
        stdin=proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    proc.stdout.close()
    assert zstd.stdout is not None
    try:
        _extract_tar_stream(zstd.stdout, dest)
    finally:
        zstd.stdout.close()
        if zstd.stderr is not None:
            zstd.stderr.close()
        if proc.stderr is not None:
            proc.stderr.close()
        zstd_code = zstd.wait()
        age_code = proc.wait()
        if age_code != 0 or zstd_code != 0:
            raise RuntimeError("age decrypt failed")


def load_state(path: Path) -> dict:
    if not path.is_file():
        return {"merged": {}, "imports": []}
    try:
        data = json.loads(path.read_text("utf-8"))
    except json.JSONDecodeError:
        return {"merged": {}, "imports": []}
    data.setdefault("merged", {})
    data.setdefault("imports", [])
    data.setdefault("skipped_imports", [])
    return data


def save_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", "utf-8")


def publish_state_branch(repo: Path, files: dict[str, Path], env: dict, retries: int = 5) -> str:
    """Replace branch ``state`` with one orphan commit containing ``files``.

    ``files`` maps repo-relative paths to local files. On a non-fast-forward,
    fetch, rebuild, and retry. Returns the pushed commit sha.
    """
    last_error = ""
    for attempt in range(1, retries + 1):
        remote_sha = fetch_branch(repo, STATE_BRANCH, env)
        with tempfile.TemporaryDirectory(prefix="hermes-state-publish-") as tmp:
            tree = Path(tmp) / "tree"
            tree.mkdir()
            if remote_sha:
                names = list_tree(repo, remote_sha, "snapshots", env)
                checkout_paths(repo, remote_sha, names, tree, env)
            for rel, source in files.items():
                target = tree / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            run(git_cmd("checkout", "--orphan", f"publish-{attempt}-{os.getpid()}-{time.time_ns()}"), cwd=repo, env=env)
            run(git_cmd("rm", "-rf", "--ignore-unmatch", "."), cwd=repo, env=env, check=False)
            for path in tree.rglob("*"):
                if path.is_file():
                    dest = repo / path.relative_to(tree)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dest)
            run(git_cmd("add", "-A"), cwd=repo, env=env)
            run(
                git_cmd("-c", "user.name=hermes-sync", "-c", "user.email=hermes-sync@localhost", "commit", "-m", "state snapshot"),
                cwd=repo,
                env=env,
            )
            lease = f"--force-with-lease=refs/heads/{STATE_BRANCH}:{remote_sha or ''}"
            pushed = run(git_cmd("push", lease, "origin", f"HEAD:refs/heads/{STATE_BRANCH}"), cwd=repo, env=env, check=False)
            if pushed.returncode == 0:
                return run(git_cmd("rev-parse", "HEAD"), cwd=repo, env=env).stdout.strip()
            last_error = "non-fast-forward" if "non-fast-forward" in (pushed.stderr + pushed.stdout) or "stale info" in (pushed.stderr + pushed.stdout) else "push failed"
            log(f"State publish retry {attempt}: {last_error}")
    raise RuntimeError(f"could not publish state branch: {last_error}")


def process_imports(repo: Path, main_sha: str, home: Path, identity: Path, state: dict, instance: str, env: dict) -> bool:
    names = [name for name in list_tree(repo, main_sha, "imports", env) if name.endswith(".age")]
    changed = False
    state.setdefault("skipped_imports", [])
    for name in sorted(names):
        import_id = Path(name).name
        if import_id in state["imports"] or import_id in state["skipped_imports"]:
            continue
        with tempfile.TemporaryDirectory(prefix="hermes-import-") as tmp:
            tmp_path = Path(tmp)
            encrypted = tmp_path / "import.age"
            # Stream the blob to disk. capture_output would hold the whole import in RAM.
            with encrypted.open("wb") as handle:
                blob = subprocess.run(
                    git_cmd("show", f"{main_sha}:{name}"),
                    cwd=repo,
                    env=env,
                    stdout=handle,
                    stderr=subprocess.PIPE,
                )
            if blob.returncode != 0:
                raise RuntimeError(f"could not read import {import_id}")
            plain = tmp_path / "import.tar"
            try:
                age_decrypt(identity, encrypted, plain)
            except RuntimeError:
                state["skipped_imports"].append(import_id)
                log(f"Skipping import {import_id}: this instance cannot decrypt it.")
                continue
            extracted = tmp_path / "extracted"
            extracted.mkdir()
            with plain.open("rb") as handle:
                _extract_tar_stream(handle, extracted)
            from import_legacy import _find_root, merge_legacy

            # Runner may add missing .env keys. VPS sync never imports credentials or config.
            merge_legacy(
                _find_root(extracted),
                home,
                include_credentials=(instance == "github"),
                include_config=False,
            )
        state["imports"].append(import_id)
        changed = True
        log(f"Merged import {import_id}")
    return changed


def local_fingerprint(home: Path) -> str:
    """Cheap change token: synced path mtimes/sizes plus state.db data_version."""
    digest = hashlib.sha256()
    names = ("memories", "skills", "cron", "sessions", "course", "SOUL.md", "profile.yaml", "state.db")
    for name in names:
        root = home / name
        if not root.exists():
            digest.update(f"{name}:missing\n".encode())
            continue
        if root.is_dir():
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames.sort()
                for filename in sorted(filenames):
                    path = Path(dirpath) / filename
                    try:
                        info = path.lstat()
                    except OSError:
                        continue
                    rel = path.relative_to(home).as_posix()
                    digest.update(f"{rel}:{info.st_size}:{info.st_mtime_ns}\n".encode())
        else:
            info = root.stat()
            digest.update(f"{name}:{info.st_size}:{info.st_mtime_ns}\n".encode())
    db = home / "state.db"
    if db.is_file():
        for suffix in ("", "-wal", "-shm"):
            path = home / f"state.db{suffix}"
            if path.exists():
                info = path.stat()
                digest.update(f"state.db{suffix}:{info.st_size}:{info.st_mtime_ns}\n".encode())
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                version = conn.execute("PRAGMA data_version").fetchone()[0]
            finally:
                conn.close()
            digest.update(f"data_version:{version}\n".encode())
        except sqlite3.Error:
            digest.update(b"data_version:unreadable\n")
    return digest.hexdigest()


def ls_remote_heads(url: str, env: dict) -> dict[str, str]:
    result = run(
        git_cmd("ls-remote", url, "refs/heads/main", "refs/heads/state"),
        env=env,
        check=False,
    )
    heads: dict[str, str] = {}
    if result.returncode != 0:
        return heads
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("refs/heads/"):
            heads[parts[1][len("refs/heads/") :]] = parts[0]
    return heads


def status_ports(home: Path) -> list[int]:
    """Ports that may serve /api/status, from config.yaml first."""
    ports: list[int] = []
    config = home / "config.yaml"
    text = config.read_text("utf-8", errors="replace") if config.is_file() else ""
    section = ""
    for raw in text.splitlines():
        if raw and not raw.startswith((" ", "\t")) and raw.rstrip().endswith(":"):
            section = raw.split(":", 1)[0].strip()
            continue
        stripped = raw.strip()
        if stripped.startswith("port:"):
            value = stripped.split(":", 1)[1].strip().strip("\"'")
            if value.isdigit() and section in {"webapp", "dashboard", "api_server", "gateway"}:
                ports.append(int(value))
    for fallback in (9120, 9119, 8642):
        if fallback not in ports:
            ports.append(fallback)
    return ports


def _record_vps_cycle(state_dir: Path, local_state: dict, local_state_path: Path, *, remote_checked: bool, published_fingerprint: str | None) -> None:
    now = time.time()
    vps = local_state.get("vps") if isinstance(local_state.get("vps"), dict) else {}
    vps["last_cycle_at"] = now
    if remote_checked:
        vps["last_remote_check"] = now
    if published_fingerprint is not None:
        vps["published_fingerprint"] = published_fingerprint
    local_state["vps"] = vps
    save_state(local_state_path, local_state)
    (state_dir / "last-cycle.json").write_text(json.dumps({"changed": {}}, indent=2) + "\n", "utf-8")


def _vps_idle_exit(args: argparse.Namespace, local_state: dict, local_state_path: Path, url: str, env: dict) -> bool:
    """Return True when this VPS cycle can finish with no network.

    Local fingerprint is computed first. A remote check happens only when local
    content changed, the last remote check is at least 30 minutes old, or the
    wall clock jumped by more than two timer intervals (a pause/resume).
    """
    now = time.time()
    fingerprint = local_fingerprint(args.home)
    vps = local_state.get("vps") if isinstance(local_state.get("vps"), dict) else {}
    last_cycle = vps.get("last_cycle_at")
    last_remote = vps.get("last_remote_check")
    resumed = isinstance(last_cycle, (int, float)) and (now - float(last_cycle)) > (2 * VPS_INTERVAL_SEC)
    local_unchanged = vps.get("published_fingerprint") == fingerprint
    remote_fresh = isinstance(last_remote, (int, float)) and (now - float(last_remote)) < VPS_REMOTE_CHECK_SEC
    if local_unchanged and remote_fresh and not resumed:
        log("Local content unchanged; skipping sync with no network.")
        _record_vps_cycle(args.state_dir, local_state, local_state_path, remote_checked=False, published_fingerprint=None)
        return True
    if local_unchanged and not resumed and remote_fresh:
        return False
    if local_unchanged:
        # Remote check only. Pull later only if the peer heads moved.
        heads = ls_remote_heads(url, env)
        previous = local_state.get("noop") if isinstance(local_state.get("noop"), dict) else {}
        if heads.get("state") == previous.get("state") and heads.get("main") == previous.get("main") and heads.get("state"):
            log("Remote heads unchanged; skipping pull.")
            _record_vps_cycle(args.state_dir, local_state, local_state_path, remote_checked=True, published_fingerprint=None)
            return True
    return False


def _session_ids(home: Path) -> set[str]:
    db = home / "state.db"
    if not db.is_file():
        return set()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return {str(row[0]) for row in conn.execute("SELECT id FROM sessions")}
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def _load_tombstone_state(path: Path) -> dict:
    if not path.is_file():
        return {"known_ids": [], "tombstones": []}
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"known_ids": [], "tombstones": []}
    if not isinstance(data, dict):
        return {"known_ids": [], "tombstones": []}
    data.setdefault("known_ids", [])
    data.setdefault("tombstones", [])
    return data


def _union_tombstones(*groups: list) -> list[dict]:
    merged: dict[str, float] = {}
    cutoff = time.time() - TOMBSTONE_TTL_SEC
    for group in groups:
        for item in group or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            session_id = str(item["id"])
            try:
                deleted_at = float(item.get("deleted_at") or 0)
            except (TypeError, ValueError):
                continue
            if deleted_at < cutoff:
                continue
            previous = merged.get(session_id)
            merged[session_id] = deleted_at if previous is None else min(previous, deleted_at)
    return [{"id": session_id, "deleted_at": merged[session_id]} for session_id in sorted(merged)]


def _save_tombstone_state(home: Path, state_dir: Path, known_ids: set[str], tombstones: list[dict]) -> None:
    payload = {"known_ids": sorted(known_ids), "tombstones": tombstones}
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    for path in (home / TOMBSTONE_NAME, state_dir / TOMBSTONE_NAME):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")


def _session_activity(home: Path, session_id: str) -> float | None:
    db = home / "state.db"
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        row = conn.execute(
            "SELECT COALESCE(last_activity_at, started_at) FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or row[0] is None:
        return None
    return float(row[0])


def delete_chat_session(home: Path, session_id: str) -> bool:
    """Delete one chat through Hermes' session deletion path."""
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    try:
        from persistence_assembly import open_persistence, profile_scope
        from session_retention import after_sessions_removed
    except ImportError:
        from_store = False
    else:
        from_store = True
    if from_store:
        with open_persistence(profile_scope(home=home), eager=True) as store:
            removed = store.sessions.delete(
                session_id,
                refuse_guarded=True,
                media_root=str(home / "media"),
            )
            after_sessions_removed(
                store,
                home,
                removed,
                reason="delete",
                primary=session_id,
                sessions_dir=home / "sessions",
            )
        return bool(removed)
    hermes = shutil.which("hermes")
    if hermes:
        env = os.environ.copy()
        env["HERMES_HOME"] = str(home)
        result = subprocess.run(
            [hermes, "sessions", "delete", session_id, "--yes"],
            env=env,
            capture_output=True,
        )
        return result.returncode == 0
    if shutil.which("docker"):
        image = os.environ.get("HERMES_IMAGE", "nousresearch/hermes-agent:main")
        running = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", "hermes-live"],
            capture_output=True,
            text=True,
        )
        if running.returncode == 0 and running.stdout.strip() == "true":
            command = ["docker", "exec", "-e", "HERMES_HOME=/opt/data", "hermes-live", "hermes", "sessions", "delete", session_id, "--yes"]
        else:
            command = [
                "docker", "run", "--rm",
                "-v", f"{home}:/opt/data",
                "-e", "HERMES_HOME=/opt/data",
                image,
                "hermes", "sessions", "delete", session_id, "--yes",
            ]
        result = subprocess.run(command, capture_output=True)
        return result.returncode == 0
    log(f"Could not delete tombstoned session {session_id}: Hermes deletion path unavailable")
    return False


def apply_tombstones(home: Path, tombstones: list[dict]) -> list[dict]:
    """Delete tombstoned chats unless they were modified locally after deleted_at."""
    kept = []
    present = _session_ids(home)
    for item in tombstones:
        session_id = item["id"]
        if session_id not in present:
            kept.append(item)
            continue
        activity = _session_activity(home, session_id)
        if activity is not None and activity > float(item["deleted_at"]):
            log(f"Kept session modified after deletion: {session_id}")
            continue
        if delete_chat_session(home, session_id):
            log(f"Deleted tombstoned session {session_id}")
            kept.append(item)
        else:
            log(f"Tombstoned session still present: {session_id}")
            kept.append(item)
    return kept


def sync_once(args: argparse.Namespace) -> int:
    state_dir = args.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    token = (os.environ.get("STATE_REPO_TOKEN") or "").strip() or None
    ssh_key = args.ssh_key
    if not token and not ssh_key:
        log("No state repo credentials yet; skipping sync.")
        return 0
    env = git_env(token, ssh_key)
    url = repo_url(args.repo, token)
    repo = state_dir / "repo"
    local_state_path = state_dir / "sync-state.json"
    local_state = load_state(local_state_path)
    if getattr(args, "idle_pause", False) and not args.dry_run:
        if _vps_idle_exit(args, local_state, local_state_path, url, env):
            return 0
    try:
        ensure_clone(url, repo, env)
    except subprocess.CalledProcessError as exc:
        reason = redact((exc.stderr or exc.stdout or str(exc)).strip(), env)
        print(f"::warning::State repo clone failed: {reason}", flush=True)
        return 1 if args.dry_run else 0

    fingerprint = ""
    if not args.dry_run and not getattr(args, "idle_pause", False):
        fingerprint = local_fingerprint(args.home)
        heads = ls_remote_heads(url, env)
        previous_noop = local_state.get("noop") if isinstance(local_state.get("noop"), dict) else {}
        if (
            heads.get("state")
            and previous_noop.get("state") == heads.get("state")
            and previous_noop.get("main") == heads.get("main")
            and previous_noop.get("fingerprint") == fingerprint
        ):
            log("No remote or local changes since the last successful cycle.")
            (state_dir / "last-cycle.json").write_text(
                json.dumps({"changed": {}}, indent=2) + "\n",
                "utf-8",
            )
            return 0

    main_sha = fetch_branch(repo, MAIN_BRANCH, env)
    if not main_sha:
        print("::warning::State repo main branch could not be fetched.", flush=True)
        return 1 if args.dry_run else 0
    state_sha = fetch_branch(repo, STATE_BRANCH, env)
    identity = write_identity(state_dir)
    recipients = read_recipients(repo, main_sha, env)
    if args.dry_run:
        log(f"Dry run: cloned state repo, main={main_sha[:12]}, recipients={len(recipients)}")
        state_sha = fetch_branch(repo, STATE_BRANCH, env)
        if state_sha:
            log(f"Dry run: state branch present at {state_sha[:12]}")
        else:
            log("Dry run: state branch does not exist yet; first publish will create it.")
        identity = write_identity(state_dir)
        probe = subprocess.run(["age-keygen", "-y", str(identity)], capture_output=True, text=True)
        if probe.returncode != 0:
            print("::warning::STATE_AGE_KEY could not be parsed as an age identity.", flush=True)
            return 1
        log("Dry run: age identity parsed; no snapshot was pushed.")
        return 0
    if getattr(args, "idle_pause", False):
        fingerprint = local_fingerprint(args.home)
    pulled_snapshots = None
    pull_tmp = None
    if state_sha:
        snapshot_files = list_tree(repo, state_sha, "snapshots", env)
        pull_tmp = tempfile.TemporaryDirectory(prefix="hermes-pull-")
        pulled_snapshots = Path(pull_tmp.name) / "pulled"
        checkout_paths(repo, state_sha, snapshot_files, pulled_snapshots, env)
        snap_dir = pulled_snapshots / "snapshots"
        if snap_dir.is_dir():
            for meta_path in sorted(snap_dir.glob("*.json")):
                if meta_path.name == f"{args.instance}.json":
                    continue
                try:
                    meta = json.loads(meta_path.read_bytes().decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                for import_id in meta.get("processed_imports") or []:
                    if import_id not in local_state["imports"]:
                        local_state["imports"].append(import_id)
                        log(f"Import {import_id} already processed by {meta.get('instance') or meta_path.stem}")

    process_imports(repo, main_sha, args.home, identity, local_state, args.instance, env)

    tombstone_state = _load_tombstone_state(args.home / TOMBSTONE_NAME)
    if not tombstone_state["known_ids"] and not tombstone_state["tombstones"]:
        tombstone_state = _load_tombstone_state(state_dir / TOMBSTONE_NAME)
    known_ids = {str(item) for item in tombstone_state.get("known_ids") or []}
    tombstones = _union_tombstones(tombstone_state.get("tombstones") or [])
    current_ids = _session_ids(args.home)
    if known_ids:
        deleted_at = time.time()
        for session_id in sorted(known_ids - current_ids):
            tombstones = _union_tombstones(tombstones, [{"id": session_id, "deleted_at": deleted_at}])
            log(f"Recorded deleted session {session_id}")
    if pulled_snapshots is not None and (pulled_snapshots / "snapshots").is_dir():
        for meta_path in sorted((pulled_snapshots / "snapshots").glob("*.json")):
            try:
                meta = json.loads(meta_path.read_bytes().decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            tombstones = _union_tombstones(tombstones, meta.get("tombstones") or [])

    if state_sha and pulled_snapshots is not None:
        with tempfile.TemporaryDirectory(prefix="hermes-merge-") as tmp:
            pulled = pulled_snapshots
            for meta_path in sorted((pulled / "snapshots").glob("*.json")) if (pulled / "snapshots").is_dir() else []:
                instance = meta_path.name[: -len(".json")]
                if instance == args.instance:
                    continue
                try:
                    meta = json.loads(meta_path.read_bytes().decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    log(f"Skipping snapshot metadata {meta_path.name}: not valid UTF-8 JSON.")
                    continue
                digest = str(meta.get("content_sha256") or meta.get("sha256") or "")
                if digest and local_state["merged"].get(instance) == digest:
                    continue
                age_path = pulled / "snapshots" / f"{instance}.tar.age"
                if not age_path.is_file():
                    continue
                extracted = Path(tmp) / f"{instance}-tree"
                try:
                    decrypt_snapshot(identity, age_path, extracted)
                except RuntimeError:
                    log(f"Skipping snapshot from {instance}: this instance cannot decrypt it.")
                    continue
                peer_tombstones = extracted / TOMBSTONE_NAME
                if peer_tombstones.is_file():
                    tombstones = _union_tombstones(tombstones, _load_tombstone_state(peer_tombstones).get("tombstones") or [])
                tombstones = apply_tombstones(args.home, tombstones)
                summary = merge_shared_tree(
                    extracted,
                    args.home,
                    ImportSummary(),
                    {item["id"] for item in tombstones},
                )
                log(summary.render().replace("[import]", "[sync]"))
                changed = local_state.setdefault("changed", {})
                for category in ("skills", "memories"):
                    bucket = summary.categories.get(category)
                    if bucket and (bucket.added or bucket.conflicts_resolved):
                        changed[category] = True
                if digest:
                    local_state["merged"][instance] = digest
                log(f"Merged snapshot from {instance}")

    tombstones = apply_tombstones(args.home, tombstones)
    tombstone_ids = {item["id"] for item in tombstones}
    _save_tombstone_state(args.home, state_dir, _session_ids(args.home) - tombstone_ids, tombstones)

    content_sha = ""
    recip_sha = recipients_digest(recipients)
    previous = {}
    if pulled_snapshots is not None:
        own_meta = pulled_snapshots / "snapshots" / f"{args.instance}.json"
        if own_meta.is_file():
            try:
                previous = json.loads(own_meta.read_bytes().decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                previous = {}
    published_before = fingerprint
    if getattr(args, "idle_pause", False):
        published_before = (local_state.get("vps") or {}).get("published_fingerprint") or ""
    local_unchanged = local_fingerprint(args.home) == published_before
    if local_unchanged and previous.get("recipients_sha256") == recip_sha and previous.get("content_sha256"):
        log(f"Local content and recipients for {args.instance} are unchanged; not repacking.")
        published_state = state_sha
    else:
        with tempfile.TemporaryDirectory(prefix="hermes-push-") as tmp:
            work = Path(tmp)
            packed, counts, content_sha = pack_snapshot(args.home, work)
            unchanged = (
                previous.get("content_sha256") == content_sha
                and previous.get("recipients_sha256") == recip_sha
            )
            published_state = state_sha
            if unchanged:
                log(f"Snapshot for {args.instance} is unchanged and recipients match; not republishing.")
            else:
                encrypted = work / f"{args.instance}.tar.age"
                encrypt_staged_snapshot(work / "stage", recipients, encrypted)
                size = encrypted.stat().st_size
                if size > MAX_SNAPSHOT_BYTES:
                    raise RuntimeError(f"snapshot is {size} bytes; GitHub rejects files over 100MB and this sync stops at 95MB")
                digest = sha256_file(encrypted)
                meta = {
                    "instance": args.instance,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "sha256": digest,
                    "content_sha256": content_sha,
                    "recipients_sha256": recip_sha,
                    "bytes": size,
                    "counts": counts,
                    "processed_imports": sorted(set(local_state.get("imports", []))),
                    "tombstones": tombstones,
                }
                meta_path = work / f"{args.instance}.json"
                meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", "utf-8")
                published_state = publish_state_branch(
                    repo,
                    {
                        f"snapshots/{args.instance}.tar.age": encrypted,
                        f"snapshots/{args.instance}.json": meta_path,
                    },
                    env,
                )
                log(f"Published {args.instance} snapshot bytes={size} sha256={digest}")

    published_fingerprint = local_fingerprint(args.home)
    local_state["noop"] = {
        "main": main_sha,
        "state": published_state or "",
        "fingerprint": published_fingerprint,
    }
    if getattr(args, "idle_pause", False):
        vps = local_state.get("vps") if isinstance(local_state.get("vps"), dict) else {}
        vps["last_cycle_at"] = time.time()
        vps["last_remote_check"] = vps["last_cycle_at"]
        vps["published_fingerprint"] = published_fingerprint
        local_state["vps"] = vps
    save_state(local_state_path, local_state)
    (state_dir / "last-cycle.json").write_text(
        json.dumps({"changed": local_state.get("changed", {})}, indent=2) + "\n",
        "utf-8",
    )
    local_state["changed"] = {}
    save_state(local_state_path, local_state)
    if pull_tmp is not None:
        pull_tmp.cleanup()
    return 0


def find_local_receipt_mismatches(db: Path) -> list[dict[str, str]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        sessions = [
            row[0]
            for row in conn.execute("SELECT id FROM sessions WHERE id LIKE 'local-%' ORDER BY id")
        ]
        receipts = {
            row[0][len("gateway.local_policy.v1:") :]: row[1]
            for row in conn.execute(
                "SELECT key, value FROM state_meta WHERE key LIKE 'gateway.local_policy.v1:%'"
            )
        }
    finally:
        conn.close()
    found = []
    for session_id in sessions:
        raw = receipts.get(session_id)
        if raw is None:
            found.append({"session_id": session_id, "problem": "missing_receipt"})
        elif not hermes_merge_receipt_valid(session_id, raw):
            found.append({"session_id": session_id, "problem": "invalid_receipt"})
    session_ids = set(sessions)
    for session_id in sorted(receipts):
        if session_id not in session_ids:
            found.append({"session_id": session_id, "problem": "receipt_without_session"})
    return found


def hermes_merge_receipt_valid(session_id: str, raw: str) -> bool:
    from hermes_merge import _receipt_valid

    return _receipt_valid(session_id, raw)


def repair_local_receipts(home: Path, apply: bool) -> int:
    db = home / "state.db"
    if not db.is_file():
        log(f"No state.db under {home}")
        return 1
    mismatches = find_local_receipt_mismatches(db)
    ids = [item["session_id"] for item in mismatches]
    log(f"Local receipt mismatches: {len(ids)}")
    for session_id in ids:
        log(session_id)
    if not mismatches:
        return 0
    if not apply:
        log("Dry run: no rows changed.")
        return 0
    deleted = 0
    kept = 0
    for item in mismatches:
        session_id = item["session_id"]
        conn = sqlite3.connect(str(db), timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            if item["problem"] != "receipt_without_session":
                message_count = conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE session_id=?",
                    (session_id,),
                ).fetchone()[0]
                if message_count:
                    # A missing receipt makes the chat unopenable, but the transcript is still history.
                    log(f"Kept session with messages: {session_id}")
                    kept += 1
                    continue
                conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            for prefix in (
                "gateway.local_policy.v1:",
                "gateway.local_legacy.v1:",
                "gateway.viewer_close.v1:",
            ):
                conn.execute("DELETE FROM state_meta WHERE key=?", (prefix + session_id,))
            conn.commit()
            deleted += 1
        finally:
            conn.close()
    log(f"Deleted local receipt mismatches: {deleted}")
    log(f"Kept local sessions with messages: {kept}")
    return 0


def restore_local_history(home: Path, source_db: Path, apply: bool) -> int:
    """Copy sessions missing from home out of a source state.db. Dry run unless apply is set."""
    target = home / "state.db"
    if not target.is_file() or not source_db.is_file():
        log("Restore needs both the home state.db and --from-db.")
        return 1
    source = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    dest = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        source_ids = [row[0] for row in source.execute("SELECT id FROM sessions ORDER BY id")]
        dest_ids = {row[0] for row in dest.execute("SELECT id FROM sessions")}
    finally:
        source.close()
        dest.close()
    missing = [session_id for session_id in source_ids if session_id not in dest_ids]
    log(f"Sessions missing from home: {len(missing)}")
    for session_id in missing:
        log(session_id)
    if not apply or not missing:
        if not apply:
            log("Dry run: no rows changed.")
        return 0
    from hermes_merge import ImportSummary, merge_state_db

    merge_state_db(source_db, home, ImportSummary())
    log(f"Restored missing sessions from source db: {len(missing)}")
    return 0


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "repair-local-receipts":
        parser = argparse.ArgumentParser(description="Find local sessions whose creation receipt is missing")
        parser.add_argument("--home", required=True, type=Path)
        parser.add_argument("--apply", action="store_true", help="Delete orphan rows. Default is a dry run.")
        args = parser.parse_args(sys.argv[2:])
        raise SystemExit(repair_local_receipts(args.home, args.apply))
    if len(sys.argv) > 1 and sys.argv[1] == "restore-local-history":
        parser = argparse.ArgumentParser(description="Restore sessions that are missing from a Hermes home")
        parser.add_argument("--home", required=True, type=Path)
        parser.add_argument("--from-db", required=True, type=Path)
        parser.add_argument("--apply", action="store_true", help="Write missing sessions. Default is a dry run.")
        args = parser.parse_args(sys.argv[2:])
        raise SystemExit(restore_local_history(args.home, args.from_db, args.apply))
    parser = argparse.ArgumentParser(description="Sync one Hermes instance with the shared state repo")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--instance", required=True, choices=("github", "aria"))
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--repo", default="https://github.com/newtotally12/hermes-state.git")
    parser.add_argument("--ssh-key", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true", help="Clone and fetch only; do not merge or push.")
    parser.add_argument(
        "--idle-pause",
        action="store_true",
        help="VPS mode: avoid network unless local content changed, a remote check is due, or the VM resumed.",
    )
    args = parser.parse_args()
    lock_path = args.state_dir / "sync.lock"
    try:
        with SyncLock(lock_path):
            raise SystemExit(sync_once(args))
    except Exception as exc:
        log(f"Sync failed: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        if args.dry_run:
            raise SystemExit(1)
        print(f"::warning::Hermes state sync failed: {type(exc).__name__}: {exc}", flush=True)
        raise SystemExit(0)


if __name__ == "__main__":
    main()
