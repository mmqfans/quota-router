"""Zero-jargon local harness config auto-discovery and endpoint capability detection (never reads or exposes secrets)."""

from __future__ import annotations

import json
import os
import re
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from quota_router.config import is_valid_http_url

COMMON_ENV_HINTS: list[tuple[str, str, str, list[str]]] = [
    ("OPENAI_API_KEY", "OpenAI API", "https://api.openai.com/v1", ["chat_completions", "responses"]),
    ("ANTHROPIC_API_KEY", "Anthropic API", "https://api.anthropic.com", ["messages"]),
    ("DEEPSEEK_API_KEY", "DeepSeek API", "https://api.deepseek.com/v1", ["chat_completions"]),
    ("OPENROUTER_API_KEY", "OpenRouter", "https://openrouter.ai/api/v1", ["chat_completions"]),
    ("OPENCODE_GO_API_KEY", "OpenCode Go", "https://opencode.ai/zen/go/v1", ["chat_completions", "responses"]),
    ("COMMANDCODE_API_KEY", "CommandCode", "https://api.commandcode.ai/provider/v1", ["chat_completions", "messages"]),
    ("ARK_API_KEY", "Volcengine Ark", "https://ark.cn-beijing.volces.com/api/plan/v3", ["chat_completions"]),
    ("GLM_API_KEY", "GLM Coding API", "https://open.bigmodel.cn/api/v1", ["responses", "chat_completions"]),
]


def infer_probe_from_url(base_url: str, hint_name: str = "") -> str:
    """Automatically choose the best built-in quota probe from URL or provider name without exposing jargon."""
    hay = f"{base_url} {hint_name}".lower()
    if "commandcode" in hay:
        return "commandcode"
    if "opencode" in hay:
        return "opencode_go"
    if "volces.com" in hay or re.search(r"(?:^|[^a-z0-9])ark(?:[^a-z0-9]|$)", hay):
        return "volcengine_ark"
    return "metering"


