#!/usr/bin/env python3
"""Idempotent Hermes home setup for the GitHub Actions runner.

Writes runner-required Webapp bind settings, seeds an unconfigured model
default, and upserts provider keys into ``.env`` without printing secrets
or rewriting unrelated user config.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
from pathlib import Path

OPENROUTER_DEFAULT_MODEL = "z-ai/glm-5.3"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"

PROVIDER_ENV_KEYS = (
    "OPENROUTER_API_KEY",
    "NVIDIA_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "NOUS_API_KEY",
)

_TOP_KEY = re.compile(r"^([A-Za-z0-9_]+):(.*)$")
_MODEL_SCALAR = re.compile(r"""^model:\s*(?:""|'')\s*$""")
_ENV_ASSIGN = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=")


def _read(path: Path) -> str:
    return path.read_text("utf-8") if path.exists() else ""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(text, "utf-8")


def _ensure_trailing_newline(text: str) -> str:
    if text and not text.endswith("\n"):
        return text + "\n"
    return text


def _top_level_spans(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Map top-level YAML keys to [start, end) line indexes."""
    starts: list[tuple[str, int]] = []
    for i, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in " \t":
            continue
        match = _TOP_KEY.match(line)
        if match:
            starts.append((match.group(1), i))
    spans: dict[str, tuple[int, int]] = {}
    for idx, (key, start) in enumerate(starts):
        end = starts[idx + 1][1] if idx + 1 < len(starts) else len(lines)
        spans[key] = (start, end)
    return spans


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _mapping_fields(lines: list[str], start: int, end: int) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in lines[start + 1 : end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[0] not in " \t":
            break
        if ":" not in stripped:
            continue
        key, raw = stripped.split(":", 1)
        fields[key.strip()] = _unquote(raw.split("#", 1)[0])
    return fields


def _set_mapping_key(lines: list[str], start: int, end: int, key: str, rendered: str) -> tuple[list[str], int]:
    """Set ``key`` inside a top-level mapping. Returns updated lines and new end."""
    key_re = re.compile(rf"^([ \t]+){re.escape(key)}:\s*")
    for i in range(start + 1, end):
        if key_re.match(lines[i]) and not lines[i].lstrip().startswith("#"):
            indent = key_re.match(lines[i]).group(1)
            lines[i] = f"{indent}{key}: {rendered}\n"
            return lines, end
    insert_at = start + 1
    lines.insert(insert_at, f"  {key}: {rendered}\n")
    return lines, end + 1


def ensure_webapp(text: str, public_url: str) -> str:
    public_url = public_url.rstrip("/")
    desired = {
        "enabled": "true",
        "host": "127.0.0.1",
        "port": "9120",
        "public_url": f'"{public_url}"',
    }
    lines = _ensure_trailing_newline(text).splitlines(keepends=True)
    spans = _top_level_spans(lines)
    if "webapp" not in spans:
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.append("webapp:\n")
        for key, value in desired.items():
            lines.append(f"  {key}: {value}\n")
        return "".join(lines)

    start, end = spans["webapp"]
    header = lines[start]
    if header.strip() != "webapp:":
        # Replace a non-mapping webapp value with the runner mapping.
        lines[start:end] = ["webapp:\n"] + [f"  {k}: {v}\n" for k, v in desired.items()]
        return "".join(lines)

    for key, value in desired.items():
        lines, end = _set_mapping_key(lines, start, end, key, value)
        start, end = _top_level_spans(lines)["webapp"]
    return "".join(lines)


def _model_unconfigured(text: str) -> bool:
    lines = _ensure_trailing_newline(text).splitlines(keepends=True)
    spans = _top_level_spans(lines)
    if "model" not in spans:
        return True
    start, end = spans["model"]
    header = lines[start]
    rest = header.split(":", 1)[1].strip()
    if rest in ("", '""', "''"):
        if rest:
            return True
        fields = _mapping_fields(lines, start, end)
        provider = (fields.get("provider") or "").strip().lower()
        default = (fields.get("default") or fields.get("model") or "").strip()
        if default:
            return False
        return provider in ("", "auto")
    return False


def ensure_model_default(text: str, *, openrouter: bool, nvidia: bool) -> str:
    if not _model_unconfigured(text):
        return text
    if openrouter:
        provider, default = "openrouter", OPENROUTER_DEFAULT_MODEL
    elif nvidia:
        provider, default = "nvidia", NVIDIA_DEFAULT_MODEL
    else:
        return text

    lines = _ensure_trailing_newline(text).splitlines(keepends=True)
    spans = _top_level_spans(lines)
    if "model" not in spans:
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.extend(
            [
                "model:\n",
                f'  provider: "{provider}"\n',
                f'  default: "{default}"\n',
            ]
        )
        return "".join(lines)

    start, end = spans["model"]
    if _MODEL_SCALAR.match(lines[start].rstrip("\n")):
        lines[start] = "model:\n"
        lines.insert(start + 1, f'  provider: "{provider}"\n')
        lines.insert(start + 2, f'  default: "{default}"\n')
        return "".join(lines)

    lines, end = _set_mapping_key(lines, start, end, "provider", f'"{provider}"')
    start, end = _top_level_spans(lines)["model"]
    lines, end = _set_mapping_key(lines, start, end, "default", f'"{default}"')
    return "".join(lines)


def _fallback_has_nvidia(lines: list[str], start: int, end: int) -> bool:
    block = "".join(lines[start:end])
    return bool(re.search(r"(?m)^\s+provider:\s*[\"']?nvidia[\"']?\s*$", block))


def _fallback_is_empty(lines: list[str], start: int, end: int) -> bool:
    header_rest = lines[start].split(":", 1)[1].strip()
    if header_rest in ("[]",):
        return True
    for line in lines[start + 1 : end]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return False
    return True


def ensure_nvidia_fallback(text: str, *, nvidia: bool, primary_is_nvidia: bool) -> str:
    if not nvidia or primary_is_nvidia:
        return text
    lines = _ensure_trailing_newline(text).splitlines(keepends=True)
    spans = _top_level_spans(lines)
    entry = [
        "  - provider: nvidia\n",
        f'    model: "{NVIDIA_DEFAULT_MODEL}"\n',
    ]
    if "fallback_providers" not in spans:
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.append("fallback_providers:\n")
        lines.extend(entry)
        return "".join(lines)

    start, end = spans["fallback_providers"]
    if _fallback_has_nvidia(lines, start, end):
        return text
    if not _fallback_is_empty(lines, start, end):
        # User already customized the chain; NVIDIA stays selectable via its API key.
        return text
    lines[start] = "fallback_providers:\n"
    lines[start + 1 : end] = entry
    return "".join(lines)


def _current_primary_is_nvidia(text: str) -> bool:
    lines = _ensure_trailing_newline(text).splitlines(keepends=True)
    spans = _top_level_spans(lines)
    if "model" not in spans:
        return False
    start, end = spans["model"]
    fields = _mapping_fields(lines, start, end)
    return (fields.get("provider") or "").strip().lower() == "nvidia"


def _quote_env(value: str) -> str:
    if value == "" or re.search(r'[\s#"\'\\]', value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def upsert_env(path: Path, updates: dict[str, str]) -> None:
    existing = _read(path)
    lines = existing.splitlines(keepends=True)
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        match = _ENV_ASSIGN.match(line)
        if match and match.group(1) in updates:
            key = match.group(1)
            if key not in seen:
                out.append(f"{key}={_quote_env(updates[key])}\n")
                seen.add(key)
            continue
        out.append(line if line.endswith("\n") else line + "\n")
    missing = [key for key in updates if key not in seen]
    if missing:
        if out and out[-1].strip():
            out.append("\n")
        for key in missing:
            out.append(f"{key}={_quote_env(updates[key])}\n")
    _write(path, "".join(out))
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def seed_provider_env_blob(path: Path, blob: str) -> None:
    if path.exists() or not blob.strip():
        return
    _write(path, blob if blob.endswith("\n") else blob + "\n")
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def configure_home(home: Path, public_url: str, seed_config: Path | None = None) -> None:
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = home / "config.yaml"
    if not cfg_path.exists():
        if seed_config and seed_config.is_file():
            cfg_path.write_text(seed_config.read_text("utf-8"), "utf-8")
        else:
            cfg_path.write_text("", "utf-8")

    env_blob = os.environ.get("HERMES_PROVIDER_ENV", "")
    seed_provider_env_blob(home / ".env", env_blob)

    updates: dict[str, str] = {}
    for key in PROVIDER_ENV_KEYS:
        value = (os.environ.get(key) or "").strip()
        if value:
            updates[key] = value
    nvidia_key = bool(updates.get("NVIDIA_API_KEY"))
    openrouter_key = bool(updates.get("OPENROUTER_API_KEY"))
    if nvidia_key:
        env_text = _read(home / ".env")
        if not re.search(r"(?m)^(?:export\s+)?NVIDIA_BASE_URL=", env_text):
            updates["NVIDIA_BASE_URL"] = NVIDIA_BASE_URL
    if updates:
        upsert_env(home / ".env", updates)

    text = _read(cfg_path)
    text = ensure_webapp(text, public_url)
    text = ensure_model_default(text, openrouter=openrouter_key, nvidia=nvidia_key)
    text = ensure_nvidia_fallback(
        text,
        nvidia=nvidia_key,
        primary_is_nvidia=_current_primary_is_nvidia(text),
    )
    _write(cfg_path, text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Configure a runner Hermes home")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--public-url", required=True)
    parser.add_argument("--seed-config", type=Path, default=None)
    args = parser.parse_args()
    configure_home(args.home, args.public_url, args.seed_config)
    print(f"[configure] Updated Hermes home at {args.home}")


if __name__ == "__main__":
    main()
