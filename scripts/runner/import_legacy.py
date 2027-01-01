#!/usr/bin/env python3
"""Merge a legacy Hermes export into a runner home without duplicate skills or rows.

Legacy archive layout:
  hermes-home/     memories/, skills/, sessions/, cron/, state.db, config.yaml, ...
  credentials/     files that belong in the Hermes home (.env, auth.json, ...)
  course/          Academy and senpai-academy directories

The destination home is usually restored from the latest runner backup, so it
may already contain bundled skills and current runner config. Existing runner
keys win where the runner must keep working. Duplicates are skipped or resolved;
the importer never creates ``-copy`` skills or a second skill with the same name.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
MEMORY_DELIMITER = "\n§\n"
PROTECTED_ENV = {"OPENROUTER_API_KEY", "NVIDIA_API_KEY"}
RUNNER_WEBAPP_KEYS = ("enabled", "host", "port", "public_url")
COPY_HOME_DIRS = ("memories", "skills", "sessions", "cron")


@dataclass
class CategorySummary:
    added: int = 0
    skipped_identical: int = 0
    conflicts_resolved: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "added": self.added,
            "skipped_identical": self.skipped_identical,
            "conflicts_resolved": self.conflicts_resolved,
        }


@dataclass
class ImportSummary:
    categories: dict[str, CategorySummary] = field(default_factory=dict)

    def bucket(self, name: str) -> CategorySummary:
        return self.categories.setdefault(name, CategorySummary())

    def render(self) -> str:
        lines = ["[import] summary"]
        for name in sorted(self.categories):
            item = self.categories[name]
            lines.append(
                f"[import] {name}: added={item.added} "
                f"skipped-identical={item.skipped_identical} "
                f"conflicts-resolved={item.conflicts_resolved}"
            )
        return "\n".join(lines)


def _safe_extract(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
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


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(_hash_file(path).encode("ascii"))
    return digest.hexdigest()


def _frontmatter(skill_md: Path) -> dict[str, str]:
    if not skill_md.is_file():
        return {}
    text = skill_md.read_text("utf-8", errors="replace")
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    fields: dict[str, str] = {}
    for line in text[3:end].splitlines():
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        key, raw = line.split(":", 1)
        fields[key.strip()] = raw.strip().strip("\"'")
    return fields


def _skill_dirs(skills_root: Path) -> list[Path]:
    if not skills_root.is_dir():
        return []
    found: list[Path] = []
    for skill_md in skills_root.rglob("SKILL.md"):
        if skill_md.is_file():
            found.append(skill_md.parent)
    return found


def _skill_identity(skill_dir: Path) -> str:
    name = _frontmatter(skill_dir / "SKILL.md").get("name", "").strip()
    return (name or skill_dir.name).strip().lower()


def _skill_version(skill_dir: Path) -> tuple:
    fields = _frontmatter(skill_dir / "SKILL.md")
    version = fields.get("version", "")
    parts = tuple(int(piece) for piece in re.findall(r"\d+", version))
    mtime = (skill_dir / "SKILL.md").stat().st_mtime if (skill_dir / "SKILL.md").exists() else skill_dir.stat().st_mtime
    return (parts, mtime)


def _index_skills(skills_root: Path) -> dict[str, Path]:
    index: dict[str, Path] = {}
    for skill_dir in _skill_dirs(skills_root):
        identity = _skill_identity(skill_dir)
        previous = index.get(identity)
        if previous is None or _skill_version(skill_dir) > _skill_version(previous):
            index[identity] = skill_dir
        dir_key = skill_dir.name.strip().lower()
        index.setdefault(dir_key, skill_dir)
    return index


def merge_skills(legacy_skills: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("skills")
    target_root = home / "skills"
    target_root.mkdir(parents=True, exist_ok=True)
    index = _index_skills(target_root)
    for skill_dir in _skill_dirs(legacy_skills):
        identity = _skill_identity(skill_dir)
        existing = index.get(identity) or index.get(skill_dir.name.strip().lower())
        if existing is None:
            dest = target_root / skill_dir.relative_to(legacy_skills)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                # Same directory name already holds a different skill identity.
                dest = target_root / f"{skill_dir.name}-{identity}"
                if dest.exists():
                    print(f"[import] skill {identity}: destination exists; keeping existing directory")
                    bucket.conflicts_resolved += 1
                    continue
            shutil.copytree(skill_dir, dest, dirs_exist_ok=False)
            index[identity] = dest
            index[dest.name.strip().lower()] = dest
            bucket.added += 1
            continue
        if _hash_tree(existing) == _hash_tree(skill_dir):
            bucket.skipped_identical += 1
            continue
        keep_legacy = _skill_version(skill_dir) > _skill_version(existing)
        kept = "legacy" if keep_legacy else "existing"
        print(
            f"[import] skill conflict {identity}: keeping {kept} "
            f"(existing={existing}, legacy={skill_dir})"
        )
        if keep_legacy:
            shutil.rmtree(existing)
            shutil.copytree(skill_dir, existing)
            index[identity] = existing
        bucket.conflicts_resolved += 1


def _memory_entries(text: str) -> list[str]:
    if MEMORY_DELIMITER in text:
        return [entry.strip() for entry in text.split(MEMORY_DELIMITER) if entry.strip()]
    return [line.strip() for line in text.splitlines() if line.strip()]


def merge_memories(legacy_memories: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("memories")
    target_root = home / "memories"
    target_root.mkdir(parents=True, exist_ok=True)
    if not legacy_memories.is_dir():
        return
    for src in sorted(path for path in legacy_memories.rglob("*") if path.is_file() and not path.is_symlink()):
        rel = src.relative_to(legacy_memories)
        dest = target_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(src, dest)
            bucket.added += 1
            continue
        if _hash_file(src) == _hash_file(dest):
            bucket.skipped_identical += 1
            continue
        current = dest.read_text("utf-8", errors="replace")
        incoming = src.read_text("utf-8", errors="replace")
        seen = set(_memory_entries(current))
        added_entries = [entry for entry in _memory_entries(incoming) if entry not in seen]
        if not added_entries:
            bucket.skipped_identical += 1
            continue
        merged_entries = _memory_entries(current) + added_entries
        dest.write_text(MEMORY_DELIMITER.join(merged_entries) + "\n", "utf-8")
        bucket.added += len(added_entries)
        bucket.conflicts_resolved += 1
        print(f"[import] memory {rel}: added {len(added_entries)} entries not already present")


def _load_jobs(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text("utf-8"))
    if isinstance(data, list):
        jobs = data
    elif isinstance(data, dict):
        jobs = data.get("jobs", [])
    else:
        jobs = []
    return [job for job in jobs if isinstance(job, dict)]


def _job_schedule_key(job: dict) -> str:
    schedule = job.get("schedule")
    if isinstance(schedule, dict):
        rendered = json.dumps(schedule, sort_keys=True, separators=(",", ":"))
    else:
        rendered = str(schedule or "")
    name = str(job.get("name") or "").strip().lower()
    return f"{name}|{rendered}"


def _job_stamp(job: dict) -> str:
    for key in ("updated_at", "created_at", "last_run_at"):
        value = job.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def merge_cron(legacy_cron: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("cron")
    target_dir = home / "cron"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / "jobs.json"
    current = _load_jobs(target_path)
    incoming = _load_jobs(legacy_cron / "jobs.json") if legacy_cron.is_dir() else []
    by_id = {str(job.get("id")): job for job in current if job.get("id")}
    by_sched = {_job_schedule_key(job): job for job in current}

    def replace(old: dict, new: dict) -> None:
        current[current.index(old)] = new
        if old.get("id"):
            by_id.pop(str(old.get("id")), None)
        by_sched.pop(_job_schedule_key(old), None)
        if new.get("id"):
            by_id[str(new.get("id"))] = new
        by_sched[_job_schedule_key(new)] = new

    for job in incoming:
        job_id = str(job.get("id") or "")
        existing = by_id.get(job_id) if job_id else None
        if existing is None:
            existing = by_sched.get(_job_schedule_key(job))
        if existing is None:
            current.append(job)
            if job_id:
                by_id[job_id] = job
            by_sched[_job_schedule_key(job)] = job
            bucket.added += 1
            continue
        if json.dumps(existing, sort_keys=True) == json.dumps(job, sort_keys=True):
            bucket.skipped_identical += 1
            continue
        keep_legacy = _job_stamp(job) > _job_stamp(existing)
        print(
            f"[import] cron conflict id={job_id or existing.get('id')} "
            f"name={job.get('name')}: keeping {'legacy' if keep_legacy else 'existing'}"
        )
        if keep_legacy:
            replace(existing, job)
        bucket.conflicts_resolved += 1

    payload = {"jobs": current}
    target_path.write_text(json.dumps(payload, indent=2) + "\n", "utf-8")

    if legacy_cron.is_dir():
        for src in legacy_cron.rglob("*"):
            if not src.is_file() or src.is_symlink() or src.name == "jobs.json":
                continue
            dest = target_dir / src.relative_to(legacy_cron)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists() and _hash_file(dest) == _hash_file(src):
                bucket.skipped_identical += 1
            elif dest.exists():
                bucket.conflicts_resolved += 1
            else:
                shutil.copy2(src, dest)
                bucket.added += 1


def merge_sessions_dir(legacy_sessions: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("sessions")
    if not legacy_sessions.is_dir():
        return
    target = home / "sessions"
    target.mkdir(parents=True, exist_ok=True)
    for src in sorted(path for path in legacy_sessions.rglob("*") if path.is_file() and not path.is_symlink()):
        dest = target / src.relative_to(legacy_sessions)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(src, dest)
            bucket.added += 1
        elif _hash_file(dest) == _hash_file(src):
            bucket.skipped_identical += 1
        elif src.stat().st_mtime > dest.stat().st_mtime:
            shutil.copy2(src, dest)
            bucket.conflicts_resolved += 1
            print(f"[import] session file conflict {dest.relative_to(home)}: keeping newer legacy file")
        else:
            bucket.conflicts_resolved += 1
            print(f"[import] session file conflict {dest.relative_to(home)}: keeping existing file")


def _table_names(conn: sqlite3.Connection, schema: str) -> list[str]:
    rows = conn.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return [row[0] for row in rows]


def _columns(conn: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA {schema}.table_info({_quote(table)})")]


def _pk_columns(conn: sqlite3.Connection, schema: str, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA {schema}.table_info({_quote(table)})").fetchall()
    keyed = sorted((row for row in rows if row[5]), key=lambda row: row[5])
    return [row[1] for row in keyed]


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _row_count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])


def merge_state_db(legacy_db: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("state.db")
    if not legacy_db.is_file():
        return
    target = home / "state.db"
    if not target.exists():
        source = sqlite3.connect(f"file:{legacy_db}?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(str(target))
            try:
                source.backup(dest)
            finally:
                dest.close()
        finally:
            source.close()
        bucket.added += 1
        return

    with tempfile.TemporaryDirectory(prefix="hermes-legacy-db-") as tmp:
        consistent = Path(tmp) / "legacy-state.db"
        source = sqlite3.connect(f"file:{legacy_db}?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(str(consistent))
            try:
                source.backup(dest)
            finally:
                dest.close()
        finally:
            source.close()

        conn = sqlite3.connect(str(target))
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("ATTACH DATABASE ? AS legacy", (str(consistent),))
            target_tables = set(_table_names(conn, "main"))
            legacy_tables = _table_names(conn, "legacy")
            # Sessions first so message rows can land beside an imported session id.
            ordered = [name for name in ("sessions", "system_prompts") if name in legacy_tables]
            ordered.extend(name for name in legacy_tables if name not in ordered)
            for table in ordered:
                if table not in target_tables:
                    print(f"[import] state.db table {table} is absent from the target schema; skipped")
                    continue
                columns = [col for col in _columns(conn, "legacy", table) if col in _columns(conn, "main", table)]
                if not columns:
                    continue
                before = _row_count(conn, table)
                col_sql = ", ".join(_quote(col) for col in columns)
                conn.execute(
                    f"INSERT OR IGNORE INTO main.{_quote(table)} ({col_sql}) "
                    f"SELECT {col_sql} FROM legacy.{_quote(table)}"
                )
                inserted = _row_count(conn, table) - before
                bucket.added += inserted
                legacy_count = int(conn.execute(f"SELECT COUNT(*) FROM legacy.{_quote(table)}").fetchone()[0])
                skipped = max(legacy_count - inserted, 0)
                bucket.skipped_identical += skipped
                pk = _pk_columns(conn, "main", table)
                if pk and skipped:
                    # Existing primary keys stay as they are in the restored backup.
                    print(f"[import] state.db {table}: kept {skipped} existing primary keys")
            conn.commit()
            conn.execute("DETACH DATABASE legacy")
        finally:
            conn.close()


def _load_yaml(text: str) -> dict:
    import yaml

    data = yaml.safe_load(text) if text.strip() else {}
    return data if isinstance(data, dict) else {}


def merge_config(current_text: str, legacy_text: str, summary: ImportSummary) -> str:
    import yaml

    bucket = summary.bucket("config")
    current = _load_yaml(current_text)
    legacy = _load_yaml(legacy_text)
    merged = copy.deepcopy(legacy) if legacy else {}
    if not isinstance(merged, dict):
        merged = {}

    current_webapp = current.get("webapp") if isinstance(current.get("webapp"), dict) else {}
    legacy_webapp = merged.get("webapp") if isinstance(merged.get("webapp"), dict) else {}
    webapp = dict(legacy_webapp)
    for key, value in current_webapp.items():
        if key in RUNNER_WEBAPP_KEYS or "auth" in str(key).lower():
            webapp[key] = value
    if webapp:
        merged["webapp"] = webapp

    current_providers = current.get("providers") if isinstance(current.get("providers"), dict) else {}
    merged_providers = merged.get("providers") if isinstance(merged.get("providers"), dict) else {}
    for provider in ("openrouter", "nvidia"):
        current_entry = current_providers.get(provider)
        if isinstance(current_entry, dict) and "models" in current_entry:
            entry = dict(merged_providers.get(provider) or {})
            entry["models"] = current_entry["models"]
            merged_providers[provider] = entry
    if merged_providers:
        merged["providers"] = merged_providers

    legacy_model = legacy.get("model") if isinstance(legacy.get("model"), dict) else {}
    current_model = current.get("model") if isinstance(current.get("model"), dict) else {}
    legacy_default = str(legacy_model.get("default") or legacy_model.get("model") or "").strip()
    if not legacy_default and current_model:
        merged["model"] = current_model
        bucket.skipped_identical += 1
    elif legacy_default:
        bucket.added += 1

    bucket.conflicts_resolved += 1 if current and legacy else 0
    return yaml.safe_dump(merged, sort_keys=False)


def _parse_env(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :]
        key, value = stripped.split("=", 1)
        values[key.strip()] = value
    return values


def _protected_env(key: str) -> bool:
    return key in PROTECTED_ENV or key.startswith("HERMES_")


def merge_env(current_text: str, legacy_text: str, summary: ImportSummary) -> str:
    bucket = summary.bucket("env")
    current = _parse_env(current_text)
    legacy = _parse_env(legacy_text)
    merged = dict(current)
    for key, value in legacy.items():
        if key in merged and _protected_env(key):
            bucket.skipped_identical += 1
            continue
        if key in merged:
            bucket.skipped_identical += 1
            continue
        merged[key] = value
        bucket.added += 1
    lines = [f"{key}={value}" for key, value in merged.items()]
    return ("\n".join(lines) + "\n") if lines else ""


def merge_credentials(legacy_creds: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("credentials")
    if not legacy_creds.is_dir():
        return
    env_src = legacy_creds / ".env"
    if env_src.is_file():
        current = (home / ".env").read_text("utf-8") if (home / ".env").is_file() else ""
        (home / ".env").write_text(merge_env(current, env_src.read_text("utf-8"), summary), "utf-8")
        os.chmod(home / ".env", 0o600)
    for src in sorted(path for path in legacy_creds.rglob("*") if path.is_file() and not path.is_symlink()):
        if src.name == ".env" and src.parent == legacy_creds:
            continue
        dest = home / src.relative_to(legacy_creds)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(src, dest)
            bucket.added += 1
        elif _hash_file(dest) == _hash_file(src):
            bucket.skipped_identical += 1
        else:
            bucket.conflicts_resolved += 1
            print(f"[import] credential conflict {dest.name}: keeping existing runner file")


def merge_course(legacy_course: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("course")
    if not legacy_course.is_dir():
        return
    target_root = home / "course"
    target_root.mkdir(parents=True, exist_ok=True)
    for src in sorted(path for path in legacy_course.rglob("*") if path.is_file() and not path.is_symlink()):
        dest = target_root / src.relative_to(legacy_course)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(src, dest)
            bucket.added += 1
        elif _hash_file(dest) == _hash_file(src):
            bucket.skipped_identical += 1
        elif src.stat().st_mtime > dest.stat().st_mtime:
            shutil.copy2(src, dest)
            bucket.conflicts_resolved += 1
            print(f"[import] course conflict {dest.relative_to(home)}: keeping newer legacy file")
        else:
            bucket.conflicts_resolved += 1


def merge_legacy(legacy_root: Path, home: Path) -> ImportSummary:
    summary = ImportSummary()
    home.mkdir(parents=True, exist_ok=True)
    legacy_home = legacy_root / "hermes-home"
    if not legacy_home.is_dir():
        legacy_home = legacy_root

    merge_skills(legacy_home / "skills", home, summary)
    merge_memories(legacy_home / "memories", home, summary)
    merge_cron(legacy_home / "cron", home, summary)
    merge_sessions_dir(legacy_home / "sessions", home, summary)
    merge_state_db(legacy_home / "state.db", home, summary)

    legacy_config = legacy_home / "config.yaml"
    if legacy_config.is_file() or (home / "config.yaml").is_file():
        current = (home / "config.yaml").read_text("utf-8") if (home / "config.yaml").is_file() else ""
        legacy = legacy_config.read_text("utf-8") if legacy_config.is_file() else ""
        (home / "config.yaml").write_text(merge_config(current, legacy, summary), "utf-8")

    merge_credentials(legacy_root / "credentials", home, summary)
    merge_course(legacy_root / "course", home, summary)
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
