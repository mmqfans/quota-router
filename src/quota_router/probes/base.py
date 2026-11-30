"""Standard QuotaProbe interface, registry, and non-blocking background scheduler."""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from typing import Type

from quota_router.config import PoolConfig, RouterConfig
from quota_router.models import QuotaSnapshot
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

    def refresh_pool(self, pool: PoolConfig) -> QuotaSnapshot:
        probe = self.registry.get(pool.probe)
        if probe is None:
            snap = QuotaSnapshot(
                pool_id=pool.pool_id,
                ok=False,
                source="error",
                error=f"Unknown probe adapter '{pool.probe}'",
            )
            self.store.save_snapshot(snap, ewma_alpha=self.config.pacing.ewma_alpha)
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
        self.store.save_snapshot(snap, ewma_alpha=self.config.pacing.ewma_alpha)
        return snap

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
            # Sleep in short increments for quick shutdown
            deadline = time.monotonic() + interval
            while not self._stop_event.is_set() and time.monotonic() < deadline:
                self._stop_event.wait(timeout=0.5)
