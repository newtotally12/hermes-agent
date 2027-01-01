#!/usr/bin/env python3
"""Regression checks for runner live model-list seeding."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import configure_home


class LiveModelSeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._old_or = os.environ.get("OPENROUTER_API_KEY")
        self._old_nv = os.environ.get("NVIDIA_API_KEY")
        os.environ["OPENROUTER_API_KEY"] = "sk-or-test-key"
        os.environ["NVIDIA_API_KEY"] = "nvapi-test-key"

    def tearDown(self) -> None:
        self._restore("OPENROUTER_API_KEY", self._old_or)
        self._restore("NVIDIA_API_KEY", self._old_nv)
        self.tmp.cleanup()

    @staticmethod
    def _restore(key: str, value: str | None) -> None:
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def _fetch(self, url: str, api_key: str = "") -> list[str]:
        if "openrouter" in url:
            return ["openai/gpt-4o", "z-ai/glm-5.3", "anthropic/claude-sonnet-5.6"]
        return ["google/gemma-3-4b-it", "nvidia/nemotron-3.5-super-vl-120b-a12b"]

    def test_seeds_live_lists_and_keeps_defaults(self) -> None:
        text = configure_home.seed_live_model_lists(
            self.home,
            "model:\n  provider: openrouter\n  default: z-ai/glm-5.3\n",
            openrouter=True,
            nvidia=True,
            fetch=self._fetch,
        )
        self.assertIn('default: z-ai/glm-5.3', text)
        self.assertIn('  openrouter:\n    models:\n      - "z-ai/glm-5.3"\n', text)
        self.assertIn('      - "openai/gpt-4o"\n', text)
        self.assertIn('  nvidia:\n    models:\n      - "nvidia/nemotron-3.5-super-vl-120b-a12b"\n', text)
        self.assertIn('      - "google/gemma-3-4b-it"\n', text)
        self.assertNotIn("base_url:", text)
        self.assertNotIn("api:", text)

    def test_refresh_updates_runner_snapshot_but_not_user_edits(self) -> None:
        first = configure_home.seed_live_model_lists(
            self.home, "", openrouter=True, nvidia=False, fetch=self._fetch
        )

        def newer(url: str, api_key: str = "") -> list[str]:
            return ["z-ai/glm-5.3", "openai/gpt-4o", "new/model"]

        refreshed = configure_home.seed_live_model_lists(
            self.home, first, openrouter=True, nvidia=False, fetch=newer
        )
        self.assertIn('      - "new/model"\n', refreshed)

        edited = refreshed.replace('      - "new/model"\n', '      - "user/custom-model"\n')
        kept = configure_home.seed_live_model_lists(
            self.home, edited, openrouter=True, nvidia=False, fetch=newer
        )
        self.assertIn('      - "user/custom-model"\n', kept)
        self.assertNotIn('      - "new/model"\n', kept)

    def test_fetch_failure_leaves_config_unchanged(self) -> None:
        def boom(url: str, api_key: str = "") -> list[str]:
            raise TimeoutError("slow")

        original = "model:\n  provider: openrouter\n  default: z-ai/glm-5.3\n"
        text = configure_home.seed_live_model_lists(
            self.home, original, openrouter=True, nvidia=True, fetch=boom
        )
        self.assertEqual(text, original)
        self.assertNotIn("providers:", text)

    def test_generation_rows_are_dropped(self) -> None:
        self.assertTrue(configure_home._generation_only({"id": "black-forest-labs/flux-1.1"}))
        self.assertFalse(configure_home._generation_only({"id": "z-ai/glm-5.3"}))
        self.assertTrue(
            configure_home._generation_only(
                {"id": "vendor/picture", "architecture": {"output_modalities": ["image"]}}
            )
        )


if __name__ == "__main__":
    unittest.main()
