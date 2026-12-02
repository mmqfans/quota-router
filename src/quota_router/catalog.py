"""Model capability catalog, token-boundary heuristic, and unit-safe intra-pool cost normalization."""

from __future__ import annotations

import importlib.resources
import json
import math
import re
from pathlib import Path
from typing import Any

from quota_router.models import ModelProfile, assert_all_finite, reject_non_finite_constant

DEFAULT_USER_CATALOG_PATH = Path("~/.config/quota-router/catalog.json").expanduser()
MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_CATALOG_MODELS = 2000
MAX_RAW_COST = 1e12

TASK_WEIGHTS: dict[str, tuple[float, float, float, float]] = {
    # Legacy 4 tasks keep writing=0.00 for exact backward compatibility
    "long": (0.55, 0.30, 0.15, 0.00),
    "fast": (0.40, 0.15, 0.45, 0.00),
    "boss": (0.35, 0.60, 0.05, 0.00),
    "general": (0.45, 0.35, 0.20, 0.00),
    # Role-aware tasks (weights sum strictly to 1.00)
    "engineer": (0.50, 0.25, 0.15, 0.10),
    "auditor": (0.30, 0.55, 0.05, 0.10),
    "analyst": (0.35, 0.45, 0.10, 0.10),
    "scribe": (0.10, 0.20, 0.20, 0.50),
    "life": (0.15, 0.20, 0.35, 0.30),
}

TASK_INPUT_RATIO: dict[str, float] = {
    "long": 0.80,
    "fast": 0.65,
    "boss": 0.70,
    "general": 0.70,
    "engineer": 0.80,
    "auditor": 0.80,
    "analyst": 0.75,
    "scribe": 0.60,
    "life": 0.60,
}

FAMILY_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_GPT_COMPACT_RE = re.compile(r"^gpt\d+[a-z]?$")

_FAMILY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("claude", ("claude", "sonnet", "haiku", "opus")),
    ("deepseek", ("deepseek",)),
    ("glm", ("glm", "chatglm", "zhipu")),
    ("gpt", ("gpt", "chatgpt", "codex")),
    ("gemini", ("gemini", "gemma")),
    ("qwen", ("qwen", "qwq")),
    ("llama", ("llama",)),
    ("doubao", ("doubao",)),
    ("kimi", ("kimi", "moonshot")),
    ("minimax", ("minimax",)),
    ("mistral", ("mistral", "mixtral", "codestral")),
    ("grok", ("grok",)),
)
_GPT_LEADING_TOKENS = frozenset({"o1", "o3", "o4"})

_ECONOMY_TOKENS = frozenset({"economy", "eco", "budget", "cheap"})
_LIGHTWEIGHT_TOKENS = frozenset({"mini", "flash", "lite", "nano", "small", "fast", "haiku"})
_FRONTIER_TOKENS = frozenset({"opus", "max", "ultra", "o1", "o3", "r1", "thinking", "reasoner", "high"})
_STANDARD_TOKENS = frozenset({"sonnet", "pro", "coder", "plus", "medium", "chat"})
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_BUILTIN_CACHE: dict[str, dict[str, Any]] | None = None


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def normalize_family_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"family must be a string, got {type(raw).__name__}")
    cleaned = raw.strip().lower()
    if not FAMILY_NAME_RE.match(cleaned):
        raise ValueError(f"Invalid family name '{raw}' (must match ^[a-z0-9_-]{{1,32}}$)")
    return cleaned


def infer_model_family(model_id: str) -> str:
    """Deterministic left-to-right token & alphanumeric-boundary model family inference."""
    if not isinstance(model_id, str):
        return "unknown"
    base = model_id.rsplit("/", 1)[-1].strip().lower()
    tokens = [t for t in _TOKEN_SPLIT_RE.split(base) if t]
    if not tokens:
        return "unknown"
    for idx, tok in enumerate(tokens):
        if idx == 0 and tok in _GPT_LEADING_TOKENS:
            return "gpt"
        if _GPT_COMPACT_RE.match(tok):
            return "gpt"
        if idx < 2 and (tok == "seed" or (tok.startswith("seed") and tok[4:].isdigit())):
            return "doubao"
        for family, keywords in _FAMILY_KEYWORDS:
            for kw in keywords:
                if tok == kw or (tok.startswith(kw) and tok[len(kw):].isdigit()):
                    return family
    return "unknown"


