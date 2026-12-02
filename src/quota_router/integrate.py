"""Safe harness integration (dry-run, backup, revert including newly created files) and zero-invasion launcher."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from quota_router.config import DEFAULT_DATA_DIR, RouterConfig
from quota_router.daemon import check_readyz, start_daemon

BACKUP_DIR = DEFAULT_DATA_DIR / "backups"
CODEX_BLOCK_BEGIN = "# >>> quota-router managed block >>>"
CODEX_BLOCK_END = "# <<< quota-router managed block <<<"
_SAFE_TIER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _record_manifest_and_backup(target: Path, harness: str, backup_dir: Path = BACKUP_DIR) -> Path | None:
    """Always write a revert manifest, backing up the original file if it existed or recording existed=False."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak_path: Path | None = None
    existed = target.exists()
    if existed:
        bak_path = backup_dir / f"{harness}-{target.name}.{ts}.bak"
        shutil.copy2(target, bak_path)
    manifest = backup_dir / f"{harness}-latest.json"
    manifest.write_text(
        json.dumps(
            {
                "harness": harness,
                "target": str(target),
                "existed": existed,
                "backup": str(bak_path) if bak_path else None,
                "created_at": ts,
            },
            indent=2,
            allow_nan=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return bak_path


def revert_harness(harness: str, backup_dir: Path = BACKUP_DIR) -> tuple[bool, str]:
    manifest = backup_dir / f"{harness}-latest.json"
    if not manifest.is_file():
        return False, f"No backup manifest found for harness '{harness}' in {backup_dir}."
    data = json.loads(manifest.read_text(encoding="utf-8"))
    target = Path(data["target"])
    existed = data.get("existed", True)
    if not existed:
        if target.exists():
            target.unlink()
            return True, f"Removed newly created file {target} (did not exist before integration)."
        return True, f"Target {target} already absent."
    bak_raw = data.get("backup")
    bak = Path(bak_raw) if bak_raw else None
    if not bak or not bak.is_file():
        return False, f"Backup file missing: {bak}"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bak, target)
    return True, f"Restored {target} from {bak}"


def _find_repo_root() -> Path | None:
    for root in (Path(__file__).resolve().parents[2], Path.cwd(), Path(__file__).resolve().parent / "data" / "bundled"):
        if (root / "skills" / "quota-router" / "SKILL.md").is_file():
            return root
    return None


def _find_bundled_skill() -> Path | None:
    root = _find_repo_root()
    return (root / "skills" / "quota-router" / "SKILL.md") if root else None


def _install_hermes_plugin(home: Path) -> str | None:
    """Copy the unified Hermes plugin (plugin.yaml, __init__.py, desktop/plugin.js, SKILL.md) into ~/.hermes/plugins/quota-router/."""
    root = _find_repo_root()
    if root is None:
        return None
    plugin_dst = home / ".hermes" / "plugins" / "quota-router"
    files = [
        "plugin.yaml",
        "__init__.py",
        "desktop/plugin.js",
        "skills/quota-router/SKILL.md",
    ]
    copied = False
    for rel in files:
        src = root / rel
        if src.is_file():
            dst = plugin_dst / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied = True
    return str(plugin_dst) if copied else None


def integrate_harness(
    harness: str,
    config: RouterConfig,
    *,
    apply: bool = False,
    home_dir: Path | None = None,
    backup_dir: Path = BACKUP_DIR,
) -> dict[str, Any]:
    """Preview (--dry-run default) or apply non-destructive integration for agy, hermes, or codex."""
    home = home_dir or Path.home()
    proxy_base = f"http://{config.server.host}:{config.server.port}/v1"
    py_bin = sys.executable
    cfg_arg = f'"{config.config_path}"' if config.config_path else ""

    if harness == "codex":
        target = home / ".codex" / "config.toml"
        block = (
            f"\n{CODEX_BLOCK_BEGIN}\n"
            f"[model_providers.quota-router]\n"
            f'name = "quota-router"\n'
            f'base_url = "{proxy_base}"\n'
            f'wire_api = "responses"\n\n'
            f"[mcp_servers.quota-router]\n"
            f'command = "{py_bin}"\n'
            f'args = ["-m", "quota_router"'
            + (f', "--config", {cfg_arg}' if cfg_arg else "")
            + ', "mcp"]\n'
            f"{CODEX_BLOCK_END}\n"
        )
        action = f"Append non-destructive [model_providers.quota-router] & [mcp_servers.quota-router] to {target}"
        if not apply:
            return {
                "harness": "codex",
                "applied": False,
                "target": str(target),
                "action": action,
                "preview": block.strip(),
                "usage_hint": "Activate per-session with: codex -c model_provider=quota-router -c model=auto:long (or `qrouter run codex`)",
            }
        existing = target.read_text(encoding="utf-8") if target.is_file() else ""
        bak = _record_manifest_and_backup(target, "codex", backup_dir=backup_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        if CODEX_BLOCK_BEGIN in existing and CODEX_BLOCK_END in existing:
            pre = existing.split(CODEX_BLOCK_BEGIN, 1)[0].rstrip()
            post = existing.split(CODEX_BLOCK_END, 1)[1].lstrip()
            updated = (pre + "\n" if pre else "") + block.lstrip("\n") + ("\n" + post if post else "")
        else:
            updated = (existing.rstrip() + "\n" if existing.strip() else "") + block.lstrip("\n")
        target.write_text(updated, encoding="utf-8")
        return {
            "harness": "codex",
            "applied": True,
            "target": str(target),
            "backup": str(bak) if bak else None,
            "usage_hint": "Activate per-session with: codex -c model_provider=quota-router -c model=auto:long",
        }

    if harness == "agy":
        skill_src = _find_bundled_skill()
        skill_dst = home / ".agents" / "skills" / "quota-router" / "SKILL.md"
        mcp_snippet = {
            "mcpServers": {
                "quota-router": {
                    "command": py_bin,
                    "args": ["-m", "quota_router"]
                    + (["--config", config.config_path] if config.config_path else [])
                    + ["mcp"],
                }
            }
        }
        if not apply:
            return {
                "harness": "agy",
                "applied": False,
                "target": str(skill_dst),
                "action": f"Install universal SKILL.md to {skill_dst}",
                "mcp_config_snippet": mcp_snippet,
            }
        if skill_src is None:
            raise FileNotFoundError("Bundled skills/quota-router/SKILL.md not found.")
        bak = _record_manifest_and_backup(skill_dst, "agy", backup_dir=backup_dir)
        skill_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(skill_src, skill_dst)
        return {
            "harness": "agy",
            "applied": True,
            "target": str(skill_dst),
            "backup": str(bak) if bak else None,
            "mcp_config_snippet": mcp_snippet,
        }

    if harness == "hermes":
        profile_dir = home / ".hermes" / "profiles" / "quota-router"
        profile_cfg = profile_dir / "config.yaml"
        yaml_content = (
            "# Non-destructive Hermes profile routed through quota-router\n"
            "model:\n"
            "  default: auto:long\n"
            "  provider: custom\n"
            f"  base_url: {proxy_base}\n"
            "  key_env: QROUTER_API_KEY\n"
            "  api_mode: chat_completions\n"
            "mcp_servers:\n"
            "  quota-router:\n"
            f"    command: {py_bin}\n"
            "    args:\n"
            "      - -m\n"
            "      - quota_router\n"
            + (f"      - --config\n      - {config.config_path}\n" if config.config_path else "")
            + "      - mcp\n"
            + "    enabled: true\n"
        )
        plugin_dst = home / ".hermes" / "plugins" / "quota-router"
        if not apply:
            return {
                "harness": "hermes",
                "applied": False,
                "target": str(profile_cfg),
                "plugin_target": str(plugin_dst),
                "action": (
                    f"Create isolated Hermes profile at {profile_cfg} and install Hermes Desktop/Agent plugin at {plugin_dst}"
                ),
                "preview": yaml_content.strip(),
                "usage_hint": "Use with: hermes -p quota-router chat (and click Quota Router in Hermes Desktop sidebar or Plugins page)",
            }
        bak = _record_manifest_and_backup(profile_cfg, "hermes", backup_dir=backup_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_cfg.write_text(yaml_content, encoding="utf-8")
        installed_plugin = _install_hermes_plugin(home)
        return {
            "harness": "hermes",
            "applied": True,
            "target": str(profile_cfg),
            "plugin_target": installed_plugin,
            "backup": str(bak) if bak else None,
            "usage_hint": "Use with: hermes -p quota-router chat (and click Quota Router in Hermes Desktop sidebar or Plugins page)",
        }

    return {
        "harness": harness,
        "applied": False,
        "action": "Generic harness integration via environment variables + MCP",
        "env_vars": {
            "OPENAI_BASE_URL": proxy_base,
            "OPENAI_API_KEY": "qrouter-local",
            "ANTHROPIC_BASE_URL": f"http://{config.server.host}:{config.server.port}",
            "ANTHROPIC_API_KEY": "qrouter-local",
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
        },
        "usage_hint": f"Or launch zero-invasion via: qrouter run {harness}",
    }


def run_harness(
    harness: str,
    extra_args: list[str],
    config: RouterConfig,
    *,
    tier: str = "long",
    auto_start: bool = True,
) -> int:
    """Zero-invasion launcher: validates tier, ensures proxy is healthy, injects temp overrides, runs harness."""
    if not _SAFE_TIER_RE.match(tier):
        print(f"[quota-router] Invalid tier name '{tier}' (must match [A-Za-z0-9_.-]+).", file=sys.stderr)
        return 2

    host = config.server.host
    port = config.server.port
    if not check_readyz(host, port):
        if not auto_start:
            print(f"[quota-router] Proxy not ready at http://{host}:{port}. Run `qrouter start` first.", file=sys.stderr)
            return 1
        ok, msg = start_daemon(config_path=config.config_path, host=host, port=port)
        if not ok:
            print(f"[quota-router] Failed to start proxy: {msg}", file=sys.stderr)
            return 1

    proxy_root = f"http://{host}:{port}"
    proxy_v1 = f"{proxy_root}/v1"
    env = os.environ.copy()
    env["OPENAI_BASE_URL"] = proxy_v1
    env["OPENAI_API_KEY"] = env.get("QROUTER_AUTH_TOKEN", "qrouter-local")
    env["ANTHROPIC_BASE_URL"] = proxy_root
    env["ANTHROPIC_API_KEY"] = env.get("QROUTER_AUTH_TOKEN", "qrouter-local")
    env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"

    bin_map = {
        "claude": "claude",
        "cc": "claude",
        "codex": "codex",
        "hermes": "hermes",
        "dsh": "dsh",
    }
    binary = bin_map.get(harness, harness)
    resolved = shutil.which(binary)
    if not resolved:
        print(f"[quota-router] Harness binary '{binary}' not found on PATH.", file=sys.stderr)
        return 127

    cmd = [resolved]
    if harness == "codex":
        cmd.extend(
            [
                "-c",
                f'model_providers.quota-router.base_url="{proxy_v1}"',
                "-c",
                'model_providers.quota-router.wire_api="responses"',
                "-c",
                'model_provider="quota-router"',
                "-c",
                f'model="auto:{tier}"',
            ]
        )
    cmd.extend(extra_args)

    proc = subprocess.run(cmd, env=env, check=False)
    return int(proc.returncode)
