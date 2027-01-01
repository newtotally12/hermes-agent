#!/usr/bin/env python3
"""Dedupe and merge checks for scripts/runner/import_legacy.py."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import import_legacy


def _write_skill(root: Path, dirname: str, name: str, body: str, version: str = "1") -> Path:
    skill = root / dirname
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {name}\nversion: {version}\n---\n{body}\n",
        "utf-8",
    )
    return skill


class ImportDedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.legacy = self.root / "legacy"
        self.home.mkdir()
        (self.legacy / "hermes-home").mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_identical_skill_is_skipped_and_conflict_keeps_newer_without_copy(self) -> None:
        home_skills = self.home / "skills"
        legacy_skills = self.legacy / "hermes-home" / "skills"
        _write_skill(home_skills, "alpha", "alpha", "same", "1")
        _write_skill(legacy_skills, "alpha", "alpha", "same", "1")
        existing = _write_skill(home_skills, "beta", "beta", "old", "1")
        newer = _write_skill(legacy_skills, "beta-dir", "beta", "new", "2")
        summary = import_legacy.ImportSummary()
        import_legacy.merge_skills(legacy_skills, self.home, summary)
        names = sorted(path.parent.name for path in home_skills.rglob("SKILL.md"))
        self.assertEqual(names, ["alpha", "beta"])
        self.assertEqual((existing / "SKILL.md").read_text("utf-8"), (newer / "SKILL.md").read_text("utf-8"))
        self.assertFalse(any(path.name.endswith("-copy") for path in home_skills.rglob("*")))
        self.assertEqual(summary.bucket("skills").skipped_identical, 1)
        self.assertEqual(summary.bucket("skills").conflicts_resolved, 1)

    def test_memory_entries_are_deduped(self) -> None:
        (self.home / "memories").mkdir()
        (self.home / "memories" / "MEMORY.md").write_text("Likes tea\n§\nUses vim\n", "utf-8")
        legacy = self.legacy / "hermes-home" / "memories"
        legacy.mkdir(parents=True)
        (legacy / "MEMORY.md").write_text("Likes tea\n§\nPlays chess\n", "utf-8")
        summary = import_legacy.ImportSummary()
        import_legacy.merge_memories(legacy, self.home, summary)
        text = (self.home / "memories" / "MEMORY.md").read_text("utf-8")
        self.assertEqual(text.count("Likes tea"), 1)
        self.assertIn("Uses vim", text)
        self.assertIn("Plays chess", text)
        self.assertEqual(summary.bucket("memories").added, 1)

    def test_cron_dedupes_by_id_and_name_schedule(self) -> None:
        (self.home / "cron").mkdir()
        (self.home / "cron" / "jobs.json").write_text(
            json.dumps({"jobs": [{"id": "a1", "name": "digest", "schedule": {"kind": "cron", "expr": "0 9 * * *"}}]}),
            "utf-8",
        )
        legacy = self.legacy / "hermes-home" / "cron"
        legacy.mkdir(parents=True)
        (legacy / "jobs.json").write_text(
            json.dumps(
                {
                    "jobs": [
                        {"id": "a1", "name": "digest", "schedule": {"kind": "cron", "expr": "0 9 * * *"}},
                        {"id": "b2", "name": "digest", "schedule": {"kind": "cron", "expr": "0 9 * * *"}},
                        {"id": "c3", "name": "other", "schedule": {"kind": "interval", "minutes": 30}},
                    ]
                }
            ),
            "utf-8",
        )
        summary = import_legacy.ImportSummary()
        import_legacy.merge_cron(legacy, self.home, summary)
        jobs = json.loads((self.home / "cron" / "jobs.json").read_text("utf-8"))["jobs"]
        self.assertEqual(sorted(job["id"] for job in jobs), ["a1", "c3"])
        self.assertEqual(summary.bucket("cron").added, 1)
        self.assertGreaterEqual(summary.bucket("cron").skipped_identical, 1)

    def test_state_db_insert_or_ignore_keeps_existing_primary_key(self) -> None:
        def make_db(path: Path, session_id: str, title: str, message: str) -> None:
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, started_at REAL NOT NULL, title TEXT);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT, timestamp REAL NOT NULL);
                """
            )
            conn.execute(
                "INSERT INTO sessions (id, source, started_at, title) VALUES (?, 'cli', 1, ?)",
                (session_id, title),
            )
            conn.execute(
                "INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (1, ?, 'user', ?, 1)",
                (session_id, message),
            )
            conn.commit()
            conn.close()

        make_db(self.home / "state.db", "sess-1", "current", "keep me")
        legacy_db = self.legacy / "hermes-home" / "state.db"
        make_db(legacy_db, "sess-1", "legacy", "legacy message")
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            "INSERT INTO sessions (id, source, started_at, title) VALUES ('sess-2', 'cli', 2, 'imported')"
        )
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (2, 'sess-2', 'user', 'new row', 2)"
        )
        conn.commit()
        conn.close()

        summary = import_legacy.ImportSummary()
        import_legacy.merge_state_db(legacy_db, self.home, summary)
        conn = sqlite3.connect(self.home / "state.db")
        rows = dict(conn.execute("SELECT id, title FROM sessions"))
        messages = dict(conn.execute("SELECT id, content FROM messages"))
        conn.close()
        self.assertEqual(rows["sess-1"], "current")
        self.assertEqual(rows["sess-2"], "imported")
        self.assertEqual(messages[1], "keep me")
        self.assertIn("new row", messages.values())
        self.assertIn("legacy message", messages.values())
        self.assertGreaterEqual(summary.bucket("state.db").added, 2)

    def test_config_and_env_keep_runner_keys(self) -> None:
        summary = import_legacy.ImportSummary()
        merged = import_legacy.merge_config(
            "webapp:\n  host: 127.0.0.1\n  port: 9120\n  public_url: https://runner.example\n"
            "model:\n  provider: openrouter\n  default: z-ai/glm-5.3\n"
            "providers:\n  openrouter:\n    models:\n      - z-ai/glm-5.3\n      - openai/gpt-4o\n",
            "model:\n  provider: nvidia\n  default: nvidia/custom\n"
            "webapp:\n  host: 0.0.0.0\n  public_url: https://legacy.example\n",
            summary,
        )
        self.assertIn("https://runner.example", merged)
        self.assertIn("z-ai/glm-5.3", merged)
        self.assertIn("nvidia/custom", merged)
        env = import_legacy.merge_env(
            "OPENROUTER_API_KEY=runner-or\nHERMES_BACKUP_KEY=runner-backup\n",
            "OPENROUTER_API_KEY=legacy-or\nACADEMY_TOKEN=legacy-academy\n",
            summary,
        )
        self.assertIn("OPENROUTER_API_KEY=runner-or", env)
        self.assertIn("HERMES_BACKUP_KEY=runner-backup", env)
        self.assertIn("ACADEMY_TOKEN=legacy-academy", env)
        self.assertNotIn("legacy-or", env)


if __name__ == "__main__":
    unittest.main()
