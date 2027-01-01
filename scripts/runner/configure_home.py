#!/usr/bin/env python3
"""Idempotent Hermes home setup for the GitHub Actions runner.

Writes runner-required Webapp bind settings, seeds an unconfigured model
default, upserts provider keys into ``.env``, and seeds the OpenRouter and
NVIDIA picker lists from each provider's live ``/models`` catalog. Secrets
are never printed, and a model list the user already changed is left alone.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import urllib.error
import urllib.request
from pathlib import Path

OPENROUTER_DEFAULT_MODEL = "z-ai/glm-5.3"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
NVIDIA_MODELS_URL = "https://integrate.api.nvidia.com/v1/models"
LIVE_MODELS_MARKER = ".runner-live-models.json"

# Image/video generation rows are not chat models. Everything else from the
# live /models listing is kept, including models that do not advertise tools.
_GENERATION_ID_RE = re.compile(
    r"(?i)(?:^|[/_.-])(?:"
    r"image(?:[/_.-]gen(?:eration)?)?|"
    r"video(?:[/_.-]gen(?:eration)?)?|"
    r"text[/_.-]to[/_.-](?:image|video)|"
    r"stable-diffusion|sdxl|flux"
    r")(?=$|[/_.-])"
)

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


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _generation_only(item: dict) -> bool:
    model_id = str(item.get("id") or "").strip()
    if _GENERATION_ID_RE.search(model_id):
        return True
    architecture = item.get("architecture")
    if not isinstance(architecture, dict):
        return False
    outputs = architecture.get("output_modalities")
    if not isinstance(outputs, list) or not outputs:
        return False
    kinds = {str(value or "").strip().lower() for value in outputs if str(value or "").strip()}
    return bool(kinds & {"image", "video"}) and not bool(kinds & {"text", "chat"})


def fetch_live_model_ids(url: str, api_key: str = "", timeout: float = 20.0) -> list[str]:
    """Return chat model ids from an OpenAI-style ``/models`` listing."""
    headers = {"Accept": "application/json", "User-Agent": "hermes-runner-configure"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError(f"model listing at {url} has no data array")
    ids: list[str] = []
    seen: set[str] = set()
    skipped_tools = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id.lower() in seen or _generation_only(item):
            continue
        params = item.get("supported_parameters")
        if isinstance(params, list) and "tools" not in params:
            skipped_tools += 1
        seen.add(model_id.lower())
        ids.append(model_id)
    if skipped_tools:
        print(
            f"[configure] {url} includes {skipped_tools} models that do not advertise tools; "
            "keeping them so the picker can show the full live catalog."
        )
    return ids


def _with_default(model_ids: list[str], default: str) -> list[str]:
    if default and default not in model_ids:
        return [default, *model_ids]
    if default and model_ids and model_ids[0] != default:
        return [default, *[model_id for model_id in model_ids if model_id != default]]
    return list(model_ids)


def _read_marker(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    out: dict[str, list[str]] = {}
    for key, value in payload.items():
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            out[str(key)] = list(value)
    return out


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _nested_block(lines: list[str], start: int, end: int, key: str, indent: int) -> tuple[int, int] | None:
    key_re = re.compile(rf"^ {{{indent}}}{re.escape(key)}:\s*(.*)$")
    found = None
    for i in range(start, end):
        if lines[i].lstrip().startswith("#") or not lines[i].strip():
            continue
        if _indent_of(lines[i]) < indent:
            break
        if key_re.match(lines[i].rstrip("\n")):
            found = i
            break
    if found is None:
        return None
    block_end = end
    for j in range(found + 1, end):
        if not lines[j].strip() or lines[j].lstrip().startswith("#"):
            continue
        if _indent_of(lines[j]) <= indent:
            block_end = j
            break
    return found, block_end


def _models_list_in_block(lines: list[str], start: int, end: int) -> list[str] | None:
    """Return the ``models:`` string list, or None when it is absent or not a list."""
    span = _nested_block(lines, start + 1, end, "models", 4)
    if span is None:
        return None
    model_start, model_end = span
    header_rest = lines[model_start].split(":", 1)[1].strip()
    if header_rest and header_rest not in ("[]",):
        return None
    ids: list[str] = []
    for line in lines[model_start + 1 : model_end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not stripped.startswith("- "):
            return None
        ids.append(_unquote(stripped[2:].split("#", 1)[0]))
    return ids


def _render_models_block(model_ids: list[str]) -> list[str]:
    lines = ["    models:\n"]
    for model_id in model_ids:
        lines.append(f"      - {_yaml_quote(model_id)}\n")
    return lines


def ensure_provider_models(text: str, provider: str, model_ids: list[str], previous: list[str] | None) -> tuple[str, bool]:
    """Write ``providers.<provider>.models`` when the list is absent or still the runner snapshot.

    A list the user (or the app) changed is left alone. The block sets no ``api`` /
    ``base_url``, so the built-in provider keeps its own endpoint and key.
    """
    if not model_ids:
        return text, False
    lines = _ensure_trailing_newline(text).splitlines(keepends=True)
    spans = _top_level_spans(lines)
    if "providers" not in spans:
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.append("providers:\n")
        lines.append(f"  {provider}:\n")
        lines.extend(_render_models_block(model_ids))
        return "".join(lines), True

    start, end = spans["providers"]
    if lines[start].strip() not in ("providers:", "providers: {}"):
        return text, False
    if lines[start].strip() == "providers: {}":
        lines[start] = "providers:\n"
        end = start + 1

    provider_span = _nested_block(lines, start + 1, end, provider, 2)
    if provider_span is None:
        insert_at = end
        lines[insert_at:insert_at] = [f"  {provider}:\n", *_render_models_block(model_ids)]
        return "".join(lines), True

    provider_start, provider_end = provider_span
    current = _models_list_in_block(lines, provider_start, provider_end)
    models_span = _nested_block(lines, provider_start + 1, provider_end, "models", 4)
    if models_span is not None and current is None:
        # A mapping or scalar models value is user/app metadata. Do not replace it.
        return text, False
    if current:
        managed = previous is not None and set(current) == set(previous)
        if not managed:
            return text, False
        if current == model_ids:
            return text, False
        model_start, model_end = models_span
        lines[model_start:model_end] = _render_models_block(model_ids)
        return "".join(lines), True

    lines[provider_start + 1 : provider_start + 1] = _render_models_block(model_ids)
    return "".join(lines), True


def _configured_models(text: str, provider: str) -> list[str] | None:
    lines = _ensure_trailing_newline(text).splitlines(keepends=True)
    spans = _top_level_spans(lines)
    if "providers" not in spans:
        return None
    start, end = spans["providers"]
    provider_span = _nested_block(lines, start + 1, end, provider, 2)
    if provider_span is None:
        return None
    return _models_list_in_block(lines, provider_span[0], provider_span[1])


def seed_live_model_lists(home: Path, text: str, *, openrouter: bool, nvidia: bool, fetch=fetch_live_model_ids) -> str:
    """Extend the built-in picker lists with the live catalogs.

    Hermes has no config flag that disables OpenRouter curation. The official
    image does prepend ``providers.<built-in>.models`` onto the discovered list,
    so the runner writes the live ids there. Fetch failures leave the existing
    picker behavior unchanged.
    """
    marker_path = home / LIVE_MODELS_MARKER
    marker = _read_marker(marker_path)
    targets = []
    if openrouter:
        targets.append(("openrouter", OPENROUTER_MODELS_URL, "OPENROUTER_API_KEY", OPENROUTER_DEFAULT_MODEL))
    if nvidia:
        targets.append(("nvidia", NVIDIA_MODELS_URL, "NVIDIA_API_KEY", NVIDIA_DEFAULT_MODEL))

    updated = dict(marker)
    for provider, url, env_name, default in targets:
        api_key = (os.environ.get(env_name) or "").strip()
        try:
            live_ids = fetch(url, api_key)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, OSError) as exc:
            print(f"[configure] Live {provider} model listing unavailable ({type(exc).__name__}); leaving the picker catalog unchanged.")
            continue
        model_ids = _with_default(live_ids, default)
        text, wrote = ensure_provider_models(text, provider, model_ids, marker.get(provider))
        if wrote or _configured_models(text, provider) == model_ids:
            updated[provider] = model_ids
        print(f"[configure] {provider} live catalog: {len(live_ids)} models; picker seed {'updated' if wrote else 'unchanged'} ({len(model_ids)} ids).")

    if updated != marker:
        marker_path.write_text(json.dumps(updated, indent=2) + "\n", "utf-8")
    return text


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
    text = seed_live_model_lists(home, text, openrouter=openrouter_key, nvidia=nvidia_key)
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
