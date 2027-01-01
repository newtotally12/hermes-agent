#!/usr/bin/env python3
"""Consistent, minimal, encrypted backup & restore for ephemeral GitHub Actions Hermes Runners.

Uses SQLite's online backup API for every .db file so WAL transactions are never corrupted,
excludes regenerable files (logs, caches, venvs, node_modules, tmp, browser binaries),
and delegates AES-256-GCM authenticated encryption to crypto_aes_gcm.mjs.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

# Regenerable / noisy directories and files excluded from Runner backups
EXCLUDE_DIR_NAMES = {
    "logs",
    "cache",
    "caches",
    "tmp",
    "temp",
    "backups",
    "installs",
    "tools",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    "uv-cache",
}

EXCLUDE_FILE_SUFFIXES = (
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".lock",
    ".pid",
    ".sock",
    ".pyc",
)

SCRIPT_DIR = Path(__file__).resolve().parent
CRYPTO_SCRIPT = SCRIPT_DIR / "crypto_aes_gcm.mjs"


def _copy_sqlite_consistent(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30.0)
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _should_skip(rel: Path, is_dir: bool) -> bool:
    for part in rel.parts:
        if part in EXCLUDE_DIR_NAMES:
            return True
    if not is_dir and rel.name.endswith(EXCLUDE_FILE_SUFFIXES):
        return True
    return False


def cmd_backup(hermes_home: Path, out_enc: Path) -> None:
    if not hermes_home.exists():
        print(f"[backup] {hermes_home} does not exist; nothing to back up.", file=sys.stderr)
        sys.exit(1)

    out_enc.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="hermes-bkp-") as tmp:
        tmp_path = Path(tmp)
        stage = tmp_path / "stage"
        stage.mkdir()

        file_count = 0
        for root, dirs, files in os.walk(hermes_home):
            root_path = Path(root)
            rel_root = root_path.relative_to(hermes_home)
            # Prune excluded directories in-place
            dirs[:] = [d for d in dirs if not _should_skip(rel_root / d, is_dir=True)]

            for fname in files:
                src = root_path / fname
                rel = src.relative_to(hermes_home)
                if _should_skip(rel, is_dir=False) or src.is_symlink():
                    continue
                dst = stage / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if fname.endswith(".db"):
                    try:
                        _copy_sqlite_consistent(src, dst)
                    except sqlite3.DatabaseError:
                        shutil.copy2(src, dst)
                else:
                    shutil.copy2(src, dst)
                file_count += 1

        tar_path = tmp_path / "state.tar.gz"
        with tarfile.open(tar_path, "w:gz", compresslevel=6) as tf:
            tf.add(stage, arcname=".")

        subprocess.run(
            ["node", str(CRYPTO_SCRIPT), "encrypt", str(tar_path), str(out_enc)],
            check=True,
        )
        size_kb = out_enc.stat().st_size // 1024
        print(f"[backup] Encrypted {file_count} files -> {out_enc} ({size_kb} KiB)")


def _safe_extract(tf: tarfile.TarFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    for member in tf.getmembers():
        if member.issym() or member.islnk():
            continue
        target = (dest / member.name).resolve()
        if not str(target).startswith(str(dest_resolved)):
            raise ValueError(f"Blocked path traversal member: {member.name}")
        tf.extract(member, dest)


def cmd_restore(in_enc: Path, hermes_home: Path) -> None:
    if not in_enc.exists():
        print(f"[restore] Backup file missing at {in_enc}.", file=sys.stderr)
        sys.exit(1)

    hermes_home.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="hermes-rst-") as tmp:
        tar_path = Path(tmp) / "state.tar.gz"
        subprocess.run(
            ["node", str(CRYPTO_SCRIPT), "decrypt", str(in_enc), str(tar_path)],
            check=True,
        )
        with tarfile.open(tar_path, "r:gz") as tf:
            _safe_extract(tf, hermes_home)
        print(f"[restore] Restored Hermes state into {hermes_home}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Encrypted Hermes Runner state backup/restore")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_b = sub.add_parser("backup")
    p_b.add_argument("--home", required=True, type=Path)
    p_b.add_argument("--out", required=True, type=Path)

    p_r = sub.add_parser("restore")
    p_r.add_argument("--in", dest="in_path", required=True, type=Path)
    p_r.add_argument("--home", required=True, type=Path)

    args = parser.parse_args()
    if args.cmd == "backup":
        cmd_backup(args.home, args.out)
    else:
        cmd_restore(args.in_path, args.home)


if __name__ == "__main__":
    main()
