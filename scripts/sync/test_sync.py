#!/usr/bin/env python3
"""Merge and state-branch publish checks for two-instance sync."""

from __future__ import annotations

import argparse
import json
import os
import socket
import time
import sqlite3
import subprocess
import sys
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


def _age_key(path: Path) -> str:
    subprocess.run(["age-keygen", "-o", str(path)], check=True, capture_output=True)
    return subprocess.run(["age-keygen", "-y", str(path)], check=True, capture_output=True, text=True).stdout.strip()


def _init_state_remote(root: Path, recipients: list[str]) -> Path:
    bare = root / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    seed = root / "seed"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    (seed / "recipients.txt").write_text("\n".join(recipients) + "\n", "utf-8")
    subprocess.run(["git", "add", "recipients.txt"], cwd=seed, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-m", "recipients"],
        cwd=seed,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "branch", "-M", "main"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=bare, check=True, capture_output=True)
    return bare


class BinaryAndRecipientTests(unittest.TestCase):
    def test_checkout_of_binary_snapshot_does_not_decode_as_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            blob = b"age-encryption.org/v1\n" + bytes([0xB9]) + bytes(range(256))
            (repo / "snapshots").mkdir()
            (repo / "snapshots" / "github.tar.age").write_bytes(blob)
            subprocess.run(["git", "add", "snapshots/github.tar.age"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-m", "snap"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            dest = root / "out"
            hermes_sync.checkout_paths(repo, "HEAD", ["snapshots/github.tar.age"], dest, os.environ.copy())
            self.assertEqual((dest / "snapshots" / "github.tar.age").read_bytes(), blob)

    def test_binary_home_files_survive_snapshot_and_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            skill = home / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: demo\n---\n", "utf-8")
            blob = bytes([0xB9, 0x00, 0xFF]) + b"skill-bytes"
            (skill / "blob.bin").write_bytes(blob)
            cron = home / "cron"
            cron.mkdir()
            (cron / "jobs.json").write_text('{"jobs": []}\n', "utf-8")
            db = cron / "executions.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, payload BLOB)")
            conn.execute("INSERT INTO runs (payload) VALUES (?)", (blob,))
            conn.commit()
            conn.close()
            work = root / "work"
            work.mkdir()
            packed, counts, _content = hermes_sync.pack_snapshot(home, work)
            self.assertGreaterEqual(counts["files"], 3)
            extracted = root / "extracted"
            hermes_sync.extract_snapshot(packed, extracted)
            self.assertEqual((extracted / "skills" / "demo" / "blob.bin").read_bytes(), blob)
            copied = sqlite3.connect(extracted / "cron" / "executions.db")
            self.assertEqual(copied.execute("SELECT payload FROM runs").fetchone()[0], blob)
            copied.close()

            other = root / "other"
            other.mkdir()
            hermes_merge.merge_shared_tree(extracted, other)
            self.assertEqual((other / "skills" / "demo" / "blob.bin").read_bytes(), blob)
            merged = sqlite3.connect(other / "cron" / "executions.db")
            self.assertEqual(merged.execute("SELECT payload FROM runs").fetchone()[0], blob)
            merged.close()

    def test_undecryptable_peer_still_publishes_and_recipient_change_republishes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            aria_key = root / "aria.key"
            github_key = root / "github.key"
            aria_pub = _age_key(aria_key)
            github_pub = _age_key(github_key)
            bare = _init_state_remote(root, [aria_pub, github_pub])

            peer_home = root / "peer-home"
            (peer_home / "memories").mkdir(parents=True)
            (peer_home / "memories" / "MEMORY.md").write_text("from github\n", "utf-8")
            peer_work = root / "peer-work"
            peer_work.mkdir()
            packed, _counts, _content = hermes_sync.pack_snapshot(peer_home, peer_work)
            peer_age = root / "github.tar.age"
            # Existing runner snapshot was encrypted only to the runner key.
            subprocess.run(["age", "-r", github_pub, "-o", str(peer_age), str(packed)], check=True, capture_output=True)
            peer_meta = root / "github.json"
            peer_meta.write_text(json.dumps({"instance": "github", "sha256": "peer"}) + "\n", "utf-8")
            publisher = root / "publisher"
            subprocess.run(["git", "clone", str(bare), str(publisher)], check=True, capture_output=True)
            hermes_sync.publish_state_branch(
                publisher,
                {"snapshots/github.tar.age": peer_age, "snapshots/github.json": peer_meta},
                os.environ.copy(),
            )

            home = root / "aria-home"
            (home / "memories").mkdir(parents=True)
            (home / "memories" / "MEMORY.md").write_text("from aria\n", "utf-8")
            skill = home / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: demo\n---\n", "utf-8")
            (skill / "blob.bin").write_bytes(bytes([0xB9, 0x01]))
            state_dir = root / "aria-state"
            state_dir.mkdir()
            (state_dir / "age.key").write_text(aria_key.read_text("utf-8"), "utf-8")
            args = argparse.Namespace(
                home=home,
                instance="aria",
                state_dir=state_dir,
                repo=str(bare),
                ssh_key=root / "unused-key",
                dry_run=False,
            )
            self.assertEqual(hermes_sync.sync_once(args), 0)
            self.assertEqual((home / "memories" / "MEMORY.md").read_text("utf-8"), "from aria\n")

            check = root / "check"
            subprocess.run(["git", "clone", str(bare), str(check)], check=True, capture_output=True)
            subprocess.run(["git", "fetch", "origin", "state"], cwd=check, check=True, capture_output=True)
            names = git(check, "ls-tree", "-r", "--name-only", "origin/state")
            self.assertIn("snapshots/aria.tar.age", names)
            self.assertIn("snapshots/github.tar.age", names)
            meta = json.loads(git(check, "show", "origin/state:snapshots/aria.json"))
            self.assertEqual(meta["recipients_sha256"], hermes_sync.recipients_digest([aria_pub, github_pub]))
            first_created = meta["created_at"]
            first_content = meta["content_sha256"]

            # Unchanged content and recipients: do not rewrite the snapshot.
            self.assertEqual(hermes_sync.sync_once(args), 0)
            subprocess.run(["git", "fetch", "origin", "state"], cwd=check, check=True, capture_output=True)
            again = json.loads(git(check, "show", "origin/state:snapshots/aria.json"))
            self.assertEqual(again["created_at"], first_created)
            self.assertEqual(again["content_sha256"], first_content)

            extra_key = root / "extra.key"
            extra_pub = _age_key(extra_key)
            seed = root / "seed-recipients"
            subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
            (seed / "recipients.txt").write_text("\n".join([aria_pub, github_pub, extra_pub]) + "\n", "utf-8")
            subprocess.run(["git", "add", "recipients.txt"], cwd=seed, check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-m", "add recipient"],
                cwd=seed,
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "push", "origin", "main"], cwd=seed, check=True, capture_output=True)
            self.assertEqual(hermes_sync.sync_once(args), 0)
            subprocess.run(["git", "fetch", "origin", "state"], cwd=check, check=True, capture_output=True)
            republished = json.loads(git(check, "show", "origin/state:snapshots/aria.json"))
            self.assertEqual(
                republished["recipients_sha256"],
                hermes_sync.recipients_digest([aria_pub, github_pub, extra_pub]),
            )
            self.assertEqual(republished["content_sha256"], first_content)

    def test_noop_cycle_exits_quickly_without_repacking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "aria.key"
            pub = _age_key(key)
            bare = _init_state_remote(root, [pub])
            home = root / "home"
            (home / "memories").mkdir(parents=True)
            (home / "memories" / "MEMORY.md").write_text("steady\n", "utf-8")
            state_dir = root / "state"
            state_dir.mkdir()
            (state_dir / "age.key").write_text(key.read_text("utf-8"), "utf-8")
            args = argparse.Namespace(
                home=home,
                instance="aria",
                state_dir=state_dir,
                repo=str(bare),
                ssh_key=root / "unused",
                dry_run=False,
            )
            self.assertEqual(hermes_sync.sync_once(args), 0)
            started = time.monotonic()
            self.assertEqual(hermes_sync.sync_once(args), 0)
            self.assertLess(time.monotonic() - started, 2.0)

    def test_idle_pause_skips_network_until_remote_check_or_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "aria.key"
            pub = _age_key(key)
            bare = _init_state_remote(root, [pub])
            home = root / "home"
            (home / "memories").mkdir(parents=True)
            (home / "memories" / "MEMORY.md").write_text("steady\n", "utf-8")
            state_dir = root / "state"
            state_dir.mkdir()
            (state_dir / "age.key").write_text(key.read_text("utf-8"), "utf-8")
            args = argparse.Namespace(
                home=home,
                instance="aria",
                state_dir=state_dir,
                repo=str(bare),
                ssh_key=root / "unused",
                dry_run=False,
                idle_pause=True,
            )
            self.assertEqual(hermes_sync.sync_once(args), 0)
            # A missing remote proves the next unchanged cycle does no network.
            args.repo = str(root / "missing.git")
            self.assertEqual(hermes_sync.sync_once(args), 0)

            state = json.loads((state_dir / "sync-state.json").read_text("utf-8"))
            state["vps"]["last_remote_check"] = time.time() - (31 * 60)
            state["vps"]["last_cycle_at"] = time.time()
            (state_dir / "sync-state.json").write_text(json.dumps(state), "utf-8")
            args.repo = str(bare)
            self.assertEqual(hermes_sync.sync_once(args), 0)
            checked = json.loads((state_dir / "sync-state.json").read_text("utf-8"))
            self.assertGreater(checked["vps"]["last_remote_check"], time.time() - 30)

            checked["vps"]["last_cycle_at"] = time.time() - (9 * 60)
            checked["vps"]["last_remote_check"] = time.time()
            (state_dir / "sync-state.json").write_text(json.dumps(checked), "utf-8")
            before = checked["vps"]["last_remote_check"]
            self.assertEqual(hermes_sync.sync_once(args), 0)
            resumed = json.loads((state_dir / "sync-state.json").read_text("utf-8"))
            self.assertGreaterEqual(resumed["vps"]["last_remote_check"], before)

            before_change = json.loads((state_dir / "sync-state.json").read_text("utf-8"))["noop"]["state"]
            (home / "memories" / "MEMORY.md").write_text("steady\nchanged\n", "utf-8")
            self.assertEqual(hermes_sync.sync_once(args), 0)
            published = json.loads((state_dir / "sync-state.json").read_text("utf-8"))
            self.assertEqual(published["vps"]["published_fingerprint"], hermes_sync.local_fingerprint(home))
            self.assertNotEqual(published["noop"]["state"], before_change)

    def test_deleted_session_stays_deleted_across_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key_a = root / "a.key"
            key_b = root / "b.key"
            pub_a = _age_key(key_a)
            pub_b = _age_key(key_b)
            bare = _init_state_remote(root, [pub_a, pub_b])

            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from test_state_merge import add_message, add_session, build_db

            def make_home(name: str) -> Path:
                home = root / name
                home.mkdir()
                conn = build_db(home / "state.db")
                conn.close()
                return home

            home_a = make_home("home-a")
            home_b = make_home("home-b")
            conn = __import__("sqlite3").connect(home_a / "state.db")
            add_session(conn, "chat-1", "keep")
            conn.commit()
            add_message(conn, "chat-1", "hello", "uid-1")
            conn.close()

            def sync(home: Path, instance: str, key: Path) -> None:
                state_dir = root / f"state-{instance}"
                state_dir.mkdir(exist_ok=True)
                (state_dir / "age.key").write_text(key.read_text("utf-8"), "utf-8")
                args = argparse.Namespace(
                    home=home,
                    instance=instance,
                    state_dir=state_dir,
                    repo=str(bare),
                    ssh_key=root / "unused",
                    dry_run=False,
                    idle_pause=False,
                )
                self.assertEqual(hermes_sync.sync_once(args), 0)

            sync(home_a, "github", key_a)
            sync(home_b, "aria", key_b)
            conn = __import__("sqlite3").connect(home_b / "state.db")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sessions WHERE id='chat-1'").fetchone())
            conn.close()

            self.assertTrue(hermes_sync.delete_chat_session(home_a, "chat-1"))
            sync(home_a, "github", key_a)
            sync(home_b, "aria", key_b)
            for home in (home_a, home_b):
                conn = __import__("sqlite3").connect(home / "state.db")
                self.assertIsNone(conn.execute("SELECT 1 FROM sessions WHERE id='chat-1'").fetchone())
                conn.close()

            sync(home_b, "aria", key_b)
            sync(home_a, "github", key_a)
            sync(home_b, "aria", key_b)
            for home in (home_a, home_b):
                conn = __import__("sqlite3").connect(home / "state.db")
                self.assertIsNone(conn.execute("SELECT 1 FROM sessions WHERE id='chat-1'").fetchone())
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='chat-1'").fetchone()[0], 0)
                conn.close()

    def test_status_ports_prefer_config_webapp_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config.yaml").write_text("webapp:\n  enabled: true\n  port: 9333\n", "utf-8")
            ports = hermes_sync.status_ports(home)
            self.assertEqual(ports[0], 9333)
            self.assertIn(9120, ports)


