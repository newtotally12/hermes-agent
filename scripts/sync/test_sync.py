#!/usr/bin/env python3
"""Merge and state-branch publish checks for two-instance sync."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import hermes_merge
import hermes_sync


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


class SharedMergeTests(unittest.TestCase):
    def test_shared_merge_dedupes_memory_and_leaves_config_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            source = root / "source"
            (home / "memories").mkdir(parents=True)
            (source / "memories").mkdir(parents=True)
            (home / "memories" / "MEMORY.md").write_text("Likes tea\n", "utf-8")
            (source / "memories" / "MEMORY.md").write_text("Likes tea\n§\nPlays chess\n", "utf-8")
            (home / "config.yaml").write_text("model:\n  default: local\n", "utf-8")
            (source / "config.yaml").write_text("model:\n  default: remote\n", "utf-8")
            (home / ".env").write_text("OPENROUTER_API_KEY=local\n", "utf-8")
            summary = hermes_merge.merge_shared_tree(source, home)
            text = (home / "memories" / "MEMORY.md").read_text("utf-8")
            self.assertEqual(text.count("Likes tea"), 1)
            self.assertIn("Plays chess", text)
            self.assertIn("default: local", (home / "config.yaml").read_text("utf-8"))
            self.assertIn("OPENROUTER_API_KEY=local", (home / ".env").read_text("utf-8"))
            self.assertGreaterEqual(summary.bucket("memories").added, 1)


class ImportSkipTests(unittest.TestCase):
    def test_undecryptable_import_is_skipped_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = root / "age.key"
            subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
            other = root / "other.key"
            subprocess.run(["age-keygen", "-o", str(other)], check=True, capture_output=True)
            recipient = subprocess.run(["age-keygen", "-y", str(other)], check=True, capture_output=True, text=True).stdout.strip()
            plain = root / "plain.tar.gz"
            plain.write_bytes(b"not-a-real-archive")
            encrypted = root / "legacy.age"
            subprocess.run(["age", "-r", recipient, "-o", str(encrypted), str(plain)], check=True, capture_output=True)

            repo = root / "repo"
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            (repo / "imports").mkdir()
            (repo / "imports" / "legacy.age").write_bytes(encrypted.read_bytes())
            subprocess.run(["git", "add", "imports/legacy.age"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-m", "import"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
            state = {"imports": [], "skipped_imports": []}
            home = root / "home"
            home.mkdir()
            hermes_sync.process_imports(repo, sha, home, identity, state, "aria", os.environ.copy())
            self.assertEqual(state["skipped_imports"], ["legacy.age"])
            self.assertEqual(state["imports"], [])
            self.assertFalse((home / "skills").exists())


class GitAuthEnvTests(unittest.TestCase):
    def test_askpass_is_an_executable_script_not_the_current_directory(self) -> None:
        env = hermes_sync.git_env("test-token-value", None)
        askpass = Path(env["GIT_ASKPASS"])
        self.assertTrue(askpass.is_file())
        self.assertTrue(os.access(askpass, os.X_OK))
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "")
        printed = subprocess.run([str(askpass)], check=True, capture_output=True, text=True, env=env)
        self.assertEqual(printed.stdout.strip(), "test-token-value")
        self.assertNotIn("test-token-value", hermes_sync.redact("fatal: test-token-value", env))


class PublishTests(unittest.TestCase):
    def test_publish_keeps_the_other_instance_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "remote.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            env = os.environ.copy()
            env["GIT_TERMINAL_PROMPT"] = "0"

            def clone(name: str) -> Path:
                dest = root / name
                subprocess.run(["git", "clone", str(bare), str(dest)], check=True, capture_output=True)
                return dest

            github = clone("github")
            aria = clone("aria")
            first = root / "github.age"
            first.write_bytes(b"github-snapshot-1")
            meta = root / "github.json"
            meta.write_text(json.dumps({"sha256": "aaa", "instance": "github"}) + "\n", "utf-8")
            hermes_sync.publish_state_branch(
                github,
                {"snapshots/github.tar.age": first, "snapshots/github.json": meta},
                env,
            )

            # Aria publishes from a clone that has not fetched github's commit yet,
            # then the retry path must keep github's files.
            second = root / "aria.age"
            second.write_bytes(b"aria-snapshot-1")
            aria_meta = root / "aria.json"
            aria_meta.write_text(json.dumps({"sha256": "bbb", "instance": "aria"}) + "\n", "utf-8")
            hermes_sync.publish_state_branch(
                aria,
                {"snapshots/aria.tar.age": second, "snapshots/aria.json": aria_meta},
                env,
            )

            subprocess.run(["git", "fetch", "origin", "state"], cwd=github, check=True, capture_output=True)
            names = git(github, "ls-tree", "-r", "--name-only", "origin/state")
            self.assertIn("snapshots/github.tar.age", names)
            self.assertIn("snapshots/aria.tar.age", names)
            self.assertEqual(git(github, "rev-list", "--count", "origin/state"), "1")

            updated = root / "github2.age"
            updated.write_bytes(b"github-snapshot-2")
            hermes_sync.publish_state_branch(
                github,
                {"snapshots/github.tar.age": updated, "snapshots/github.json": meta},
                env,
            )
            subprocess.run(["git", "fetch", "origin", "state"], cwd=aria, check=True, capture_output=True)
            blob = subprocess.run(
                ["git", "show", "origin/state:snapshots/github.tar.age"],
                cwd=aria,
                check=True,
                capture_output=True,
            )
            self.assertEqual(blob.stdout, b"github-snapshot-2")
            kept = subprocess.run(
                ["git", "show", "origin/state:snapshots/aria.tar.age"],
                cwd=aria,
                check=True,
                capture_output=True,
            )
            self.assertEqual(kept.stdout, b"aria-snapshot-1")
            self.assertEqual(git(aria, "rev-list", "--count", "origin/state"), "1")


if __name__ == "__main__":
    unittest.main()
