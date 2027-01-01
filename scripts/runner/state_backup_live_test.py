#!/usr/bin/env python3
"""Live SQLite backup stays consistent while a writer keeps the database open."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import state_backup


class LiveBackupTests(unittest.TestCase):
    def test_live_backup_copies_committed_rows_without_wal_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            db = home / "state.db"
            writer = sqlite3.connect(db)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
            writer.execute("INSERT INTO sessions (id) VALUES ('live-1')")
            writer.commit()

            stage_db = Path(tmp) / "copied.db"
            state_backup._copy_sqlite_consistent(db, stage_db)
            copied = sqlite3.connect(stage_db)
            rows = copied.execute("SELECT id FROM sessions").fetchall()
            copied.close()
            writer.close()
            self.assertEqual(rows, [("live-1",)])
            self.assertFalse((Path(tmp) / "copied.db-wal").exists())


if __name__ == "__main__":
    if not os.environ.get("HERMES_BACKUP_KEY"):
        os.environ["HERMES_BACKUP_KEY"] = "test-backup-key-16"
    unittest.main()
