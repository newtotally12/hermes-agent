#!/usr/bin/env python3
"""state.db merge against the real Hermes schema, including FTS5."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from persistence.sqlite._schema_ddl import FTS_SQL, FTS_TRIGRAM_SQL, SCHEMA_SQL
import hermes_merge
import hermes_sync


def build_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_SQL)
    conn.executescript(FTS_SQL)
    conn.executescript(FTS_TRIGRAM_SQL)
    conn.execute("INSERT INTO schema_version (version) VALUES (1)")
    conn.execute("INSERT INTO state_meta (key, value) VALUES ('local', 'yes')")
    conn.execute("INSERT INTO runtime_epoch (singleton, epoch, instance_id) VALUES (1, 1, 'test')")
    conn.commit()
    return conn


def add_session(conn: sqlite3.Connection, session_id: str, title: str) -> None:
    conn.execute(
        "INSERT INTO sessions (id, source, started_at, title) VALUES (?, 'cli', 1, ?)",
        (session_id, title),
    )


def add_message(conn: sqlite3.Connection, session_id: str, content: str, uid: str) -> int:
    cursor = conn.execute(
        """INSERT INTO messages (session_id, role, content, timestamp, message_uid)
           VALUES (?, 'user', ?, 1, ?)""",
        (session_id, content, uid),
    )
    conn.commit()
    return int(cursor.lastrowid)


class RealSchemaMergeTests(unittest.TestCase):
    def _pair(self, root: Path) -> tuple[Path, Path]:
        local = root / "local.db"
        remote = root / "remote.db"
        local_conn = build_db(local)
        remote_conn = build_db(remote)
        add_session(local_conn, "shared", "local title")
        add_message(local_conn, "shared", "local shared", "uid-shared")
        add_session(local_conn, "cli-local-only", "local only")
        add_message(local_conn, "cli-local-only", "stay", "uid-local")
        add_session(remote_conn, "shared", "remote title")
        add_message(remote_conn, "shared", "remote shared", "uid-shared")
        add_session(remote_conn, "remote-only", "remote only")
        remote_msg = add_message(remote_conn, "remote-only", "imported", "uid-remote")
        remote_conn.execute(
            "INSERT INTO tool_attempts (request_row, call_uid, attempt_uid) VALUES (?, 'call', 'attempt')",
            (remote_msg,),
        )
        remote_conn.execute("INSERT INTO state_meta (key, value) VALUES ('remote', 'no')")
        local_conn.commit()
        remote_conn.commit()
        local_conn.close()
        remote_conn.close()
        return local, remote

    def _assert_merged(self, path: Path) -> None:
        conn = sqlite3.connect(path)
        titles = dict(conn.execute("SELECT id, title FROM sessions"))
        self.assertEqual(titles["shared"], "local title")
        self.assertEqual(titles["remote-only"], "remote only")
        self.assertEqual(titles["cli-local-only"], "local only")
        contents = [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")]
        self.assertIn("local shared", contents)
        self.assertIn("imported", contents)
        self.assertNotIn("remote shared", contents)
        meta = dict(conn.execute("SELECT key, value FROM state_meta"))
        self.assertEqual(meta.get("local"), "yes")
        self.assertNotIn("remote", meta)
        fts = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'imported'").fetchone()[0]
        self.assertGreaterEqual(fts, 1)
        attempts = conn.execute("SELECT COUNT(*) FROM tool_attempts").fetchone()[0]
        self.assertEqual(attempts, 1)
        conn.close()

    def test_merge_both_directions_and_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local, remote = self._pair(root)
            home = root / "home-a"
            home.mkdir()
            (home / "state.db").write_bytes(local.read_bytes())
            summary = hermes_merge.ImportSummary()
            hermes_merge.merge_state_db(remote, home, summary)
            self._assert_merged(home / "state.db")
            before = sqlite3.connect(home / "state.db").execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            hermes_merge.merge_state_db(remote, home, hermes_merge.ImportSummary())
            after = sqlite3.connect(home / "state.db").execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            self.assertEqual(before, after)

            other = root / "home-b"
            other.mkdir()
            (other / "state.db").write_bytes(remote.read_bytes())
            hermes_merge.merge_state_db(local, other, hermes_merge.ImportSummary())
            conn = sqlite3.connect(other / "state.db")
            titles = dict(conn.execute("SELECT id, title FROM sessions"))
            self.assertEqual(titles["shared"], "remote title")
            self.assertEqual(titles["cli-local-only"], "local only")
            contents = [row[0] for row in conn.execute("SELECT content FROM messages")]
            self.assertIn("stay", contents)
            self.assertIn("remote shared", contents)
            conn.close()

    def test_failed_merge_leaves_home_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            (home / "memories").mkdir()
            (home / "memories" / "MEMORY.md").write_text("original\n", "utf-8")
            source = root / "source"
            (source / "memories").mkdir(parents=True)
            (source / "memories" / "MEMORY.md").write_text("original\n§\nnew entry\n", "utf-8")
            (source / "state.db").write_bytes(b"not a database")
            with self.assertRaises(Exception):
                hermes_merge.merge_shared_tree(source, home)
            self.assertEqual((home / "memories" / "MEMORY.md").read_text("utf-8"), "original\n")
            self.assertFalse((home / "state.db").exists())


def local_id(profile: str, principal: str, request: str) -> str:
    identity = json.dumps([profile, principal, request], separators=(",", ":"))
    return "local-" + hashlib.sha256(identity.encode()).hexdigest()


def add_local_session(conn: sqlite3.Connection, profile: str, request: str, title: str) -> str:
    session_id = local_id(profile, "user-1", request)
    conn.execute(
        "INSERT INTO sessions (id, source, started_at, title, user_id, session_key) VALUES (?, 'local', 1, ?, 'user-1', ?)",
        (session_id, title, "agent:main:local:" + session_id),
    )
    receipt = {
        "profile_id": profile,
        "principal_id": "user-1",
        "request_id": request,
        "session_id": session_id,
        "route": "agent:main:local:" + session_id,
        "entry": {"session_id": session_id},
        "policy": {},
    }
    conn.execute(
        "INSERT INTO state_meta (key, value) VALUES (?, ?)",
        ("gateway.local_policy.v1:" + session_id, json.dumps(receipt)),
    )
    conn.commit()
    return session_id


class ReceiptAndRaceTests(unittest.TestCase):
    def test_concurrent_live_write_survives_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            live = build_db(home / "state.db")
            kept = add_local_session(live, "/home/one", "req-live", "live chat")
            live.close()
            incoming = root / "incoming.db"
            remote = build_db(incoming)
            add_session(remote, "remote-only", "remote")
            remote.commit()
            remote.close()

            started = threading.Event()
            concurrent_id = local_id("/home/one", "user-1", "req-during")

            def writer() -> None:
                started.wait(2)
                conn = sqlite3.connect(home / "state.db", timeout=30)
                try:
                    conn.execute("PRAGMA busy_timeout=30000")
                    add_local_session(conn, "/home/one", "req-during", "during merge")
                finally:
                    conn.close()

            thread = threading.Thread(target=writer)
            thread.start()
            started.set()
            time.sleep(0.05)
            hermes_merge.merge_state_db(incoming, home, hermes_merge.ImportSummary())
            thread.join(5)
            conn = sqlite3.connect(home / "state.db")
            ids = {row[0] for row in conn.execute("SELECT id FROM sessions")}
            receipts = {
                row[0]
                for row in conn.execute("SELECT key FROM state_meta WHERE key LIKE 'gateway.local_policy.v1:%'")
            }
            conn.close()
            self.assertIn(kept, ids)
            self.assertIn("gateway.local_policy.v1:" + kept, receipts)
            self.assertIn(concurrent_id, ids)
            self.assertIn("gateway.local_policy.v1:" + concurrent_id, receipts)
            self.assertIn("remote-only", ids)

    def test_local_session_without_receipt_is_not_imported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            live = build_db(home / "state.db")
            kept = add_local_session(live, "/home/one", "req-kept", "kept")
            live.close()
            incoming = root / "incoming.db"
            remote = build_db(incoming)
            imported = add_local_session(remote, "/home/two", "req-import", "imported")
            orphan = local_id("/home/two", "user-1", "req-orphan")
            remote.execute(
                "INSERT INTO sessions (id, source, started_at, title) VALUES (?, 'local', 1, 'orphan')",
                (orphan,),
            )
            remote.commit()
            remote.close()
            hermes_merge.merge_state_db(incoming, home, hermes_merge.ImportSummary())
            conn = sqlite3.connect(home / "state.db")
            ids = {row[0] for row in conn.execute("SELECT id FROM sessions")}
            receipt = conn.execute(
                "SELECT value FROM state_meta WHERE key=?",
                ("gateway.local_policy.v1:" + imported,),
            ).fetchone()
            kept_receipt = conn.execute(
                "SELECT 1 FROM state_meta WHERE key=?",
                ("gateway.local_policy.v1:" + kept,),
            ).fetchone()
            conn.close()
            self.assertIn(kept, ids)
            self.assertIsNotNone(kept_receipt)
            self.assertIn(imported, ids)
            self.assertIsNotNone(receipt)
            self.assertNotIn(orphan, ids)

    def test_repair_dry_run_then_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            conn = build_db(home / "state.db")
            orphan = local_id("/home/one", "user-1", "req-missing")
            conn.execute(
                "INSERT INTO sessions (id, source, started_at, title) VALUES (?, 'local', 1, 'broken')",
                (orphan,),
            )
            conn.commit()
            conn.close()
            self.assertEqual(hermes_sync.repair_local_receipts(home, apply=False), 0)
            conn = sqlite3.connect(home / "state.db")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sessions WHERE id=?", (orphan,)).fetchone())
            conn.close()
            self.assertEqual(hermes_sync.repair_local_receipts(home, apply=True), 0)
            conn = sqlite3.connect(home / "state.db")
            self.assertIsNone(conn.execute("SELECT 1 FROM sessions WHERE id=?", (orphan,)).fetchone())
            conn.close()

    def test_repair_keeps_a_local_session_that_has_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            conn = build_db(home / "state.db")
            orphan = local_id("/home/one", "user-1", "req-history")
            conn.execute(
                "INSERT INTO sessions (id, source, started_at, title) VALUES (?, 'local', 1, 'history')",
                (orphan,),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', 'keep', 1, 'uid-keep')",
                (orphan,),
            )
            conn.commit()
            conn.close()
            self.assertEqual(hermes_sync.repair_local_receipts(home, apply=True), 0)
            conn = sqlite3.connect(home / "state.db")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sessions WHERE id=?", (orphan,)).fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (orphan,)).fetchone()[0], 1)
            conn.close()

    def test_restore_copies_a_missing_session_and_its_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            live = build_db(home / "state.db")
            live.close()
            source = root / "source.db"
            remote = build_db(source)
            imported = add_local_session(remote, "/home/two", "req-restore", "restored")
            remote.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', 'hello', 1, 'uid-restore')",
                (imported,),
            )
            remote.commit()
            remote.close()
            self.assertEqual(hermes_sync.restore_local_history(home, source, apply=False), 0)
            conn = sqlite3.connect(home / "state.db")
            self.assertIsNone(conn.execute("SELECT 1 FROM sessions WHERE id=?", (imported,)).fetchone())
            conn.close()
            self.assertEqual(hermes_sync.restore_local_history(home, source, apply=True), 0)
            conn = sqlite3.connect(home / "state.db")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sessions WHERE id=?", (imported,)).fetchone())
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM state_meta WHERE key=?",
                    ("gateway.local_policy.v1:" + imported,),
                ).fetchone()
            )
            self.assertEqual(conn.execute("SELECT content FROM messages WHERE session_id=?", (imported,)).fetchone()[0], "hello")
            conn.close()


if __name__ == "__main__":
    unittest.main()
