#!/usr/bin/env python3
"""Merge a legacy Hermes export into a runner home without duplicate skills or rows.

Legacy archive layout:
  hermes-home/     memories/, skills/, sessions/, cron/, state.db, config.yaml, ...
  credentials/     files that belong in the Hermes home (.env, auth.json, ...)
  course/          Academy and senpai-academy directories

Merge rules live in scripts/sync/hermes_merge.py so two-instance sync uses the
same dedupe behavior. Existing runner keys win where the runner must keep working.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SYNC_DIR = SCRIPT_DIR.parent / "sync"
if str(SYNC_DIR) not in sys.path:
    sys.path.insert(0, str(SYNC_DIR))

from hermes_merge import (  # noqa: E402
    ImportSummary,
    merge_config,
    merge_course,
    merge_credentials,
    merge_cron,
    merge_env,
    merge_memories,
    merge_sessions_dir,
    merge_profile,
    merge_skills,
    merge_soul,
    merge_state_db,
    stage_synced_home,
    _commit_staged_home,
)

__all__ = [
    "ImportSummary",
    "merge_config",
    "merge_course",
    "merge_credentials",
    "merge_cron",
    "merge_env",
    "merge_memories",
    "merge_sessions_dir",
    "merge_skills",
    "merge_state_db",
    "merge_legacy",
]


def _safe_extract(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or not member.isreg():
                continue
            target = (dest / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise ValueError(f"Blocked path traversal member: {member.name}")
            tf.extract(member, dest)


def _find_root(extracted: Path) -> Path:
    if (extracted / "hermes-home").is_dir() or (extracted / "credentials").is_dir() or (extracted / "course").is_dir():
        return extracted
    children = [path for path in extracted.iterdir() if path.is_dir()]
    if len(children) == 1:
        return _find_root(children[0])
    return extracted


def merge_legacy(legacy_root: Path, home: Path, *, include_credentials: bool = True, include_config: bool = True) -> ImportSummary:
    summary = ImportSummary()
    home.mkdir(parents=True, exist_ok=True)
    legacy_home = legacy_root / "hermes-home"
    if not legacy_home.is_dir():
        legacy_home = legacy_root

    with tempfile.TemporaryDirectory(prefix="hermes-import-stage-") as tmp:
        stage = Path(tmp) / "home"
        extra = []
        if include_config:
            extra.append("config.yaml")
        if include_credentials:
            extra.extend([".env", "auth.json"])
        stage_synced_home(home, stage, tuple(extra))
        merge_skills(legacy_home / "skills", stage, summary)
        merge_memories(legacy_home / "memories", stage, summary)
        merge_cron(legacy_home / "cron", stage, summary)
        merge_sessions_dir(legacy_home / "sessions", stage, summary)
        merge_state_db(legacy_home / "state.db", stage, summary)
        merge_course(legacy_root / "course", stage, summary)
        if (legacy_home / "course").is_dir() and not (legacy_root / "course").is_dir():
            merge_course(legacy_home / "course", stage, summary)
        merge_soul(legacy_home / "SOUL.md", stage, summary)
        merge_profile(legacy_home / "profile.yaml", stage, summary)

        if include_config:
            legacy_config = legacy_home / "config.yaml"
            if legacy_config.is_file() or (stage / "config.yaml").is_file():
                current = (stage / "config.yaml").read_text("utf-8") if (stage / "config.yaml").is_file() else ""
                legacy = legacy_config.read_text("utf-8") if legacy_config.is_file() else ""
                (stage / "config.yaml").write_text(merge_config(current, legacy, summary), "utf-8")

        if include_credentials:
            merge_credentials(legacy_root / "credentials", stage, summary)
        commit_extra = []
        if include_config:
            commit_extra.append("config.yaml")
        if include_credentials:
            commit_extra.extend([".env", "auth.json"])
        _commit_staged_home(stage, home, tuple(commit_extra))
    print(summary.render())
    return summary


def cmd_merge(legacy_archive: Path, home: Path) -> ImportSummary:
    with tempfile.TemporaryDirectory(prefix="hermes-legacy-") as tmp:
        extracted = Path(tmp) / "extracted"
        extracted.mkdir()
        _safe_extract(legacy_archive, extracted)
        return merge_legacy(_find_root(extracted), home)


def cmd_pack(legacy_archive: Path, base_backup: Path | None, home: Path, out_enc: Path) -> None:
    if base_backup is not None:
        subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "state_backup.py"), "restore", "--in", str(base_backup), "--home", str(home)],
            check=True,
        )
    cmd_merge(legacy_archive, home)
    subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "state_backup.py"), "backup", "--home", str(home), "--out", str(out_enc)],
        check=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge a legacy Hermes export into a runner home")
    sub = parser.add_subparsers(dest="cmd", required=True)

    merge = sub.add_parser("merge")
    merge.add_argument("--legacy", required=True, type=Path)
    merge.add_argument("--home", required=True, type=Path)

    pack = sub.add_parser("pack")
    pack.add_argument("--legacy", required=True, type=Path)
    pack.add_argument("--base-backup", type=Path, default=None)
    pack.add_argument("--home", required=True, type=Path)
    pack.add_argument("--out", required=True, type=Path)

    args = parser.parse_args()
    if args.cmd == "merge":
        cmd_merge(args.legacy, args.home)
    else:
        cmd_pack(args.legacy, args.base_backup, args.home, args.out)


if __name__ == "__main__":
    main()