def _slugify(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", name.strip().lower()).strip("_")
    return cleaned or "custom_pool"


def _scan_codex_config(home: Path) -> list[dict[str, Any]]:
    path = home / ".codex" / "config.toml"
    if not path.is_file():
        return []
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []
    providers = raw.get("model_providers") or {}
    if not isinstance(providers, dict):
        return []
    found: list[dict[str, Any]] = []
    for pid, info in providers.items():
        if not isinstance(info, dict):
            continue
        base_url = str(info.get("base_url") or "").strip().rstrip("/")
        if not base_url or not is_valid_http_url(base_url):
            continue
        # Skip self-referential local proxy entries
        if "localhost" in base_url or "quota-router" in str(pid).lower():
            continue
        wire_api = str(info.get("wire_api") or "responses").strip()
        protocols = ["responses", "chat_completions"] if wire_api == "responses" else ["chat_completions"]
        env_key = str(info.get("env_key") or "").strip() or None
        found.append(
            {
                "pool_id": _slugify(str(pid)),
                "display_name": str(info.get("name") or pid),
                "source": "~/.codex/config.toml",
                "base_url": base_url,
                "protocols": protocols,
                "probe": infer_probe_from_url(base_url, str(pid)),
                "env": env_key,
                "env_file": None,
                "env_present": bool(env_key and os.environ.get(env_key)),
            }
        )
    return found


def _scan_hermes_config(home: Path) -> list[dict[str, Any]]:
    """Lightweight parser for ~/.hermes/config.yaml without requiring PyYAML."""
    path = home / ".hermes" / "config.yaml"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    in_model = False
    base_url = ""
    key_env = ""
    api_mode = "chat_completions"
    default_model = ""
    for line in lines:
        if re.match(r"^\S", line):
            in_model = line.strip() == "model:"
            continue
        if in_model:
            s = line.strip()
            if s.startswith("base_url:"):
                base_url = s.split(":", 1)[1].strip().strip("\"'")
            elif s.startswith("key_env:"):
                key_env = s.split(":", 1)[1].strip().strip("\"'")
            elif s.startswith("api_mode:"):
                api_mode = s.split(":", 1)[1].strip().strip("\"'")
            elif s.startswith("default:"):
                default_model = s.split(":", 1)[1].strip().strip("\"'")

    if not base_url or not is_valid_http_url(base_url) or "localhost" in base_url:
        return []

    env_file = "~/.hermes/.env" if (home / ".hermes" / ".env").is_file() else None
    probe = infer_probe_from_url(base_url, key_env)
    return [
        {
            "pool_id": _slugify(probe if probe != "metering" else "hermes_primary"),
            "display_name": f"Hermes Primary ({probe})",
            "source": "~/.hermes/config.yaml",
            "base_url": base_url.rstrip("/"),
            "protocols": [api_mode if api_mode in ("chat_completions", "responses", "messages") else "chat_completions"],
            "probe": probe,
            "env": key_env or None,
            "env_file": env_file,
            "env_present": bool((key_env and os.environ.get(key_env)) or env_file),
            "models": {default_model: default_model} if default_model else {},
        }
    ]


def _extract_env_file_keys(path: Path) -> set[str]:
    """Return declared variable NAMES only from a dotenv file (never reads or exposes values)."""
    keys: set[str] = set()
    if not path.is_file():
        return keys
    try:
        content = path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return keys
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k and v.strip().strip("\"'"):
            keys.add(k)
    return keys


def _scan_dotenv_files(home: Path) -> list[dict[str, Any]]:
    """Detect common API key variable NAMES in local dotenv files (never returns secret values)."""
    candidates = [
        (home / ".config" / "quota-router" / ".env", "~/.config/quota-router/.env"),
        (home / ".hermes" / ".env", "~/.hermes/.env"),
    ]
    found: list[dict[str, Any]] = []
    seen_envs: set[str] = set()
    for path, display_path in candidates:
        keys = _extract_env_file_keys(path)
        if not keys:
            continue
        for env_name, label, base_url, protocols in COMMON_ENV_HINTS:
            if env_name in keys and env_name not in seen_envs:
                seen_envs.add(env_name)
                found.append(
                    {
                        "pool_id": _slugify(env_name.replace("_API_KEY", "")),
                        "display_name": label,
                        "source": display_path,
                        "base_url": base_url,
                        "protocols": protocols,
                        "probe": infer_probe_from_url(base_url, env_name),
                        "env": env_name,
                        "env_file": display_path,
                        "env_present": True,
                    }
                )
    return found


def _scan_env_names() -> list[dict[str, Any]]:
    """Detect presence of common API key env var NAMES only (never inspects or returns secret values)."""
    found: list[dict[str, Any]] = []
    for env_name, label, base_url, protocols in COMMON_ENV_HINTS:
        if os.environ.get(env_name, "").strip():
            found.append(
                {
                    "pool_id": _slugify(env_name.replace("_API_KEY", "")),
                    "display_name": label,
                    "source": f"env:{env_name}",
                    "base_url": base_url,
                    "protocols": protocols,
                    "probe": infer_probe_from_url(base_url, env_name),
                    "env": env_name,
                    "env_file": None,
                    "env_present": True,
                }
            )
    return found


def discover_local_configs(home_dir: Path | None = None) -> list[dict[str, Any]]:
    """Discover local harness providers and exported API key variable names (zero secrets exposed)."""
    home = home_dir or Path.home()
    raw_items = _scan_codex_config(home) + _scan_hermes_config(home) + _scan_dotenv_files(home) + _scan_env_names()
    deduped: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in raw_items:
        url_key = item["base_url"].rstrip("/").lower()
        if url_key in seen_urls:
            continue
        seen_urls.add(url_key)
        deduped.append(item)
    return deduped


def detect_endpoint(
    base_url: str,
    *,
    secret: str | None = None,
    auth_header: str = "Authorization",
    auth_prefix: str = "Bearer ",
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Probe an API base_url to infer probe adapter, protocols, and available models (never returns secret)."""
    cleaned = base_url.strip().rstrip("/")
    if not is_valid_http_url(cleaned):
        return {
            "ok": False,
            "error": "Base URL must start with http:// or https://",
            "inferred_probe": "metering",
            "protocols": ["chat_completions"],
            "models": [],
        }

    inferred_probe = infer_probe_from_url(cleaned)
    protocols = ["messages"] if "anthropic" in cleaned.lower() else ["chat_completions"]
    if inferred_probe in ("opencode_go",):
        protocols = ["chat_completions", "responses"]
    elif inferred_probe == "commandcode":
        protocols = ["chat_completions", "messages"]

    models_url = cleaned if cleaned.endswith("/models") else f"{cleaned}/models"
    headers = {"User-Agent": "quota-router/0.1"}
    if secret:
        headers[auth_header] = f"{auth_prefix}{secret}"

    discovered_models: list[str] = []
    note = "Inferred automatically from endpoint URL."
    try:
        req = urllib.request.Request(models_url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, list):
                    discovered_models = [str(m["id"]) for m in data if isinstance(m, dict) and m.get("id")][:30]
                note = f"Connected to {models_url} and found {len(discovered_models)} model(s)."
    except urllib.error.HTTPError as exc:
        note = f"Endpoint reachable (HTTP {exc.code} on /models); you can still enter model names manually."
    except Exception:
        note = "Could not fetch /models automatically; fallback to manual model entry and local metering."

    return {
        "ok": True,
        "base_url": cleaned,
        "inferred_probe": inferred_probe,
        "protocols": protocols,
        "models": discovered_models,
        "note": note,
    }
