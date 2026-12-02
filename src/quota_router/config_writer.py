"""Safe TOML config writer and 0600 local .env secret helper for interactive Dashboard management."""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from quota_router.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_DATA_DIR,
    PeakPricingConfig,
    PoolConfig,
    RouterConfig,
    TierCandidate,
    is_valid_http_url,
)
from quota_router.credentials import CredentialRef
from quota_router.models import assert_all_finite

DEFAULT_LOCAL_ENV_PATH = Path("~/.config/quota-router/.env").expanduser()
_VALID_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_VALID_POOL_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False, allow_nan=False)


def _toml_val(val: Any) -> str:
    assert_all_finite(val)
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return _toml_str(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(v) for v in val) + "]"
    return _toml_str(str(val))


def save_secret_to_local_env(
    var_name: str,
    secret_value: str,
    env_path: Path = DEFAULT_LOCAL_ENV_PATH,
) -> Path:
    """Persist a secret strictly into a 0600 local .env file (never into config.toml)."""
    name = var_name.strip().upper()
    if not _VALID_ENV_VAR_RE.match(name):
        raise ValueError("Environment variable name must match ^[A-Z][A-Z0-9_]{1,63}$")
    cleaned_secret = secret_value.strip()
    if not cleaned_secret or "\n" in cleaned_secret or "\r" in cleaned_secret:
        raise ValueError("Secret value must be a non-empty single-line string.")

    env_path = env_path.expanduser()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()

    new_line = f"{name}={_toml_str(cleaned_secret)}"
    replaced = False
    out_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped.startswith(f"{name}=") or stripped.startswith(f"export {name}="):
            if not replaced:
                out_lines.append(new_line)
                replaced = True
            continue
        out_lines.append(line)
    if not replaced:
        out_lines.append(new_line)

    tmp_path = env_path.with_suffix(".env.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out_lines) + "\n")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, env_path)
    os.chmod(env_path, 0o600)
    return env_path


def serialize_config_to_toml(cfg: RouterConfig) -> str:
    """Serialize a RouterConfig into clean, human-readable TOML (never contains plaintext secrets)."""
    lines: list[str] = [
        "# Generated and managed by quota-router",
        "# Credentials are stored by reference only (env / env_file / command).",
        "",
        "[server]",
        f"host = {_toml_str(cfg.server.host)}",
        f"port = {cfg.server.port}",
    ]
    if cfg.server.auth_token_env:
        lines.append(f"auth_token_env = {_toml_str(cfg.server.auth_token_env)}")
    if cfg.server.allow_no_auth:
        lines.append("allow_no_auth = true")
    lines.extend(
        [
            f"request_timeout_seconds = {cfg.server.request_timeout_seconds}",
            f"max_body_bytes = {cfg.server.max_body_bytes}",
            f"max_failover_attempts = {cfg.server.max_failover_attempts}",
            f"probe_interval_seconds = {cfg.server.probe_interval_seconds}",
            f"timezone = {_toml_str(cfg.server.timezone)}",
            f"state_db = {_toml_str(cfg.server.state_db)}",
            f"audit_log = {_toml_str(cfg.server.audit_log)}",
            "",
            "[pacing]",
            f"ewma_alpha = {cfg.pacing.ewma_alpha}",
            f"wall_horizon_minutes = {cfg.pacing.wall_horizon_minutes}",
            f"default_5h_cutoff_pct = {cfg.pacing.default_5h_cutoff_pct}",
            f"default_weekly_cutoff_pct = {cfg.pacing.default_weekly_cutoff_pct}",
            f"default_monthly_cutoff_pct = {cfg.pacing.default_monthly_cutoff_pct}",
            f"session_ttl_seconds = {cfg.pacing.session_ttl_seconds}",
            f"default_cooldown_seconds = {cfg.pacing.default_cooldown_seconds}",
            f"preference_bias = {cfg.pacing.preference_bias}",
            f"context_safety_margin = {cfg.pacing.context_safety_margin}",
            f"reserved_output_tokens = {cfg.pacing.reserved_output_tokens}",
            f"protocol_overhead_tokens = {cfg.pacing.protocol_overhead_tokens}",
            f"stale_snapshot_seconds = {cfg.pacing.stale_snapshot_seconds}",
            f"switch_horizon_turns = {cfg.pacing.switch_horizon_turns}",
            f"switch_delta_input_tokens = {cfg.pacing.switch_delta_input_tokens}",
            f"switch_delta_output_tokens = {cfg.pacing.switch_delta_output_tokens}",
            f"cache_switch_min_gain = {cfg.pacing.cache_switch_min_gain}",
            f"cache_switch_min_abs_gain = {cfg.pacing.cache_switch_min_abs_gain}",
            f"min_switch_dwell_seconds = {cfg.pacing.min_switch_dwell_seconds}",
            "",
        ]
    )

    for rule in cfg.error_normalizations:
        lines.extend(
            [
                "[[error_normalizations]]",
                f"match_status = {rule.match_status}",
                f"match_substring = {_toml_str(rule.match_substring)}",
                f"rewrite_code = {_toml_str(rule.rewrite_code)}",
                f"rewrite_message = {_toml_str(rule.rewrite_message)}",
                "",
            ]
        )

    for pid, pool in cfg.pools.items():
        lines.append(f"[pools.{pid}]")
        lines.append(f"display_name = {_toml_str(pool.display_name)}")
        lines.append(f"probe = {_toml_str(pool.probe)}")
        lines.append(f"protocols = {_toml_val(list(pool.protocols))}")
        if pool.base_url:
            lines.append(f"base_url = {_toml_str(pool.base_url)}")
        lines.append(f"auth_header = {_toml_str(pool.auth_header)}")
        lines.append(f"auth_prefix = {_toml_str(pool.auth_prefix)}")
        if pool.control_plane_only:
            lines.append("control_plane_only = true")
        if not pool.enabled:
            lines.append("enabled = false")
        if pool.expires_at:
            lines.append(f"expires_at = {_toml_str(pool.expires_at)}")
        if pool.five_hour_cutoff_pct is not None:
            lines.append(f"five_hour_cutoff_pct = {pool.five_hour_cutoff_pct}")
        if pool.weekly_cutoff_pct is not None:
            lines.append(f"weekly_cutoff_pct = {pool.weekly_cutoff_pct}")
        if pool.monthly_cutoff_pct is not None:
            lines.append(f"monthly_cutoff_pct = {pool.monthly_cutoff_pct}")
        if pool.dispatch_hint:
            lines.append(f"dispatch_hint = {_toml_str(pool.dispatch_hint)}")
        if pool.billing_mode and pool.billing_mode != "auto":
            lines.append(f"billing_mode = {_toml_str(pool.billing_mode)}")
        for k, v in pool.options.items():
            if v is not None and isinstance(v, (bool, int, float, str, list)):
                lines.append(f"{k} = {_toml_val(v)}")
        if pool.credential.is_configured():
            lines.append(f"[pools.{pid}.credential]")
            if pool.credential.env:
                lines.append(f"env = {_toml_str(pool.credential.env)}")
            if pool.credential.env_file:
                lines.append(f"env_file = {_toml_str(pool.credential.env_file)}")
            if pool.credential.command:
                lines.append(f"command = {_toml_str(pool.credential.command)}")
        if pool.models:
            lines.append(f"[pools.{pid}.models]")
            for mk, mv in pool.models.items():
                lines.append(f"{_toml_str(mk)} = {_toml_str(mv)}")
        if pool.model_costs:
            lines.append(f"[pools.{pid}.model_costs]")
            for mk, mv in pool.model_costs.items():
                lines.append(f"{_toml_str(mk)} = {_toml_val(mv)}")
        if pool.model_overrides:
            for mk, ov in pool.model_overrides.items():
                if not isinstance(ov, dict):
                    continue
                lines.append(f"[pools.{pid}.model_overrides.{_toml_str(mk)}]")
                for ok, oval in ov.items():
                    if oval is not None and isinstance(oval, (bool, int, float, str, list)):
                        lines.append(f"{ok} = {_toml_val(oval)}")
        if pool.extra_headers:
            lines.append(f"[pools.{pid}.extra_headers]")
            for hk, hv in pool.extra_headers.items():
                lines.append(f"{_toml_str(hk)} = {_toml_str(hv)}")
        if pool.peak_pricing:
            lines.append(f"[pools.{pid}.peak_pricing]")
            lines.append(f"days = {_toml_val(pool.peak_pricing.days)}")
            lines.append(f"windows = {_toml_val(pool.peak_pricing.windows)}")
            lines.append(f"multiplier = {pool.peak_pricing.multiplier}")
            if pool.peak_pricing.models:
                lines.append(f"models = {_toml_val(pool.peak_pricing.models)}")
        lines.append("")

    for tname, tier in cfg.tiers.items():
        assert_all_finite(
            {
                "family_conflict_penalty": tier.family_conflict_penalty,
                "role_score_weight": tier.role_score_weight,
            }
        )
        lines.append(f"[tiers.{tname}]")
        if tier.description:
            lines.append(f"description = {_toml_str(tier.description)}")
        lines.append(f"sticky = {_toml_val(tier.sticky)}")
        if tier.max_context_tokens is not None:
            lines.append(f"max_context_tokens = {tier.max_context_tokens}")
        lines.append(f"task = {_toml_str(tier.task)}")
        if tier.preferred_protocol is not None:
            lines.append(f"preferred_protocol = {_toml_str(tier.preferred_protocol)}")
        lines.append(f"avoid_same_family_as = {_toml_val(list(tier.avoid_same_family_as))}")
        lines.append(f"family_conflict_penalty = {_toml_val(tier.family_conflict_penalty)}")
        lines.append(f"strict_cross_family = {_toml_val(tier.strict_cross_family)}")
        lines.append(f"role_score_weight = {_toml_val(tier.role_score_weight)}")
        lines.append("candidates = [")
        for c in tier.candidates:
            parts = [f"pool = {_toml_str(c.pool)}", f"model = {_toml_str(c.model)}", f"priority = {c.priority}"]
            if c.max_5h_pct is not None:
                parts.append(f"max_5h_pct = {c.max_5h_pct}")
            if c.max_weekly_pct is not None:
                parts.append(f"max_weekly_pct = {c.max_weekly_pct}")
            if c.max_monthly_pct is not None:
                parts.append(f"max_monthly_pct = {c.max_monthly_pct}")
            lines.append("  { " + ", ".join(parts) + " },")
        lines.append("]")
        lines.append("")

    return "\n".join(lines)


def write_config_toml(cfg: RouterConfig, target_path: Path | None = None) -> Path | None:
    """Atomically write RouterConfig to TOML (with timestamped backup) if backed by a real file."""
    path_str = str(target_path) if target_path else cfg.config_path
    if not path_str or path_str == "<memory>":
        return None
    dest = Path(path_str).expanduser()
    if dest.suffix.lower() not in (".toml", ""):
        dest = DEFAULT_CONFIG_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)

    if dest.is_file():
        bak_dir = DEFAULT_DATA_DIR / "backups"
        bak_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        shutil.copy2(dest, bak_dir / f"config-{ts}.toml.bak")

    content = serialize_config_to_toml(cfg)
    tmp = dest.with_suffix(".toml.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, dest)
    cfg.config_path = str(dest)
    return dest


def build_pool_from_payload(
    payload: dict[str, Any],
    *,
    local_env_path: Path = DEFAULT_LOCAL_ENV_PATH,
) -> tuple[PoolConfig, list[str]]:
    """Validate an interactive UI pool payload, optionally saving pasted secret to 0600 .env."""
    pool_id = str(payload.get("pool_id") or "").strip()
    if not _VALID_POOL_ID_RE.match(pool_id):
        raise ValueError("pool_id must contain 1-48 alphanumeric, underscore, or hyphen characters.")

    display_name = str(payload.get("display_name") or pool_id).strip()
    mode = str(payload.get("mode") or "api").strip().lower()
    control_plane_only = mode == "closed" or bool(payload.get("control_plane_only", False))
    base_url = str(payload.get("base_url") or "").strip().rstrip("/")

    if not control_plane_only:
        if not base_url or not is_valid_http_url(base_url):
            raise ValueError("API pool requires a valid http:// or https:// Base URL.")

    probe = str(payload.get("probe") or ("manual" if control_plane_only else "metering")).strip()
    protocols = [] if control_plane_only else [str(p) for p in (payload.get("protocols") or ["chat_completions"])]

    env_var = str(payload.get("env") or "").strip() or None
    env_file = str(payload.get("env_file") or "").strip() or None
    pasted_secret = str(payload.get("pasted_secret") or "").strip()
    if pasted_secret:
        if not env_var:
            env_var = re.sub(r"[^A-Z0-9_]+", "_", f"{pool_id.upper()}_API_KEY")
        saved_path = save_secret_to_local_env(env_var, pasted_secret, env_path=local_env_path)
        env_file = str(saved_path)

    raw_models = payload.get("models") or {}
    models_map: dict[str, str] = {}
    if isinstance(raw_models, dict):
        models_map = {str(k).strip(): str(v).strip() for k, v in raw_models.items() if str(k).strip()}
    elif isinstance(raw_models, list):
        for m in raw_models:
            ms = str(m).strip()
            if ms:
                models_map[ms] = ms
    if not models_map:
        default_m = "closed-pro" if control_plane_only else "default-model"
        models_map[default_m] = default_m

    options: dict[str, Any] = {}
    if payload.get("probe_command"):
        options["probe_command"] = str(payload["probe_command"]).strip()
    for opt_k in ("five_hour_token_budget", "weekly_token_budget", "monthly_cap"):
        if payload.get(opt_k) not in (None, ""):
            options[opt_k] = float(payload[opt_k])

    peak = None
    if payload.get("peak_windows"):
        peak = PeakPricingConfig(
            days=[int(d) for d in (payload.get("peak_days") or [1, 2, 3, 4, 5])],
            windows=[str(w).strip() for w in payload["peak_windows"] if str(w).strip()],
            multiplier=float(payload.get("peak_multiplier") or 2.0),
        )

    pool = PoolConfig(
        pool_id=pool_id,
        display_name=display_name,
        probe=probe,
        protocols=protocols,
        base_url=base_url,
        auth_header=str(payload.get("auth_header") or "Authorization"),
        auth_prefix=str(payload.get("auth_prefix") if payload.get("auth_prefix") is not None else "Bearer "),
        credential=CredentialRef(env=env_var, env_file=env_file),
        models=models_map,
        control_plane_only=control_plane_only,
        enabled=bool(payload.get("enabled", True)),
        expires_at=str(payload.get("expires_at") or "").strip() or None,
        peak_pricing=peak,
        dispatch_hint=str(payload.get("dispatch_hint") or "").strip(),
        billing_mode=str(payload.get("billing_mode") or "auto").strip().lower(),
        options=options,
    )
    tiers = [str(t).strip() for t in (payload.get("tiers") or []) if str(t).strip()]
    return pool, tiers


def apply_pool_upsert(cfg: RouterConfig, pool: PoolConfig, tiers: list[str]) -> None:
    """Update RouterConfig in memory (preserving existing cost/override metadata) and attach to selected tiers."""
    existing = cfg.pools.get(pool.pool_id)
    if existing is not None:
        if not pool.model_costs and existing.model_costs:
            pool.model_costs = dict(existing.model_costs)
        if not pool.model_overrides and existing.model_overrides:
            pool.model_overrides = {k: dict(v) for k, v in existing.model_overrides.items()}
        if pool.billing_mode == "auto" and existing.billing_mode != "auto":
            pool.billing_mode = existing.billing_mode
    cfg.pools[pool.pool_id] = pool
    primary_model = next(iter(pool.models.keys()))
    for tname in tiers:
        if tname not in cfg.tiers:
            continue
        tier = cfg.tiers[tname]
        if not any(c.pool == pool.pool_id for c in tier.candidates):
            tier.candidates.append(TierCandidate(pool=pool.pool_id, model=primary_model, priority=10.0))


def apply_pool_delete(cfg: RouterConfig, pool_id: str) -> bool:
    if pool_id not in cfg.pools:
        return False
    del cfg.pools[pool_id]
    for tier in cfg.tiers.values():
        tier.candidates = [c for c in tier.candidates if c.pool != pool_id]
    return True
