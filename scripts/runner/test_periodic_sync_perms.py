#!/usr/bin/env python3
"""The live periodic sync must not chown the Hermes home away from UID 10000."""

from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "hermes-runner.yml"


def test_periodic_sync_keeps_container_ownership() -> None:
    text = WORKFLOW.read_text("utf-8")
    start = text.index("Pull-merge-push every 15 minutes")
    end = text.index("Wait for tunnel-agent", start)
    block = text[start:end]
    assert "chown -R 10000:10000 \"$RUNNER_TEMP/hermes-data\"" not in block
    assert "chown -R \"$(id -u):$(id -g)\" \"$RUNNER_TEMP/hermes-data\"" not in block
    assert "-u '#10000'" in block


if __name__ == "__main__":
    test_periodic_sync_keeps_container_ownership()
    print("ok")