def heuristic_profile(canonical_model_id: str) -> ModelProfile:
    """Token-boundary heuristic (never substring `in`, so `gemini-2.5-pro` never matches `mini`)."""
    tokens = {t for t in _TOKEN_SPLIT_RE.split(canonical_model_id.lower()) if t}
    fam = infer_model_family(canonical_model_id)
    # Precedence: economy > lightweight > frontier > standard > unknown baseline
    if tokens & _ECONOMY_TOKENS:
        return ModelProfile(
            model_id=canonical_model_id,
            coding=66.0,
            reasoning=64.0,
            speed=90.0,
            writing=65.0,
            family=fam,
            max_context_tokens=None,
            credit_multiplier=0.15,
            input_price_per_mtok=0.3,
            output_price_per_mtok=1.5,
            source="heuristic",
        )
    if tokens & _LIGHTWEIGHT_TOKENS:
        return ModelProfile(
            model_id=canonical_model_id,
            coding=70.0,
            reasoning=68.0,
            speed=92.0,
            writing=69.0,
            family=fam,
            max_context_tokens=None,
            credit_multiplier=0.3,
            input_price_per_mtok=0.6,
            output_price_per_mtok=3.0,
            source="heuristic",
        )
    if tokens & _FRONTIER_TOKENS:
        return ModelProfile(
            model_id=canonical_model_id,
            coding=93.0,
            reasoning=96.0,
            speed=52.0,
            writing=90.0,
            family=fam,
            max_context_tokens=None,
            credit_multiplier=3.5,
            input_price_per_mtok=12.0,
            output_price_per_mtok=48.0,
            source="heuristic",
        )
    if tokens & _STANDARD_TOKENS:
        return ModelProfile(
            model_id=canonical_model_id,
            coding=86.0,
            reasoning=84.0,
            speed=78.0,
            writing=84.0,
            family=fam,
            max_context_tokens=None,
            credit_multiplier=1.0,
            input_price_per_mtok=3.0,
            output_price_per_mtok=15.0,
            source="heuristic",
        )
    return ModelProfile(
        model_id=canonical_model_id,
        coding=80.0,
        reasoning=78.0,
        speed=76.0,
        writing=78.0,
        family=fam,
        max_context_tokens=None,
        credit_multiplier=1.0,
        input_price_per_mtok=3.0,
        output_price_per_mtok=15.0,
        source="heuristic",
    )


def _validate_and_merge(
    base: ModelProfile,
    patch: dict[str, Any],
    source: str,
    explicit_fields: set[str] | None = None,
) -> ModelProfile:
    """Field-by-field validated merge from catalog or pool override."""
    if not isinstance(patch, dict):
        return base
    out = ModelProfile(**base.__dict__)
    touched = False

    def _num(key: str, lo: float, hi: float) -> float | None:
        if key not in patch or patch[key] is None:
            return None
        v = patch[key]
        if not _is_finite_number(v):
            raise ValueError(f"Invalid non-finite value for {key}")
        fv = float(v)
        if fv < lo or fv > hi:
            raise ValueError(f"{key}={fv} out of bounds [{lo}, {hi}]")
        return fv

    for k in ("coding", "reasoning", "speed", "writing"):
        val = _num(k, 0.0, 100.0)
        if val is not None:
            setattr(out, k, val)
            if explicit_fields is not None and source != "heuristic":
                explicit_fields.add(k)
            touched = True

    if "family" in patch and patch["family"] is not None:
        out.family = normalize_family_name(patch["family"])
        if explicit_fields is not None and source != "heuristic":
            explicit_fields.add("family")
        touched = True

    for k in ("credit_multiplier", "input_price_per_mtok", "output_price_per_mtok"):
        val = _num(k, 0.0, MAX_RAW_COST)
        if val is not None:
            setattr(out, k, val)
            touched = True

    disc = _num("cache_read_discount", 0.0, 1.0)
    if disc is not None:
        out.cache_read_discount = disc
        touched = True

    cwm = _num("cache_write_multiplier", 1.0, 3.0)
    if cwm is not None:
        out.cache_write_multiplier = cwm
        touched = True

    lcm = _num("long_context_multiplier", 1.0, 20.0)
    if lcm is not None:
        out.long_context_multiplier = lcm
        touched = True

    if "max_context_tokens" in patch:
        v = patch["max_context_tokens"]
        if v is None:
            out.max_context_tokens = None
            touched = True
        elif isinstance(v, int) and not isinstance(v, bool) and 1024 <= v <= 100_000_000:
            out.max_context_tokens = v
            touched = True
        else:
            raise ValueError(f"Invalid max_context_tokens: {v}")

    if "long_context_threshold" in patch:
        v = patch["long_context_threshold"]
        if v is None:
            out.long_context_threshold = None
            touched = True
        elif isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 100_000_000:
            out.long_context_threshold = v
            touched = True
        else:
            raise ValueError(f"Invalid long_context_threshold: {v}")

    if "cache_supported" in patch:
        if isinstance(patch["cache_supported"], bool):
            out.cache_supported = patch["cache_supported"]
            touched = True
        else:
            raise ValueError("cache_supported must be boolean")

    if "cache_scope" in patch and patch["cache_scope"] is not None:
        sc = str(patch["cache_scope"]).strip().lower()
        if sc not in ("model", "pool", "none"):
            raise ValueError(f"Invalid cache_scope: {sc}")
        out.cache_scope = sc
        touched = True

    if touched:
        out.source = source
    return out


