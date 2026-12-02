"""Configuration loading and validation (TOML, JSON, and optional YAML)."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import tomllib
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quota_router.credentials import CredentialRef

DEFAULT_CONFIG_PATH = Path("~/.config/quota-router/config.toml").expanduser()
DEFAULT_DATA_DIR = Path("~/.local/share/quota-router").expanduser()


def _is_finite_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def is_loopback_host(host: str) -> bool:
    cleaned = host.strip().strip("[]").lower()
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def is_valid_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


@dataclass
class PeakPricingConfig:
    days: list[int] = field(default_factory=list)  # ISO weekday: 1=Mon .. 7=Sun
    windows: list[str] = field(default_factory=list)  # ["09:00-12:00", "22:00-02:00"]
    multiplier: float = 1.0
    models: list[str] = field(default_factory=list)  # Empty means all models in pool


@dataclass
class ErrorNormalizationRule:
    match_status: int
    match_substring: str
    rewrite_code: str
    rewrite_message: str


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 41580
    auth_token_env: str | None = None
    allow_no_auth: bool = False
    request_timeout_seconds: float = 600.0
    max_body_bytes: int = 32 * 1024 * 1024  # 32 MiB cap against OOM DoS
    max_failover_attempts: int = 3
    probe_interval_seconds: int = 180
    timezone: str = "Asia/Shanghai"
    state_db: str = str(DEFAULT_DATA_DIR / "state.db")
    audit_log: str = str(DEFAULT_DATA_DIR / "audit.jsonl")


@dataclass
class PacingConfig:
    ewma_alpha: float = 0.35
    wall_horizon_minutes: float = 20.0
    default_5h_cutoff_pct: float = 80.0
    default_weekly_cutoff_pct: float = 88.0
    default_monthly_cutoff_pct: float = 90.0
    session_ttl_seconds: int = 7200
    default_cooldown_seconds: int = 90
    # Recommendation engine parameters (v9)
    preference_bias: float = 0.0
    context_safety_margin: float = 1.3
    reserved_output_tokens: int = 4096
    protocol_overhead_tokens: int = 2048
    stale_snapshot_seconds: float = 900.0
    switch_horizon_turns: int = 4
    switch_delta_input_tokens: int = 3000
    switch_delta_output_tokens: int = 1000
    cache_switch_min_gain: float = 0.15
    cache_switch_min_abs_gain: float = 0.005
    min_switch_dwell_seconds: float = 300.0


@dataclass
class PoolConfig:
    pool_id: str
    display_name: str
    probe: str  # "opencode_go", "commandcode", "volcengine_ark", "manual", "metering"
    protocols: list[str] = field(default_factory=lambda: ["chat_completions"])
    base_url: str = ""
    auth_header: str = "Authorization"
    auth_prefix: str = "Bearer "
    credential: CredentialRef = field(default_factory=CredentialRef)
    models: dict[str, str] = field(default_factory=dict)  # canonical_name -> upstream_slug
    extra_headers: dict[str, str] = field(default_factory=dict)
    control_plane_only: bool = False
    enabled: bool = True
    expires_at: str | None = None
    five_hour_cutoff_pct: float | None = None
    weekly_cutoff_pct: float | None = None
    monthly_cutoff_pct: float | None = None
    peak_pricing: PeakPricingConfig | None = None
    dispatch_hint: str = ""
    billing_mode: str = "auto"  # "auto" | "credits" | "usd"
    model_costs: dict[str, float] = field(default_factory=dict)
    model_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)

    def resolve_upstream_model(self, canonical_or_slug: str) -> str:
        if canonical_or_slug in self.models:
            return self.models[canonical_or_slug]
        return canonical_or_slug

    def resolve_canonical_model(self, canonical_or_slug: str) -> str:
        if canonical_or_slug in self.models:
            return canonical_or_slug
        for canonical, slug in self.models.items():
            if slug == canonical_or_slug:
                return canonical
        return canonical_or_slug

    def supports_model(self, canonical_or_slug: str) -> bool:
        return canonical_or_slug in self.models or canonical_or_slug in self.models.values()


@dataclass
class TierCandidate:
    pool: str
    model: str
    priority: float = 10.0
    max_5h_pct: float | None = None
    max_weekly_pct: float | None = None
    max_monthly_pct: float | None = None


VALID_PROTOCOLS = frozenset({"chat_completions", "responses", "messages"})


@dataclass
class TierConfig:
    name: str
    description: str = ""
    sticky: bool = False
    max_context_tokens: int | None = None
    task: str = "general"
    preferred_protocol: str | None = None
    avoid_same_family_as: list[str] = field(default_factory=list)
    family_conflict_penalty: float = 50.0
    strict_cross_family: bool = False
    role_score_weight: float = 0.0
    candidates: list[TierCandidate] = field(default_factory=list)


@dataclass
class RouterConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    pacing: PacingConfig = field(default_factory=PacingConfig)
    pools: dict[str, PoolConfig] = field(default_factory=dict)
    tiers: dict[str, TierConfig] = field(default_factory=dict)
    error_normalizations: list[ErrorNormalizationRule] = field(default_factory=list)
    config_path: str | None = None

    def validate(self) -> list[str]:
        """Return a list of configuration errors (empty if valid)."""
        errors: list[str] = []

        def _check_cutoff(label: str, val: float | None) -> None:
            if val is None:
                return
            if not _is_finite_num(val) or float(val) <= 0.0 or float(val) > 100.0:
                errors.append(f"{label} must be finite and in (0.0, 100.0], got {val!r}.")

        def _check_range(label: str, val: Any, lo: float, hi: float) -> None:
            if not _is_finite_num(val) or float(val) < lo or float(val) > hi:
                errors.append(f"{label} must be finite and in [{lo}, {hi}], got {val!r}.")

        if not is_loopback_host(self.server.host):
            token_val = os.environ.get(self.server.auth_token_env, "").strip() if self.server.auth_token_env else ""
            if not token_val and not self.server.allow_no_auth:
                errors.append(
                    f"Non-loopback host '{self.server.host}' requires non-empty server.auth_token_env "
                    "(or server.allow_no_auth = true)."
                )

        p = self.pacing
        _check_cutoff("pacing.default_5h_cutoff_pct", p.default_5h_cutoff_pct)
        _check_cutoff("pacing.default_weekly_cutoff_pct", p.default_weekly_cutoff_pct)
        _check_cutoff("pacing.default_monthly_cutoff_pct", p.default_monthly_cutoff_pct)
        _check_range("pacing.preference_bias", p.preference_bias, -1.0, 1.0)
        _check_range("pacing.context_safety_margin", p.context_safety_margin, 1.0, 3.0)
        _check_range("pacing.reserved_output_tokens", p.reserved_output_tokens, 0, 1_000_000)
        _check_range("pacing.protocol_overhead_tokens", p.protocol_overhead_tokens, 0, 1_000_000)
        _check_range("pacing.stale_snapshot_seconds", p.stale_snapshot_seconds, 30.0, 86400.0)
        _check_range("pacing.switch_horizon_turns", p.switch_horizon_turns, 1, 50)
        _check_range("pacing.switch_delta_input_tokens", p.switch_delta_input_tokens, 0, 1_000_000)
        _check_range("pacing.switch_delta_output_tokens", p.switch_delta_output_tokens, 0, 1_000_000)
        _check_range("pacing.cache_switch_min_gain", p.cache_switch_min_gain, 0.0, 1.0)
        _check_range("pacing.cache_switch_min_abs_gain", p.cache_switch_min_abs_gain, 0.0, 100.0)
        _check_range("pacing.min_switch_dwell_seconds", p.min_switch_dwell_seconds, 0.0, max(0.0, float(p.session_ttl_seconds)))

        from quota_router.catalog import FAMILY_NAME_RE, TASK_WEIGHTS

        for tier_name, tier in self.tiers.items():
            if tier.task not in TASK_WEIGHTS:
                errors.append(
                    f"Tier '{tier_name}' has unknown task '{tier.task}' (valid: {sorted(TASK_WEIGHTS.keys())})."
                )
            _check_range(f"tiers.{tier_name}.family_conflict_penalty", tier.family_conflict_penalty, 0.0, 200.0)
            _check_range(f"tiers.{tier_name}.role_score_weight", tier.role_score_weight, 0.0, 1.0)
            if not isinstance(tier.strict_cross_family, bool):
                errors.append(f"tiers.{tier_name}.strict_cross_family must be boolean.")

            if not isinstance(tier.avoid_same_family_as, list):
                errors.append(
                    f"tiers.{tier_name}.avoid_same_family_as must be a list of tier names, "
                    f"got {type(tier.avoid_same_family_as).__name__}."
                )
            else:
                seen_peers: set[str] = set()
                for peer in tier.avoid_same_family_as:
                    if not isinstance(peer, str) or not peer.strip():
                        errors.append(f"tiers.{tier_name}.avoid_same_family_as contains empty or non-string entry.")
                        continue
                    if peer == tier_name:
                        errors.append(f"tiers.{tier_name}.avoid_same_family_as cannot reference itself.")
                    elif peer not in self.tiers:
                        errors.append(f"tiers.{tier_name}.avoid_same_family_as references unknown tier '{peer}'.")
                    if peer in seen_peers:
                        errors.append(f"tiers.{tier_name}.avoid_same_family_as contains duplicate peer '{peer}'.")
                    seen_peers.add(peer)

            enabled_proxy_pools: list[PoolConfig] = []
            for cand in tier.candidates:
                if cand.pool not in self.pools:
                    errors.append(f"Tier '{tier_name}' references unknown pool '{cand.pool}'.")
                else:
                    cpool = self.pools[cand.pool]
                    if cpool.enabled and not cpool.control_plane_only:
                        enabled_proxy_pools.append(cpool)
                _check_cutoff(f"tiers.{tier_name}.{cand.pool}/{cand.model}.max_5h_pct", cand.max_5h_pct)
                _check_cutoff(f"tiers.{tier_name}.{cand.pool}/{cand.model}.max_weekly_pct", cand.max_weekly_pct)
                _check_cutoff(f"tiers.{tier_name}.{cand.pool}/{cand.model}.max_monthly_pct", cand.max_monthly_pct)

            if tier.preferred_protocol is not None:
                if not isinstance(tier.preferred_protocol, str) or tier.preferred_protocol not in VALID_PROTOCOLS:
                    errors.append(
                        f"tiers.{tier_name}.preferred_protocol must be one of {sorted(VALID_PROTOCOLS)}, "
                        f"got {tier.preferred_protocol!r}."
                    )
                elif enabled_proxy_pools and not any(
                    tier.preferred_protocol in (cp.protocols or []) for cp in enabled_proxy_pools
                ):
                    errors.append(
                        f"tiers.{tier_name}.preferred_protocol '{tier.preferred_protocol}' is not supported by "
                        "any enabled non-control-plane candidate pool."
                    )

        # DFS cycle detection on avoid_same_family_as graph
        visit_state: dict[str, int] = {}

        def _dfs_cycle(node: str, path: list[str]) -> None:
            visit_state[node] = 1
            tcfg = self.tiers.get(node)
            peers = tcfg.avoid_same_family_as if (tcfg and isinstance(tcfg.avoid_same_family_as, list)) else []
            for nxt in peers:
                if not isinstance(nxt, str) or nxt not in self.tiers or nxt == node:
                    continue
                st = visit_state.get(nxt, 0)
                if st == 1:
                    cycle_start = path.index(nxt) if nxt in path else 0
                    cycle_str = " -> ".join(path[cycle_start:] + [nxt])
                    errors.append(f"tiers.avoid_same_family_as contains a cycle: {cycle_str}.")
                elif st == 0:
                    _dfs_cycle(nxt, path + [nxt])
            visit_state[node] = 2

        for tname in self.tiers:
            if visit_state.get(tname, 0) == 0:
                _dfs_cycle(tname, [tname])

        for pool_id, pool in self.pools.items():
            if not pool.control_plane_only:
                if not pool.base_url:
                    errors.append(f"Pool '{pool_id}' requires base_url unless control_plane_only = true.")
                elif not is_valid_http_url(pool.base_url):
                    errors.append(f"Pool '{pool_id}' has invalid base_url '{pool.base_url}' (must be http/https).")
            _check_cutoff(f"pools.{pool_id}.five_hour_cutoff_pct", pool.five_hour_cutoff_pct)
            _check_cutoff(f"pools.{pool_id}.weekly_cutoff_pct", pool.weekly_cutoff_pct)
            _check_cutoff(f"pools.{pool_id}.monthly_cutoff_pct", pool.monthly_cutoff_pct)
            if pool.billing_mode not in ("auto", "credits", "usd"):
                errors.append(f"Pool '{pool_id}' has invalid billing_mode '{pool.billing_mode}'.")
            if pool.peak_pricing is not None:
                _check_range(f"pools.{pool_id}.peak_pricing.multiplier", pool.peak_pricing.multiplier, 1.0, 20.0)
            for mid, cost_v in pool.model_costs.items():
                _check_range(f"pools.{pool_id}.model_costs.{mid}", cost_v, 0.0, 1e12)
            for mid, ov in pool.model_overrides.items():
                if not isinstance(ov, dict):
                    continue
                if "writing" in ov and ov["writing"] is not None:
                    _check_range(f"pools.{pool_id}.model_overrides.{mid}.writing", ov["writing"], 0.0, 100.0)
                if "family" in ov and ov["family"] is not None:
                    fam_v = ov["family"]
                    if not isinstance(fam_v, str) or not FAMILY_NAME_RE.match(fam_v.strip().lower()):
                        errors.append(
                            f"pools.{pool_id}.model_overrides.{mid}.family must match ^[a-z0-9_-]{{1,32}}$, "
                            f"got {fam_v!r}."
                        )

        return errors


def _parse_raw_config(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    text = path.read_text(encoding="utf-8")
    if suffix == ".toml":
        return tomllib.loads(text)
    if suffix == ".json":
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("JSON config root must be an object.")
        return data
    if suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "YAML config requires PyYAML (`pip install 'quota-router[yaml]'`), "
                "or use TOML (`config.toml`) with zero dependencies."
            ) from exc
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict):
            raise ValueError("YAML config root must be a mapping.")
        return data
    try:
        return tomllib.loads(text)
    except Exception:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("Config root must be a mapping.")
        return data


def _build_config(raw: dict[str, Any], config_path: str | None = None) -> RouterConfig:
    srv_raw = raw.get("server") or {}
    server = ServerConfig(
        host=str(srv_raw.get("host", "127.0.0.1")),
        port=int(srv_raw.get("port", 41580)),
        auth_token_env=srv_raw.get("auth_token_env"),
        allow_no_auth=bool(srv_raw.get("allow_no_auth", False)),
        request_timeout_seconds=float(srv_raw.get("request_timeout_seconds", 600.0)),
        max_body_bytes=int(srv_raw.get("max_body_bytes", 32 * 1024 * 1024)),
        max_failover_attempts=int(srv_raw.get("max_failover_attempts", 3)),
        probe_interval_seconds=int(srv_raw.get("probe_interval_seconds", 180)),
        timezone=str(srv_raw.get("timezone", "Asia/Shanghai")),
        state_db=str(Path(srv_raw.get("state_db", str(DEFAULT_DATA_DIR / "state.db"))).expanduser()),
        audit_log=str(Path(srv_raw.get("audit_log", str(DEFAULT_DATA_DIR / "audit.jsonl"))).expanduser()),
    )

    pac_raw = raw.get("pacing") or {}
    pacing = PacingConfig(
        ewma_alpha=float(pac_raw.get("ewma_alpha", 0.35)),
        wall_horizon_minutes=float(pac_raw.get("wall_horizon_minutes", 20.0)),
        default_5h_cutoff_pct=float(pac_raw.get("default_5h_cutoff_pct", 80.0)),
        default_weekly_cutoff_pct=float(pac_raw.get("default_weekly_cutoff_pct", 88.0)),
        default_monthly_cutoff_pct=float(pac_raw.get("default_monthly_cutoff_pct", 90.0)),
        session_ttl_seconds=int(pac_raw.get("session_ttl_seconds", 7200)),
        default_cooldown_seconds=int(pac_raw.get("default_cooldown_seconds", 90)),
        preference_bias=float(pac_raw.get("preference_bias", 0.0)),
        context_safety_margin=float(pac_raw.get("context_safety_margin", 1.3)),
        reserved_output_tokens=int(pac_raw.get("reserved_output_tokens", 4096)),
        protocol_overhead_tokens=int(pac_raw.get("protocol_overhead_tokens", 2048)),
        stale_snapshot_seconds=float(pac_raw.get("stale_snapshot_seconds", 900.0)),
        switch_horizon_turns=int(pac_raw.get("switch_horizon_turns", 4)),
        switch_delta_input_tokens=int(pac_raw.get("switch_delta_input_tokens", 3000)),
        switch_delta_output_tokens=int(pac_raw.get("switch_delta_output_tokens", 1000)),
        cache_switch_min_gain=float(pac_raw.get("cache_switch_min_gain", 0.15)),
        cache_switch_min_abs_gain=float(pac_raw.get("cache_switch_min_abs_gain", 0.005)),
        min_switch_dwell_seconds=float(pac_raw.get("min_switch_dwell_seconds", 300.0)),
    )

    pools: dict[str, PoolConfig] = {}
    for pool_id, p_raw in (raw.get("pools") or {}).items():
        if not isinstance(p_raw, dict):
            continue
        cred_raw = p_raw.get("credential") or {}
        cred = CredentialRef(
            env=cred_raw.get("env"),
            env_file=cred_raw.get("env_file"),
            command=cred_raw.get("command"),
            timeout_seconds=float(cred_raw.get("timeout_seconds", 5.0)),
        )
        peak_raw = p_raw.get("peak_pricing")
        peak = None
        if isinstance(peak_raw, dict):
            peak = PeakPricingConfig(
                days=[int(d) for d in peak_raw.get("days", [])],
                windows=[str(w) for w in peak_raw.get("windows", [])],
                multiplier=float(peak_raw.get("multiplier", 1.0)),
                models=[str(m) for m in peak_raw.get("models", [])],
            )
        known_keys = {
            "display_name",
            "probe",
            "protocols",
            "base_url",
            "auth_header",
            "auth_prefix",
            "credential",
            "models",
            "extra_headers",
            "control_plane_only",
            "enabled",
            "expires_at",
            "five_hour_cutoff_pct",
            "weekly_cutoff_pct",
            "monthly_cutoff_pct",
            "peak_pricing",
            "dispatch_hint",
            "billing_mode",
            "model_costs",
            "model_overrides",
        }
        options = {k: v for k, v in p_raw.items() if k not in known_keys}
        model_costs_raw = p_raw.get("model_costs") or {}
        model_costs = {
            str(k): float(v)
            for k, v in model_costs_raw.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        model_overrides_raw = p_raw.get("model_overrides") or {}
        model_overrides = {
            str(k): dict(v)
            for k, v in model_overrides_raw.items()
            if isinstance(v, dict)
        }
        pools[pool_id] = PoolConfig(
            pool_id=pool_id,
            display_name=str(p_raw.get("display_name", pool_id)),
            probe=str(p_raw.get("probe", "metering")),
            protocols=[str(pr) for pr in p_raw.get("protocols", ["chat_completions"])],
            base_url=str(p_raw.get("base_url", "")).rstrip("/"),
            auth_header=str(p_raw.get("auth_header", "Authorization")),
            auth_prefix=str(p_raw.get("auth_prefix", "Bearer ")),
            credential=cred,
            models={str(k): str(v) for k, v in (p_raw.get("models") or {}).items()},
            extra_headers={str(k): str(v) for k, v in (p_raw.get("extra_headers") or {}).items()},
            control_plane_only=bool(p_raw.get("control_plane_only", False)),
            enabled=bool(p_raw.get("enabled", True)),
            expires_at=p_raw.get("expires_at"),
            five_hour_cutoff_pct=(
                float(p_raw["five_hour_cutoff_pct"]) if p_raw.get("five_hour_cutoff_pct") is not None else None
            ),
            weekly_cutoff_pct=(
                float(p_raw["weekly_cutoff_pct"]) if p_raw.get("weekly_cutoff_pct") is not None else None
            ),
            monthly_cutoff_pct=(
                float(p_raw["monthly_cutoff_pct"]) if p_raw.get("monthly_cutoff_pct") is not None else None
            ),
            peak_pricing=peak,
            dispatch_hint=str(p_raw.get("dispatch_hint", "")),
            billing_mode=str(p_raw.get("billing_mode", "auto")).strip().lower(),
            model_costs=model_costs,
            model_overrides=model_overrides,
            options=options,
        )

    tiers: dict[str, TierConfig] = {}
    for tier_name, t_raw in (raw.get("tiers") or {}).items():
        if not isinstance(t_raw, dict):
            continue
        cands: list[TierCandidate] = []
        for c_raw in t_raw.get("candidates") or []:
            if not isinstance(c_raw, dict):
                continue
            cands.append(
                TierCandidate(
                    pool=str(c_raw["pool"]),
                    model=str(c_raw["model"]),
                    priority=float(c_raw.get("priority", 10.0)),
                    max_5h_pct=float(c_raw["max_5h_pct"]) if c_raw.get("max_5h_pct") is not None else None,
                    max_weekly_pct=(
                        float(c_raw["max_weekly_pct"]) if c_raw.get("max_weekly_pct") is not None else None
                    ),
                    max_monthly_pct=(
                        float(c_raw["max_monthly_pct"]) if c_raw.get("max_monthly_pct") is not None else None
                    ),
                )
            )
        raw_avoid = t_raw.get("avoid_same_family_as", [])
        raw_pen = t_raw.get("family_conflict_penalty", 50.0)
        raw_rsw = t_raw.get("role_score_weight", 0.0)
        raw_pref_proto = t_raw.get("preferred_protocol")
        if isinstance(raw_pref_proto, str):
            raw_pref_proto = raw_pref_proto.strip() or None
        tiers[tier_name] = TierConfig(
            name=tier_name,
            description=str(t_raw.get("description", "")),
            sticky=bool(t_raw.get("sticky", False)),
            max_context_tokens=(
                int(t_raw["max_context_tokens"]) if t_raw.get("max_context_tokens") is not None else None
            ),
            task=str(t_raw.get("task", "general")).strip().lower() or "general",
            preferred_protocol=raw_pref_proto,
            avoid_same_family_as=raw_avoid if not isinstance(raw_avoid, list) else list(raw_avoid),
            family_conflict_penalty=raw_pen if isinstance(raw_pen, bool) else float(raw_pen),
            strict_cross_family=t_raw.get("strict_cross_family", False),
            role_score_weight=raw_rsw if isinstance(raw_rsw, bool) else float(raw_rsw),
            candidates=cands,
        )

    norm_rules: list[ErrorNormalizationRule] = []
    for n_raw in raw.get("error_normalizations") or []:
        if not isinstance(n_raw, dict):
            continue
        norm_rules.append(
            ErrorNormalizationRule(
                match_status=int(n_raw.get("match_status", 400)),
                match_substring=str(n_raw.get("match_substring", "")),
                rewrite_code=str(n_raw.get("rewrite_code", "context_length_exceeded")),
                rewrite_message=str(n_raw.get("rewrite_message", "Normalized upstream error")),
            )
        )

    return RouterConfig(
        server=server,
        pacing=pacing,
        pools=pools,
        tiers=tiers,
        error_normalizations=norm_rules,
        config_path=config_path,
    )


def resolve_config_path(explicit_path: str | None = None) -> Path:
    if explicit_path:
        return Path(explicit_path).expanduser()
    env_path = os.environ.get("QROUTER_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    for candidate in (
        Path("~/.config/quota-router/config.toml").expanduser(),
        Path("~/.config/quota-router/config.yaml").expanduser(),
        Path("~/.config/quota-router/config.json").expanduser(),
        Path("config.toml"),
    ):
        if candidate.is_file():
            return candidate
    return DEFAULT_CONFIG_PATH


def load_config(explicit_path: str | None = None) -> RouterConfig:
    path = resolve_config_path(explicit_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"Config file not found at {path}. Run `qrouter init` to create a starter config."
        )
    raw = _parse_raw_config(path)
    return _build_config(raw, config_path=str(path))


def load_config_from_dict(raw: dict[str, Any]) -> RouterConfig:
    return _build_config(raw, config_path="<memory>")