class HomeSafetyTests(unittest.TestCase):
    def test_sockets_fifos_locks_and_unrelated_cache_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / "memories").mkdir(parents=True)
            (home / "memories" / "MEMORY.md").write_text("keep\n", "utf-8")
            (home / "skills" / "demo").mkdir(parents=True)
            (home / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\n", "utf-8")
            (home / "cron").mkdir()
            (home / "cron" / "jobs.json").write_text('{"jobs": []}\n', "utf-8")
            (home / "cron" / "ticker.lock").write_text("lock\n", "utf-8")
            (home / "cron" / "heartbeat").write_text("beat\n", "utf-8")
            (home / "gateway.sock").write_text("not a socket file name only\n", "utf-8")
            sock_path = home / "gateway.loop-tick.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(sock_path))
            fifo = home / "cron" / "events.fifo"
            os.mkfifo(fifo)
            cache = home / "cache"
            cache.mkdir()
            large = cache / "blob.bin"
            chunk = b"\0" * (1024 * 1024)
            with large.open("wb") as handle:
                for _ in range(200):
                    handle.write(chunk)
            marker = home / "keep-me.txt"
            marker.write_text("untouched\n", "utf-8")

            source = root / "source"
            (source / "memories").mkdir(parents=True)
            (source / "memories" / "MEMORY.md").write_text("keep\n§\nnew\n", "utf-8")

            script = root / "cycle.py"
            script.write_text(
                "import sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import hermes_merge, hermes_sync\n"
                "home = Path(sys.argv[2])\n"
                "source = Path(sys.argv[3])\n"
                "work = Path(sys.argv[4])\n"
                "hermes_merge.merge_shared_tree(source, home)\n"
                "hermes_sync.pack_snapshot(home, work)\n",
                "utf-8",
            )
            work = root / "work"
            work.mkdir()
            proc = subprocess.Popen(
                [sys.executable, str(script), str(Path(__file__).resolve().parent), str(home), str(source), str(work)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            peak_kb = 0
            while proc.poll() is None:
                try:
                    status = Path(f"/proc/{proc.pid}/status").read_text("utf-8")
                except OSError:
                    break
                for line in status.splitlines():
                    if line.startswith("VmHWM:"):
                        peak_kb = max(peak_kb, int(line.split()[1]))
                time.sleep(0.02)
            stdout, stderr = proc.communicate()
            server.close()
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertGreater(peak_kb, 0)
            self.assertLess(peak_kb, 300 * 1024)
            self.assertTrue(sock_path.exists())
            self.assertTrue(fifo.exists())
            self.assertEqual(marker.read_text("utf-8"), "untouched\n")
            self.assertTrue(large.is_file())
            self.assertEqual(large.stat().st_size, 200 * 1024 * 1024)
            self.assertIn("new", (home / "memories" / "MEMORY.md").read_text("utf-8"))
            packed = work / "snapshot.tar.zst"
            extracted = root / "extracted"
            hermes_sync.extract_snapshot(packed, extracted)
            self.assertFalse((extracted / "cache").exists())
            self.assertFalse((extracted / "cron" / "ticker.lock").exists())
            self.assertFalse((extracted / "cron" / "heartbeat").exists())
            self.assertFalse((extracted / "cron" / "events.fifo").exists())
            self.assertFalse((extracted / "gateway.loop-tick.sock").exists())


if __name__ == "__main__":
    unittest.main()