def load_builtin_catalog() -> dict[str, dict[str, Any]]:
    global _BUILTIN_CACHE
    if _BUILTIN_CACHE is not None:
        return _BUILTIN_CACHE
    try:
        raw_text = (
            importlib.resources.files("quota_router")
            .joinpath("data/catalog.json")
            .read_text(encoding="utf-8")
        )
        data = json.loads(raw_text, parse_constant=reject_non_finite_constant)
        assert_all_finite(data)
        models = data.get("models") if isinstance(data, dict) else {}
        if isinstance(models, dict):
            _BUILTIN_CACHE = {str(k).lower(): v for k, v in models.items() if isinstance(v, dict)}
            return _BUILTIN_CACHE
    except Exception:
        pass
    _BUILTIN_CACHE = {}
    return _BUILTIN_CACHE


def load_user_catalog(path: Path | None = None) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Load optional ~/.config/quota-router/catalog.json with strict size/count/finite validation."""
    target = path or DEFAULT_USER_CATALOG_PATH
    if not target.is_file():
        return {}, []
    errors: list[str] = []
    try:
        size = target.stat().st_size
        if size > MAX_CATALOG_BYTES:
            return {}, [f"User catalog exceeds {MAX_CATALOG_BYTES} bytes"]
        raw = json.loads(target.read_text(encoding="utf-8"), parse_constant=reject_non_finite_constant)
        assert_all_finite(raw)
        if not isinstance(raw, dict):
            return {}, ["User catalog JSON root must be an object"]
        models_raw = raw.get("models") if isinstance(raw.get("models"), dict) else raw
        if not isinstance(models_raw, dict):
            return {}, ["User catalog 'models' must be an object"]
        if len(models_raw) > MAX_CATALOG_MODELS:
            return {}, [f"User catalog exceeds maximum {MAX_CATALOG_MODELS} models"]
        out: dict[str, dict[str, Any]] = {}
        for k, v in models_raw.items():
            if not isinstance(v, dict):
                continue
            try:
                _validate_and_merge(heuristic_profile(str(k)), v, "user_catalog")
                out[str(k).lower()] = v
            except ValueError as exc:
                errors.append(f"Skipping invalid user catalog entry '{k}': {exc}")
        return out, errors
    except Exception as exc:
        return {}, [f"Failed to load user catalog {target}: {exc}"]


def resolve_model_profile(
    canonical_model_id: str,
    *,
    pool_overrides: dict[str, dict[str, Any]] | None = None,
    pool_costs: dict[str, float] | None = None,
    user_catalog: dict[str, dict[str, Any]] | None = None,
    builtin_catalog: dict[str, dict[str, Any]] | None = None,
) -> ModelProfile:
    """Four-tier merge: heuristic -> builtin_catalog -> user_catalog -> pool override."""
    prof = heuristic_profile(canonical_model_id)
    explicit_fields: set[str] = set()
    key = canonical_model_id.lower()

    bi = builtin_catalog if builtin_catalog is not None else load_builtin_catalog()
    if key in bi:
        prof = _validate_and_merge(prof, bi[key], "builtin_catalog", explicit_fields)

    if user_catalog and key in user_catalog:
        prof = _validate_and_merge(prof, user_catalog[key], "user_catalog", explicit_fields)

    if pool_overrides:
        ov = pool_overrides.get(canonical_model_id) or pool_overrides.get(key)
        if isinstance(ov, dict):
            prof = _validate_and_merge(prof, ov, "override", explicit_fields)

    if pool_costs:
        if canonical_model_id in pool_costs:
            prof = _validate_and_merge(
                prof, {"credit_multiplier": pool_costs[canonical_model_id]}, "override", explicit_fields
            )
        elif key in pool_costs:
            prof = _validate_and_merge(
                prof, {"credit_multiplier": pool_costs[key]}, "override", explicit_fields
            )

    if "writing" not in explicit_fields and ("coding" in explicit_fields or "reasoning" in explicit_fields):
        prof.writing = round(0.5 * prof.coding + 0.5 * prof.reasoning, 2)

    return prof


def compute_task_quality(profile: ModelProfile, task: str = "general") -> float:
    w_c, w_r, w_s, w_w = TASK_WEIGHTS.get(task, TASK_WEIGHTS["general"])
    q = w_c * profile.coding + w_r * profile.reasoning + w_s * profile.speed + w_w * profile.writing
    return max(0.0, min(100.0, q))


def _overflow_safe_median(sorted_positive: list[float]) -> float:
    n = len(sorted_positive)
    mid = n // 2
    if n % 2 == 1:
        return sorted_positive[mid]
    a, b = sorted_positive[mid - 1], sorted_positive[mid]
    return a + (b - a) / 2.0


def normalize_pool_costs(
    profiles: dict[str, ModelProfile],
    *,
    billing_mode: str = "auto",
    has_explicit_model_costs: bool = False,
    task: str = "general",
) -> tuple[str, float, dict[str, tuple[float, float, str]], str | None]:
    """Return `(cost_basis, c_ref, {model_id: (raw_cost, normalized_cost, display_cost)}, error)`.

    - Never mixes credits and USD.
    - Handles all-zero and partial-zero pools cleanly without division by zero.
    - Scale-invariant within IEEE-754 rtol=1e-9.
    """
    mode = billing_mode.strip().lower()
    if mode not in ("auto", "credits", "usd"):
        return "usd", 0.0, {}, f"invalid_billing_mode:{billing_mode}"
    cost_basis = "credits" if (mode == "credits" or (mode == "auto" and has_explicit_model_costs)) else "usd"
    r_in = TASK_INPUT_RATIO.get(task, TASK_INPUT_RATIO["general"])

    raw_map: dict[str, float] = {}
    display_map: dict[str, str] = {}
    for mid, prof in profiles.items():
        if cost_basis == "credits":
            raw = prof.credit_multiplier
            disp = f"{raw:g}x"
        else:
            raw = r_in * prof.input_price_per_mtok + (1.0 - r_in) * prof.output_price_per_mtok
            disp = f"${raw:.2f}/M"
        if not _is_finite_number(raw) or raw < 0.0 or raw > MAX_RAW_COST:
            return cost_basis, 0.0, {}, f"cost_model_error:invalid_raw_cost({mid}={raw})"
        raw_map[mid] = float(raw)
        display_map[mid] = disp

    positives = sorted(v for v in raw_map.values() if v > 0.0)
    if not positives:
        out = {mid: (0.0, 0.0, display_map[mid]) for mid in raw_map}
        return cost_basis, 0.0, out, None

    c_ref = _overflow_safe_median(positives)
    if not math.isfinite(c_ref) or c_ref <= 0.0:
        return cost_basis, 0.0, {}, "cost_model_error:invalid_c_ref"

    out: dict[str, tuple[float, float, str]] = {}
    for mid, raw in raw_map.items():
        norm = 0.0 if raw == 0.0 else (raw / c_ref)
        if not math.isfinite(norm):
            return cost_basis, 0.0, {}, f"cost_model_error:non_finite_normalized_cost({mid})"
        out[mid] = (raw, norm, display_map[mid])

    return cost_basis, c_ref, out, None
