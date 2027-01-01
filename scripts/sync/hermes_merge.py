#!/usr/bin/env python3
"""Shared Hermes home merge: skills, memories, cron, sessions, state.db, course, SOUL.md.

Used by the legacy importer and by two-instance sync. Sync callers must not
pass config.yaml, .env, or auth.json through this module.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

MEMORY_DELIMITER = "\n§\n"
PROTECTED_ENV = {"OPENROUTER_API_KEY", "NVIDIA_API_KEY"}
RUNNER_WEBAPP_KEYS = ("enabled", "host", "port", "public_url")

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
            if member.issym() or member.islnk() or not member.isreg():
                continue
            if skip_sync_name(Path(member.name).name):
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


SYNCED_DIRS = ("memories", "skills", "cron", "sessions", "course")
SYNCED_FILES = ("SOUL.md", "profile.yaml", "state.db")


def skip_sync_name(name: str) -> bool:
    lowered = name.lower()
    if lowered.endswith((".lock", ".sock", ".db-wal", ".db-shm")):
        return True
    return "ticker" in lowered or "heartbeat" in lowered


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def is_real_dir(path: Path) -> bool:
    info = _lstat(path)
    return info is not None and stat.S_ISDIR(info.st_mode)


def is_copyable_file(path: Path) -> bool:
    """True for a regular file, or a symlink whose target is a regular file."""
    info = _lstat(path)
    if info is None or skip_sync_name(path.name):
        return False
    if stat.S_ISLNK(info.st_mode):
        try:
            target = path.stat()
        except OSError:
            return False
        return stat.S_ISREG(target.st_mode)
    return stat.S_ISREG(info.st_mode)


def copy_regular_file(src: Path, dest: Path) -> bool:
    if not is_copyable_file(src):
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest, follow_symlinks=True)
    return True


def copy_sqlite_file(src: Path, dest: Path) -> bool:
    if not is_copyable_file(src):
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    try:
        target = sqlite3.connect(str(dest))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return True


def copy_synced_tree(src: Path, dest: Path) -> None:
    """Copy regular files under src. Skip sockets, FIFOs, devices, locks, and broken symlinks."""
    if not is_real_dir(src):
        return
    dest.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if not skip_sync_name(name) and is_real_dir(current / name)
        ]
        rel_dir = current.relative_to(src)
        for name in filenames:
            source = current / name
            if not is_copyable_file(source):
                continue
            target = dest / rel_dir / name
            if source.suffix == ".db":
                try:
                    copy_sqlite_file(source, target)
                except sqlite3.Error:
                    copy_regular_file(source, target)
            else:
                copy_regular_file(source, target)


def stage_synced_home(home: Path, stage: Path, extra_files: tuple[str, ...] = ()) -> None:
    """Copy only synced paths into stage. Never copies the rest of the home."""
    stage.mkdir(parents=True, exist_ok=True)
    for name in SYNCED_DIRS:
        source = home / name
        if is_real_dir(source):
            copy_synced_tree(source, stage / name)
    for name in (*SYNCED_FILES, *extra_files):
        source = home / name
        if name == "state.db":
            if is_copyable_file(source):
                copy_sqlite_file(source, stage / name)
            continue
        if is_copyable_file(source):
            copy_regular_file(source, stage / name)


def _hash_tree(root: Path) -> str:
    digest = hashlib.sha256()
    if not root.exists():
        return digest.hexdigest()
    files = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [name for name in dirnames if is_real_dir(current / name)]
        for name in filenames:
            path = current / name
            if is_copyable_file(path):
                files.append(path)
    for path in sorted(files):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(_hash_file(path).encode("ascii"))
    return digest.hexdigest()


def _frontmatter(skill_md: Path) -> dict[str, str]:
    if not skill_md.is_file():
        return {}
    try:
        text = skill_md.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return {}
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
            copy_synced_tree(skill_dir, dest)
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
            copy_synced_tree(skill_dir, existing)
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
    for src in sorted(path for path in legacy_memories.rglob("*") if is_copyable_file(path)):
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
        try:
            current = dest.read_bytes().decode("utf-8")
            incoming = src.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            # Binary memory files are copied only when the destination is absent.
            bucket.conflicts_resolved += 1
            print(f"[import] memory {rel}: keeping existing non-text file")
            continue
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
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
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
            if src.name == "jobs.json" or not is_copyable_file(src):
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


def merge_sessions_dir(legacy_sessions: Path, home: Path, summary: ImportSummary, tombstones: set[str] | None = None) -> None:
    bucket = summary.bucket("sessions")
    if not legacy_sessions.is_dir():
        return
    target = home / "sessions"
    target.mkdir(parents=True, exist_ok=True)
    for src in sorted(path for path in legacy_sessions.rglob("*") if is_copyable_file(path)):
        if tombstones and any(session_id in src.name for session_id in tombstones):
            continue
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


_LOCAL_ONLY_TABLES = {
    "schema_version",
    "runtime_epoch",
    "state_meta",
    "session_admissions",
    "gateway_heartbeats",
    "compression_locks",
    "session_turn_leases",
}


def _skip_table(name: str) -> bool:
    lowered = name.lower()
    if name in _LOCAL_ONLY_TABLES:
        return True
    if "_fts" in lowered or lowered.endswith("_journal") or "change_journal" in lowered:
        return True
    return False


def _is_virtual_or_shadow(conn: sqlite3.Connection, schema: str, table: str) -> bool:
    row = conn.execute(
        f"SELECT sql FROM {schema}.sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    sql = (row[0] or "") if row else ""
    return "CREATE VIRTUAL TABLE" in sql.upper() or _skip_table(table)


def _rebuild_fts(conn: sqlite3.Connection) -> None:
    names = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for table in ("messages_fts", "messages_fts_trigram"):
        if table in names:
            conn.execute(f"INSERT INTO {_quote(table)}({_quote(table)}) VALUES('rebuild')")


def _insert_new_messages(conn: sqlite3.Connection, summary_bucket: CategorySummary, tombstones: set[str] | None = None) -> dict[int, int]:
    """Copy messages for sessions that are present locally, assigning new row ids.

    A message already represented by the same session_id and message_uid is skipped,
    so a rerun stays idempotent even though the integer ids differ.
    """
    columns = [col for col in _columns(conn, "legacy", "messages") if col in _columns(conn, "main", "messages") and col != "id"]
    if "session_id" not in columns:
        return {}
    local_sessions = {row[0] for row in conn.execute("SELECT id FROM main.sessions")}
    has_uid = "message_uid" in columns
    existing_uids = set()
    if has_uid:
        existing_uids = {
            (row[0], row[1])
            for row in conn.execute("SELECT session_id, message_uid FROM main.messages WHERE message_uid IS NOT NULL")
        }
    id_map: dict[int, int] = {}
    col_sql = ", ".join(_quote(col) for col in columns)
    placeholders = ", ".join("?" for _ in columns)
    legacy_cols = ", ".join(_quote(col) for col in ["id", *columns])
    for row in conn.execute(f"SELECT {legacy_cols} FROM legacy.messages ORDER BY id"):
        old_id = int(row[0])
        values = list(row[1:])
        record = dict(zip(columns, values))
        session_id = record.get("session_id")
        if session_id not in local_sessions or (tombstones and session_id in tombstones):
            summary_bucket.skipped_identical += 1
            continue
        uid = record.get("message_uid")
        if not uid:
            duplicate = conn.execute(
                """SELECT id FROM main.messages
                   WHERE session_id=? AND role=? AND timestamp=? AND COALESCE(content, '')=COALESCE(?, '')
                   ORDER BY id LIMIT 1""",
                (session_id, record.get("role"), record.get("timestamp"), record.get("content")),
            ).fetchone()
            if duplicate:
                id_map[old_id] = int(duplicate[0])
                summary_bucket.skipped_identical += 1
                continue
        if uid and (session_id, uid) in existing_uids:
            found = conn.execute(
                "SELECT id FROM main.messages WHERE session_id=? AND message_uid=? ORDER BY id LIMIT 1",
                (session_id, uid),
            ).fetchone()
            if found:
                id_map[old_id] = int(found[0])
            summary_bucket.skipped_identical += 1
            continue
        try:
            cursor = conn.execute(
                f"INSERT INTO main.messages ({col_sql}) VALUES ({placeholders})",
                values,
            )
        except sqlite3.Error as exc:
            print(f"[import] state.db messages row legacy_id={old_id} session={session_id}: {exc}")
            raise
        new_id = int(cursor.lastrowid)
        id_map[old_id] = new_id
        if uid:
            existing_uids.add((session_id, uid))
        summary_bucket.added += 1
    return id_map


def _merge_generic_table(conn: sqlite3.Connection, table: str, id_map: dict[int, int], bucket: CategorySummary) -> None:
    columns = [col for col in _columns(conn, "legacy", table) if col in _columns(conn, "main", table)]
    if not columns:
        return
    before = _row_count(conn, table)
    legacy_rows = conn.execute(
        f"SELECT {', '.join(_quote(col) for col in columns)} FROM legacy.{_quote(table)}"
    ).fetchall()
    placeholders = ", ".join("?" for _ in columns)
    col_sql = ", ".join(_quote(col) for col in columns)
    for row in legacy_rows:
        values = list(row)
        record = dict(zip(columns, values))
        if "request_row" in record and record["request_row"] is not None:
            mapped = id_map.get(int(record["request_row"]))
            if mapped is None:
                bucket.skipped_identical += 1
                continue
            values[columns.index("request_row")] = mapped
        try:
            conn.execute(
                f"INSERT OR IGNORE INTO main.{_quote(table)} ({col_sql}) VALUES ({placeholders})",
                values,
            )
        except sqlite3.Error as exc:
            print(f"[import] state.db {table} row {record}: {exc}")
            raise
    inserted = _row_count(conn, table) - before
    bucket.added += inserted
    skipped = max(len(legacy_rows) - inserted, 0)
    bucket.skipped_identical += skipped
    if skipped:
        print(f"[import] state.db {table}: kept {skipped} existing rows")


_RECEIPT_PREFIXES = (
    "gateway.local_policy.v1:",
    "gateway.local_legacy.v1:",
    "gateway.viewer_close.v1:",
)


def _receipt_valid(session_id: str, raw: str) -> bool:
    try:
        receipt = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return False
    if not isinstance(receipt, dict) or receipt.get("session_id") != session_id:
        return False
    if receipt.get("legacy_session_id"):
        return receipt.get("legacy_session_id") == session_id
    try:
        identity = json.dumps(
            [receipt["profile_id"], receipt["principal_id"], receipt["request_id"]],
            separators=(",", ":"),
        )
    except KeyError:
        return False
    expected = "local-" + hashlib.sha256(identity.encode()).hexdigest()
    return session_id == expected


def _incoming_receipt(conn: sqlite3.Connection, session_id: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM legacy.state_meta WHERE key=?",
        ("gateway.local_policy.v1:" + session_id,),
    ).fetchone()
    if row is None or not _receipt_valid(session_id, row[0]):
        return None
    return row[0]


def _merge_sessions(conn: sqlite3.Connection, bucket: CategorySummary, tombstones: set[str] | None = None) -> None:
    columns = [col for col in _columns(conn, "legacy", "sessions") if col in _columns(conn, "main", "sessions")]
    if "id" not in columns:
        return
    existing = {row[0] for row in conn.execute("SELECT id FROM main.sessions")}
    col_sql = ", ".join(_quote(col) for col in columns)
    placeholders = ", ".join("?" for _ in columns)
    added = 0
    skipped = 0
    for row in conn.execute(f"SELECT {col_sql} FROM legacy.sessions"):
        record = dict(zip(columns, row))
        session_id = str(record["id"])
        if session_id in existing:
            skipped += 1
            continue
        if tombstones and session_id in tombstones:
            skipped += 1
            continue
        if session_id.startswith("local-") and _incoming_receipt(conn, session_id) is None:
            print(f"[import] state.db sessions: skipped {session_id}; local receipt missing or invalid")
            skipped += 1
            continue
        conn.execute(
            f"INSERT OR IGNORE INTO main.sessions ({col_sql}) VALUES ({placeholders})",
            list(row),
        )
        existing.add(session_id)
        added += 1
    bucket.added += added
    bucket.skipped_identical += skipped


def _merge_receipts(conn: sqlite3.Connection, bucket: CategorySummary, tombstones: set[str] | None = None) -> None:
    if "state_meta" not in set(_table_names(conn, "main")) or "state_meta" not in set(_table_names(conn, "legacy")):
        return
    local_sessions = {row[0] for row in conn.execute("SELECT id FROM main.sessions")}
    added = 0
    for prefix in _RECEIPT_PREFIXES:
        rows = conn.execute(
            "SELECT key, value FROM legacy.state_meta WHERE key LIKE ?",
            (prefix + "%",),
        ).fetchall()
        for key, value in rows:
            session_id = key[len(prefix) :]
            if session_id not in local_sessions or (tombstones and session_id in tombstones):
                continue
            if prefix == "gateway.local_policy.v1:" and not _receipt_valid(session_id, value):
                continue
            present = conn.execute("SELECT 1 FROM main.state_meta WHERE key=?", (key,)).fetchone()
            if present:
                continue
            conn.execute("INSERT INTO main.state_meta(key, value) VALUES(?, ?)", (key, value))
            added += 1
    bucket.added += added


def merge_state_db(legacy_db: Path, home: Path, summary: ImportSummary, tombstones: set[str] | None = None) -> None:
    bucket = summary.bucket("state.db")
    if not legacy_db.is_file():
        return
    target = home / "state.db"
    if not target.exists():
        source = sqlite3.connect(f"file:{legacy_db}?mode=ro", uri=True)
        tmp_target = target.with_name("state.db.importing")
        try:
            dest = sqlite3.connect(str(tmp_target))
            try:
                source.backup(dest)
            finally:
                dest.close()
            tmp_target.replace(target)
        except Exception:
            if tmp_target.exists():
                tmp_target.unlink()
            raise
        finally:
            source.close()
        bucket.added += 1
        return

    with tempfile.TemporaryDirectory(prefix="hermes-legacy-db-") as tmp:
        consistent = Path(tmp) / "legacy-state.db"
        merged = Path(tmp) / "merged-state.db"
        source = sqlite3.connect(f"file:{legacy_db}?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(str(consistent))
            try:
                source.backup(dest)
            finally:
                dest.close()
        finally:
            source.close()
        # Merge into the live database. A staged copy written back with the backup API
        # would erase rows Hermes committed after the copy was taken.
        conn = sqlite3.connect(str(target), timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ATTACH DATABASE ? AS legacy", (str(consistent),))
            target_tables = set(_table_names(conn, "main"))
            legacy_tables = [
                name for name in _table_names(conn, "legacy")
                if name in target_tables and not _is_virtual_or_shadow(conn, "main", name)
            ]
            if "system_prompts" in legacy_tables:
                _merge_generic_table(conn, "system_prompts", {}, bucket)
            if "sessions" in legacy_tables:
                _merge_sessions(conn, bucket, tombstones)
            for table in legacy_tables:
                if table in {"system_prompts", "sessions", "messages", "tool_attempts", "state_meta"}:
                    continue
                _merge_generic_table(conn, table, {}, bucket)
            id_map = {}
            if "messages" in target_tables and "messages" in set(_table_names(conn, "legacy")):
                id_map = _insert_new_messages(conn, bucket, tombstones)
            if "tool_attempts" in legacy_tables:
                _merge_generic_table(conn, "tool_attempts", id_map, bucket)
            _merge_receipts(conn, bucket, tombstones)
            _rebuild_fts(conn)
            conn.commit()
            conn.execute("DETACH DATABASE legacy")
        except Exception:
            conn.rollback()
            raise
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
    for src in sorted(path for path in legacy_course.rglob("*") if is_copyable_file(path)):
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



def merge_soul(source_soul: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("soul")
    if not source_soul.is_file():
        return
    dest = home / "SOUL.md"
    if not dest.exists():
        shutil.copy2(source_soul, dest)
        bucket.added += 1
        return
    if _hash_file(dest) == _hash_file(source_soul):
        bucket.skipped_identical += 1
        return
    if source_soul.stat().st_mtime > dest.stat().st_mtime:
        shutil.copy2(source_soul, dest)
        print("[merge] SOUL.md conflict: keeping newer incoming file")
    else:
        print("[merge] SOUL.md conflict: keeping existing file")
    bucket.conflicts_resolved += 1


def merge_profile(source_profile: Path, home: Path, summary: ImportSummary) -> None:
    bucket = summary.bucket("profile")
    if not source_profile.is_file():
        return
    dest = home / "profile.yaml"
    if not dest.exists():
        shutil.copy2(source_profile, dest)
        bucket.added += 1
        return
    if _hash_file(dest) == _hash_file(source_profile):
        bucket.skipped_identical += 1
        return
    if source_profile.stat().st_mtime > dest.stat().st_mtime:
        shutil.copy2(source_profile, dest)
        print("[merge] profile.yaml conflict: keeping newer incoming file")
    else:
        print("[merge] profile.yaml conflict: keeping existing file")
    bucket.conflicts_resolved += 1


def _commit_staged_home(stage: Path, home: Path, extra_files: tuple[str, ...] = ()) -> None:
    """Write synced paths back. Never deletes files, and never touches unsynced home paths."""
    home.mkdir(parents=True, exist_ok=True)
    allowed_roots = set(SYNCED_DIRS)
    allowed_files = set(SYNCED_FILES) | set(extra_files)
    for dirpath, dirnames, filenames in os.walk(stage, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [name for name in dirnames if is_real_dir(current / name)]
        for name in filenames:
            path = current / name
            if not is_copyable_file(path):
                continue
            rel = path.relative_to(stage)
            top = rel.parts[0]
            if top not in allowed_roots and not (len(rel.parts) == 1 and top in allowed_files):
                continue
            dest = home / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if path.name == "state.db" and len(rel.parts) == 1:
                # The live state.db is merged in place. Never replace it with a staged copy.
                continue
            elif path.suffix == ".db":
                try:
                    copy_sqlite_file(path, dest)
                except sqlite3.Error:
                    copy_regular_file(path, dest)
            else:
                copy_regular_file(path, dest)


def merge_shared_tree(source: Path, home: Path, summary: ImportSummary | None = None, tombstones: set[str] | None = None) -> ImportSummary:
    """Merge syncable home content. Does not read or write config.yaml, .env, or auth.json.

    The merge runs against a copy of the home and is copied back only after every
    step succeeds, so a state.db error cannot leave skills or memory half-applied.
    """
    summary = summary or ImportSummary()
    home.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hermes-merge-stage-") as tmp:
        stage = Path(tmp) / "home"
        stage_synced_home(home, stage)
        merge_skills(source / "skills", stage, summary)
        merge_memories(source / "memories", stage, summary)
        merge_cron(source / "cron", stage, summary)
        merge_sessions_dir(source / "sessions", stage, summary, tombstones)
        merge_course(source / "course", stage, summary)
        merge_soul(source / "SOUL.md", stage, summary)
        merge_profile(source / "profile.yaml", stage, summary)
        merge_state_db(source / "state.db", home, summary, tombstones)
        _commit_staged_home(stage, home)
    return summary
