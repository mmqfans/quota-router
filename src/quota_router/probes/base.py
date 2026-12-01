"""Standard QuotaProbe interface, registry, and non-blocking background scheduler."""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Type
from zoneinfo import ZoneInfo

from quota_router.config import PoolConfig, RouterConfig
from quota_router.models import QuotaSnapshot, cutoff_sig
from quota_router.pacing import (
    compute_pace_transition,
    evaluate_window_budgets,
    resolve_effective_cutoffs,
)
from quota_router.store import StateStore


class QuotaProbe(ABC):
    """Base interface for all quota probe adapters."""

    adapter_name: str = "base"

    @abstractmethod
    def fetch(self, pool: PoolConfig, store: StateStore) -> QuotaSnapshot:
        """Fetch or compute the latest QuotaSnapshot for `pool`."""


class ProbeRegistry:
    """Maps adapter names in config to QuotaProbe implementations."""

    def __init__(self) -> None:
        self._adapters: dict[str, Type[QuotaProbe]] = {}

    def register(self, name: str, cls: Type[QuotaProbe]) -> None:
        self._adapters[name] = cls

    def get(self, name: str) -> QuotaProbe | None:
        cls = self._adapters.get(name)
        return cls() if cls is not None else None

    def list_adapters(self) -> list[str]:
        return sorted(self._adapters.keys())


class ProbeScheduler:
    """Refreshes all configured pools in a background daemon thread without blocking proxy traffic."""

    def __init__(self, config: RouterConfig, store: StateStore, registry: ProbeRegistry) -> None:
        self.config = config
        self.store = store
        self.registry = registry
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        try:
            self._tz: timezone | ZoneInfo = ZoneInfo(config.server.timezone)
        except Exception:
            self._tz = timezone.utc

    def _update_hysteresis_after_snapshot(self, pool: PoolConfig, now_utc: datetime) -> None:
        """Step (3)-(4) after save_snapshot(): update pace_hysteresis only when confidence != 'none'."""
        snap = self.store.get_snapshot(pool.pool_id)
        if snap is None or not snap.ok or snap.source == "fallback":
            return
        ewma_info = self.store.get_burn_rate_info(pool.pool_id, "five_hour")
        now_ts = now_utc.timestamp()

        cutoff_sets: dict[str, dict[str, float]] = {}
        pool_cutoffs = resolve_effective_cutoffs(self.config.pacing, pool, None)
        cutoff_sets[cutoff_sig(pool_cutoffs["five_hour"], pool_cutoffs["weekly"], pool_cutoffs["monthly"])] = pool_cutoffs

        for tier in self.config.tiers.values():
            for tc in tier.candidates:
                if tc.pool == pool.pool_id:
                    c_cut = resolve_effective_cutoffs(self.config.pacing, pool, tc)
                    cutoff_sets[cutoff_sig(c_cut["five_hour"], c_cut["weekly"], c_cut["monthly"])] = c_cut

        for sig, cutoffs in cutoff_sets.items():
            b_info = evaluate_window_budgets(
                pool=pool,
                snap=snap,
                cutoffs=cutoffs,
                pacing_cfg=self.config.pacing,
                ewma_info=ewma_info,
                now_utc=now_utc,
                tz=self._tz,
            )
            if b_info["confidence"] == "none":
                continue
            prev = self.store.get_pace_hysteresis(pool.pool_id, sig)
            next_state, next_pending, next_hits = compute_pace_transition(
                prev["state"] if prev else None,
                prev["pending_state"] if prev else None,
                prev["pending_hits"] if prev else 0,
                b_physical=b_info["b_physical"],
                time_to_wall_minutes=b_info["time_to_wall_minutes"],
                will_hit_wall_before_reset=b_info["will_hit_wall_before_reset"],
            )
            self.store.update_pace_hysteresis(
                pool.pool_id,
                sig,
                next_state,
                next_pending,
                next_hits,
                now_ts=now_ts,
            )
        # Write-path-only TTL pruning
        self.store.prune_pace_hysteresis(now_ts=now_ts)

    def refresh_pool(self, pool: PoolConfig, now_utc: datetime | None = None) -> QuotaSnapshot:
        """Strict sequence: (1) fetch -> (2) save_snapshot (atomic) -> (3) conditional pace_hysteresis + prune."""
        now_u = now_utc or datetime.now(timezone.utc)
        now_ts = now_u.timestamp()
        probe = self.registry.get(pool.probe)
        if probe is None:
            snap = QuotaSnapshot(
                pool_id=pool.pool_id,
                ok=False,
                source="error",
                error=f"Unknown probe adapter '{pool.probe}'",
            )
            self.store.save_snapshot(snap, ewma_alpha=self.config.pacing.ewma_alpha, now_ts=now_ts)
            return snap
        try:
            snap = probe.fetch(pool, self.store)
        except Exception as exc:
            snap = QuotaSnapshot(
                pool_id=pool.pool_id,
                ok=False,
                source="error",
                error=f"{type(exc).__name__}: {exc}",
            )
        self.store.save_snapshot(snap, ewma_alpha=self.config.pacing.ewma_alpha, now_ts=now_ts)
        try:
            self._update_hysteresis_after_snapshot(pool, now_u)
        except Exception:
            # Step (2) snapshot/EWMA remains durable; reads fall back safely; next refresh reconciles.
            pass
        return self.store.get_snapshot(pool.pool_id) or snap

    def refresh_all(self) -> dict[str, QuotaSnapshot]:
        results: dict[str, QuotaSnapshot] = {}
        for pool_id, pool in self.config.pools.items():
            if not pool.enabled:
                continue
            results[pool_id] = self.refresh_pool(pool)
        return results

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="qrouter-probe-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        interval = max(15, int(self.config.server.probe_interval_seconds))
        while not self._stop_event.is_set():
            self.refresh_all()
            deadline = time.monotonic() + interval
            while not self._stop_event.is_set() and time.monotonic() < deadline:
                self._stop_event.wait(timeout=0.5)
