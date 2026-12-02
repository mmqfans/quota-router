"""SQLite persistence for quota snapshots, EWMA burn rates, preferences, hysteresis, session switches, and metering."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from quota_router.credentials import redact_secrets
from quota_router.models import (
    QuotaSnapshot,
    assert_all_finite,
    reject_non_finite_constant,
    sanitize_non_finite,
    utc_now_iso,
)

MIN_EWMA_INTERVAL_SECONDS = 30.0  # Unified interval threshold to prevent EWMA spikes
RESET_CYCLE_TOLERANCE_SECONDS = 120.0
MAX_INST_BURN_PCT_PER_HOUR = 500.0


def _parse_iso_epoch(val: str | None) -> float | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    except Exception:
        return None


class StateStore:
    """Thread-safe, multi-process-safe SQLite store for quota-router runtime state."""

    def __init__(self, db_path: str | Path, audit_log_path: str | None = None) -> None:
        self.db_path = str(db_path)
        self.audit_log_path = audit_log_path
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # Autocommit mode (isolation_level=None) allows explicit BEGIN IMMEDIATE transactions cleanly.
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextlib.contextmanager
    def _tx_immediate(self) -> Iterator[sqlite3.Connection]:
        """Acquire RLock + SQLite BEGIN IMMEDIATE transaction for cross-process atomicity."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    @staticmethod
    def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg

    def _run_with_busy_retry(self, fn: Any, *, max_attempts: int = 25) -> Any:
        """Bounded retry loop for SQLITE_BUSY / 'database is locked' during cold-start WAL/DDL init."""
        for attempt in range(max_attempts):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                if not self._is_busy_error(exc) or attempt + 1 >= max_attempts:
                    raise
                time.sleep(min(0.25, 0.02 * (attempt + 1)))

    def _init_schema(self) -> None:
        with self._lock:
            # Always configure busy_timeout FIRST on every new connection
            self._conn.execute("PRAGMA busy_timeout=5000")
            # Transitioning a brand-new DB to WAL requires an exclusive lock where SQLite's
            # C-level busy handler can return SQLITE_BUSY immediately; wrap with bounded retry.
            self._run_with_busy_retry(lambda: self._conn.execute("PRAGMA journal_mode=WAL"))
            self._run_with_busy_retry(self._create_tables_immediate_locked)

    def _create_tables_immediate_locked(self) -> None:
        with self._tx_immediate():
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS quota_snapshots (
                        pool_id TEXT PRIMARY KEY,
                        snapshot_json TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS burn_rates (
                        pool_id TEXT NOT NULL,
                        window_name TEXT NOT NULL,
                        ewma_pct_per_hour REAL NOT NULL DEFAULT 0.0,
                        last_used_pct REAL NOT NULL DEFAULT 0.0,
                        last_ts REAL NOT NULL,
                        sample_count INTEGER NOT NULL DEFAULT 0,
                        last_observed_at REAL,
                        window_reset_at TEXT,
                        PRIMARY KEY (pool_id, window_name)
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cooldowns (
                        pool_id TEXT NOT NULL,
                        model TEXT NOT NULL,
                        until_ts REAL NOT NULL,
                        reason TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (pool_id, model)
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_pins (
                        session_key TEXT PRIMARY KEY,
                        tier TEXT NOT NULL,
                        pool_id TEXT NOT NULL,
                        model TEXT NOT NULL,
                        expires_at REAL NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS request_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        ts_iso TEXT NOT NULL,
                        protocol TEXT NOT NULL,
                        tier TEXT NOT NULL,
                        pool_id TEXT NOT NULL,
                        model TEXT NOT NULL,
                        upstream_model TEXT NOT NULL,
                        status_code INTEGER NOT NULL,
                        latency_ms REAL NOT NULL,
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        failover_count INTEGER NOT NULL DEFAULT 0,
                        session_id TEXT,
                        error TEXT
                    )
                    """
                )
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_request_events_ts ON request_events(ts)")
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_request_events_pool_ts ON request_events(pool_id, ts)")
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS manual_states (
                        pool_id TEXT PRIMARY KEY,
                        state_json TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS runtime_preferences (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        revision INTEGER NOT NULL DEFAULT 1,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pace_hysteresis (
                        pool_id TEXT NOT NULL,
                        cutoff_sig TEXT NOT NULL,
                        state TEXT NOT NULL,
                        pending_state TEXT,
                        pending_hits INTEGER NOT NULL DEFAULT 0,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (pool_id, cutoff_sig)
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_switch_state (
                        session_id TEXT NOT NULL,
                        pool_id TEXT NOT NULL,
                        last_model TEXT NOT NULL,
                        last_switch_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (session_id, pool_id)
                    )
                    """
                )
                self._migrate_burn_rates_locked()

    def _migrate_burn_rates_locked(self) -> None:
        """Idempotently migrate legacy burn_rates tables, catching concurrent duplicate-column races."""
        cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(burn_rates)").fetchall()
        }
        additions = (
            ("sample_count", "ALTER TABLE burn_rates ADD COLUMN sample_count INTEGER NOT NULL DEFAULT 0"),
            ("last_observed_at", "ALTER TABLE burn_rates ADD COLUMN last_observed_at REAL"),
            ("window_reset_at", "ALTER TABLE burn_rates ADD COLUMN window_reset_at TEXT"),
        )
        for col_name, ddl in additions:
            if col_name in cols:
                continue
            try:
                self._conn.execute(ddl)
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

    # --- Snapshots & EWMA Burn Rate ---

    def save_snapshot(self, snapshot: QuotaSnapshot, ewma_alpha: float = 0.35, now_ts: float | None = None) -> None:
        now = now_ts if now_ts is not None else time.time()
        snap_dict = snapshot.to_dict()
        # Fail-closed non-finite check BEFORE serialization (covers direct WindowQuota(...) constructors too)
        try:
            assert_all_finite(snap_dict)
            payload = json.dumps(snap_dict, ensure_ascii=False, allow_nan=False)
            effective_snap = snapshot
        except ValueError:
            effective_snap = QuotaSnapshot(
                pool_id=snapshot.pool_id,
                ok=False,
                source="error",
                fetched_at=snapshot.fetched_at,
                windows={},
                error="non_finite_metric",
            )
            payload = json.dumps(effective_snap.to_dict(), ensure_ascii=False, allow_nan=False)

        with self._tx_immediate():
            self._conn.execute(
                """
                INSERT INTO quota_snapshots(pool_id, snapshot_json, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(pool_id) DO UPDATE SET
                    snapshot_json = excluded.snapshot_json,
                    updated_at = excluded.updated_at
                """,
                (effective_snap.pool_id, payload, now),
            )
            # Never pollute EWMA burn rate with error or stale fallback snapshots
            if effective_snap.ok and effective_snap.source != "fallback":
                for win_name, win in effective_snap.windows.items():
                    if win.stale:
                        continue
                    self._update_burn_rate_locked(
                        effective_snap.pool_id,
                        win_name,
                        win.used_percent,
                        win.resets_at,
                        ewma_alpha,
                        now,
                    )

    def _update_burn_rate_locked(
        self,
        pool_id: str,
        window_name: str,
        used_pct: float,
        resets_at: str | None,
        ewma_alpha: float,
        now: float,
    ) -> None:
        row = self._conn.execute(
            """
            SELECT ewma_pct_per_hour, last_used_pct, last_ts, sample_count, last_observed_at, window_reset_at
            FROM burn_rates
            WHERE pool_id = ? AND window_name = ?
            """,
            (pool_id, window_name),
        ).fetchone()

        new_reset_ts = _parse_iso_epoch(resets_at)

        if row is None:
            self._conn.execute(
                """
                INSERT INTO burn_rates(
                    pool_id, window_name, ewma_pct_per_hour, last_used_pct, last_ts,
                    sample_count, last_observed_at, window_reset_at
                ) VALUES(?, ?, 0.0, ?, ?, 0, ?, ?)
                """,
                (pool_id, window_name, used_pct, now, now, resets_at),
            )
            return

        prev_ewma = float(row["ewma_pct_per_hour"])
        prev_used = float(row["last_used_pct"])
        prev_ts = float(row["last_ts"])
        prev_samples = int(row["sample_count"] or 0)
        old_reset_ts = _parse_iso_epoch(row["window_reset_at"])

        # Rolling window without resets_at: baseline only, never fresh EWMA
        if new_reset_ts is None:
            self._conn.execute(
                """
                UPDATE burn_rates
                SET last_used_pct = ?, last_ts = ?, sample_count = 0, last_observed_at = ?, window_reset_at = NULL
                WHERE pool_id = ? AND window_name = ?
                """,
                (used_pct, now, now, pool_id, window_name),
            )
            return

        # Cycle switch or rolling(NULL) -> active transition: reset baseline cleanly
        if old_reset_ts is None or abs(new_reset_ts - old_reset_ts) > RESET_CYCLE_TOLERANCE_SECONDS:
            self._conn.execute(
                """
                UPDATE burn_rates
                SET ewma_pct_per_hour = 0.0, last_used_pct = ?, last_ts = ?,
                    sample_count = 0, last_observed_at = ?, window_reset_at = ?
                WHERE pool_id = ? AND window_name = ?
                """,
                (used_pct, now, now, resets_at, pool_id, window_name),
            )
            return

        dt_seconds = now - prev_ts
        if dt_seconds < MIN_EWMA_INTERVAL_SECONDS:
            # Early return without modifying last_ts/last_observed_at so elapsed interval accumulates
            return

        delta_pct = used_pct - prev_used
        if delta_pct < -1.0:
            # Unexpected same-cycle drop: reset baseline without seeding a negative rate
            self._conn.execute(
                """
                UPDATE burn_rates
                SET last_used_pct = ?, last_ts = ?, last_observed_at = ?, window_reset_at = ?
                WHERE pool_id = ? AND window_name = ?
                """,
                (used_pct, now, now, resets_at, pool_id, window_name),
            )
            return

        dt_hours = dt_seconds / 3600.0
        inst_rate = min(MAX_INST_BURN_PCT_PER_HOUR, max(0.0, delta_pct) / dt_hours)
        if prev_samples == 0:
            # First-sample direct seeding (avoids 65% underestimation from zero seed)
            new_ewma = inst_rate
            new_samples = 1
        else:
            new_ewma = ewma_alpha * inst_rate + (1.0 - ewma_alpha) * prev_ewma
            new_samples = prev_samples + 1

        self._conn.execute(
            """
            UPDATE burn_rates
            SET ewma_pct_per_hour = ?, last_used_pct = ?, last_ts = ?,
                sample_count = ?, last_observed_at = ?, window_reset_at = ?
            WHERE pool_id = ? AND window_name = ?
            """,
            (new_ewma, used_pct, now, new_samples, now, resets_at, pool_id, window_name),
        )

    def _decode_snapshot_safe(self, pool_id: str, raw_json: str) -> QuotaSnapshot:
        """Per-pool read isolation: corrupt/non-finite legacy rows return ok=False without 500-ing /_status."""
        try:
            obj = json.loads(raw_json, parse_constant=reject_non_finite_constant)
            assert_all_finite(obj)
            return QuotaSnapshot.from_dict(obj)
        except Exception:
            return QuotaSnapshot(
                pool_id=pool_id,
                ok=False,
                source="error",
                windows={},
                error="non_finite_metric",
            )

    def get_snapshot(self, pool_id: str) -> QuotaSnapshot | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT snapshot_json FROM quota_snapshots WHERE pool_id = ?", (pool_id,)
            ).fetchone()
        if not row:
            return None
        return self._decode_snapshot_safe(pool_id, str(row["snapshot_json"]))

    def get_all_snapshots(self) -> dict[str, QuotaSnapshot]:
        with self._lock:
            rows = self._conn.execute("SELECT pool_id, snapshot_json FROM quota_snapshots").fetchall()
        return {str(r["pool_id"]): self._decode_snapshot_safe(str(r["pool_id"]), str(r["snapshot_json"])) for r in rows}

    def get_burn_rate(self, pool_id: str, window_name: str = "five_hour") -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT ewma_pct_per_hour FROM burn_rates WHERE pool_id = ? AND window_name = ?",
                (pool_id, window_name),
            ).fetchone()
        return float(row["ewma_pct_per_hour"]) if row else 0.0

    def get_burn_rate_info(self, pool_id: str, window_name: str = "five_hour") -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT ewma_pct_per_hour, last_used_pct, last_ts, sample_count, last_observed_at, window_reset_at
                FROM burn_rates
                WHERE pool_id = ? AND window_name = ?
                """,
                (pool_id, window_name),
            ).fetchone()
        if not row:
            return None
        return {
            "ewma_pct_per_hour": float(row["ewma_pct_per_hour"]),
            "last_used_pct": float(row["last_used_pct"]),
            "last_ts": float(row["last_ts"]),
            "sample_count": int(row["sample_count"] or 0),
            "last_observed_at": float(row["last_observed_at"]) if row["last_observed_at"] is not None else float(row["last_ts"]),
            "window_reset_at": row["window_reset_at"],
        }

    # --- Runtime Preferences (shared across Proxy, CLI, MCP) ---

    def get_runtime_preference(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM runtime_preferences WHERE key = ?",
                (key,),
            ).fetchone()
        if not row:
            return default
        try:
            val = json.loads(row["value_json"], parse_constant=reject_non_finite_constant)
            assert_all_finite(val)
            return val
        except Exception:
            return default

    def set_runtime_preference(self, key: str, value: Any, now_ts: float | None = None) -> int:
        assert_all_finite(value)
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
        now = now_ts if now_ts is not None else time.time()
        with self._tx_immediate():
            self._conn.execute(
                """
                INSERT INTO runtime_preferences(key, value_json, revision, updated_at)
                VALUES(?, ?, 1, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    revision = runtime_preferences.revision + 1,
                    updated_at = excluded.updated_at
                """,
                (key, payload, now),
            )
            row = self._conn.execute(
                "SELECT revision FROM runtime_preferences WHERE key = ?",
                (key,),
            ).fetchone()
            return int(row["revision"]) if row else 1

    def delete_runtime_preference(self, key: str) -> bool:
        with self._tx_immediate():
            cur = self._conn.execute("DELETE FROM runtime_preferences WHERE key = ?", (key,))
            return cur.rowcount > 0

    # --- Pace Hysteresis (SELECT-only reads; write-only from ProbeScheduler.refresh_pool) ---

    def get_pace_hysteresis(self, pool_id: str, sig: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT state, pending_state, pending_hits, updated_at
                FROM pace_hysteresis
                WHERE pool_id = ? AND cutoff_sig = ?
                """,
                (pool_id, sig),
            ).fetchone()
        if not row:
            return None
        return {
            "state": str(row["state"]),
            "pending_state": row["pending_state"],
            "pending_hits": int(row["pending_hits"] or 0),
            "updated_at": float(row["updated_at"]),
        }

    def update_pace_hysteresis(
        self,
        pool_id: str,
        sig: str,
        state: str,
        pending_state: str | None,
        pending_hits: int,
        now_ts: float | None = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        with self._tx_immediate():
            self._conn.execute(
                """
                INSERT INTO pace_hysteresis(pool_id, cutoff_sig, state, pending_state, pending_hits, updated_at)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(pool_id, cutoff_sig) DO UPDATE SET
                    state = excluded.state,
                    pending_state = excluded.pending_state,
                    pending_hits = excluded.pending_hits,
                    updated_at = excluded.updated_at
                """,
                (pool_id, sig, state, pending_state, int(pending_hits), now),
            )

    def prune_pace_hysteresis(self, max_age_seconds: float = 86400.0 * 7, now_ts: float | None = None) -> int:
        now = now_ts if now_ts is not None else time.time()
        with self._tx_immediate():
            cur = self._conn.execute("DELETE FROM pace_hysteresis WHERE updated_at < ?", (now - max_age_seconds,))
            return cur.rowcount

    # --- Session Switch State (SELECT-only reads; write-only on real switch or ack-switch) ---

    def get_session_switch_state(self, session_id: str, pool_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT last_model, last_switch_at, updated_at
                FROM session_switch_state
                WHERE session_id = ? AND pool_id = ?
                """,
                (session_id, pool_id),
            ).fetchone()
        if not row:
            return None
        return {
            "last_model": str(row["last_model"]),
            "last_switch_at": float(row["last_switch_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def record_session_switch(
        self,
        session_id: str,
        pool_id: str,
        model: str,
        *,
        explicit_ack: bool = False,
        session_ttl_seconds: int = 7200,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Record observed model or explicit switch; first observation sets baseline `last_switch_at=0.0`."""
        now = now_ts if now_ts is not None else time.time()
        with self._tx_immediate():
            row = self._conn.execute(
                "SELECT last_model, last_switch_at FROM session_switch_state WHERE session_id = ? AND pool_id = ?",
                (session_id, pool_id),
            ).fetchone()
            if row is None:
                switch_at = now if explicit_ack else 0.0
                self._conn.execute(
                    """
                    INSERT INTO session_switch_state(session_id, pool_id, last_model, last_switch_at, updated_at)
                    VALUES(?, ?, ?, ?, ?)
                    """,
                    (session_id, pool_id, model, switch_at, now),
                )
            else:
                prev_model = str(row["last_model"])
                prev_switch_at = float(row["last_switch_at"])
                switch_at = now if (explicit_ack or prev_model != model) else prev_switch_at
                self._conn.execute(
                    """
                    UPDATE session_switch_state
                    SET last_model = ?, last_switch_at = ?, updated_at = ?
                    WHERE session_id = ? AND pool_id = ?
                    """,
                    (model, switch_at, now, session_id, pool_id),
                )
            # Write-path-only TTL pruning (never on read paths!)
            self._conn.execute(
                "DELETE FROM session_switch_state WHERE updated_at < ?",
                (now - float(session_ttl_seconds),),
            )
            return {"session_id": session_id, "pool_id": pool_id, "last_model": model, "last_switch_at": switch_at}

    # --- Cooldowns ---

    def set_cooldown(self, pool_id: str, model: str, seconds: float, reason: str, now_ts: float | None = None) -> None:
        now = now_ts if now_ts is not None else time.time()
        until = now + max(1.0, seconds)
        with self._tx_immediate():
            self._conn.execute(
                """
                INSERT INTO cooldowns(pool_id, model, until_ts, reason)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(pool_id, model) DO UPDATE SET
                    until_ts = MAX(cooldowns.until_ts, excluded.until_ts),
                    reason = excluded.reason
                """,
                (pool_id, model, until, redact_secrets(reason)[:240]),
            )

    def clear_cooldown(self, pool_id: str, model: str | None = None) -> int:
        with self._tx_immediate():
            if model:
                cur = self._conn.execute("DELETE FROM cooldowns WHERE pool_id = ? AND model = ?", (pool_id, model))
            else:
                cur = self._conn.execute("DELETE FROM cooldowns WHERE pool_id = ?", (pool_id,))
            return cur.rowcount

    def get_cooldown_remaining(self, pool_id: str, model: str, now_ts: float | None = None) -> float:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(until_ts) AS until_ts FROM cooldowns WHERE pool_id = ? AND (model = ? OR model = '*')",
                (pool_id, model),
            ).fetchone()
        if not row or row["until_ts"] is None:
            return 0.0
        return max(0.0, float(row["until_ts"]) - now)

    def list_active_cooldowns(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT pool_id, model, until_ts, reason FROM cooldowns WHERE until_ts > ? ORDER BY until_ts ASC",
                (now,),
            ).fetchall()
        return [
            {
                "pool_id": r["pool_id"],
                "model": r["model"],
                "remaining_seconds": round(float(r["until_ts"]) - now, 1),
                "reason": r["reason"],
            }
            for r in rows
        ]

    # --- Sticky Sessions ---

    def get_session_pin(self, session_key: str, now_ts: float | None = None) -> tuple[str, str] | None:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT pool_id, model, expires_at FROM session_pins WHERE session_key = ?",
                (session_key,),
            ).fetchone()
        if not row or float(row["expires_at"]) <= now:
            return None
        return str(row["pool_id"]), str(row["model"])

    def set_session_pin(
        self,
        session_key: str,
        tier: str,
        pool_id: str,
        model: str,
        ttl_seconds: int,
        now_ts: float | None = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        with self._tx_immediate():
            self._conn.execute(
                """
                INSERT INTO session_pins(session_key, tier, pool_id, model, expires_at)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    tier = excluded.tier,
                    pool_id = excluded.pool_id,
                    model = excluded.model,
                    expires_at = excluded.expires_at
                """,
                (session_key, tier, pool_id, model, now + ttl_seconds),
            )

    # --- Manual / Closed Pool State ---

    def get_manual_state(self, pool_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT state_json FROM manual_states WHERE pool_id = ?", (pool_id,)).fetchone()
        if not row:
            return {}
        try:
            obj = json.loads(row["state_json"], parse_constant=reject_non_finite_constant)
            assert_all_finite(obj)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def save_manual_state(self, pool_id: str, state: dict[str, Any], now_ts: float | None = None) -> None:
        assert_all_finite(state)
        payload = json.dumps(state, ensure_ascii=False, allow_nan=False)
        now = now_ts if now_ts is not None else time.time()
        with self._tx_immediate():
            self._conn.execute(
                """
                INSERT INTO manual_states(pool_id, state_json, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(pool_id) DO UPDATE SET
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (pool_id, payload, now),
            )

    # --- Local Metering & Audit Trail ---

    def record_request(
        self,
        *,
        protocol: str,
        tier: str,
        pool_id: str,
        model: str,
        upstream_model: str,
        status_code: int,
        latency_ms: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        failover_count: int = 0,
        session_id: str | None = None,
        error: str | None = None,
        now_ts: float | None = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        ts_iso = utc_now_iso()
        safe_error = redact_secrets(error)[:300] if error else None
        safe_latency = round(latency_ms, 2) if (isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool) and latency_ms == latency_ms and abs(latency_ms) != float("inf")) else 0.0
        with self._tx_immediate():
            self._conn.execute(
                """
                INSERT INTO request_events(
                    ts, ts_iso, protocol, tier, pool_id, model, upstream_model,
                    status_code, latency_ms, prompt_tokens, completion_tokens,
                    failover_count, session_id, error
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    ts_iso,
                    protocol,
                    tier,
                    pool_id,
                    model,
                    upstream_model,
                    status_code,
                    safe_latency,
                    prompt_tokens,
                    completion_tokens,
                    failover_count,
                    session_id,
                    safe_error,
                ),
            )

        if self.audit_log_path:
            entry = sanitize_non_finite(
                {
                    "ts": ts_iso,
                    "protocol": protocol,
                    "tier": tier,
                    "pool_id": pool_id,
                    "model": model,
                    "upstream_model": upstream_model,
                    "status": status_code,
                    "latency_ms": round(latency_ms, 1) if isinstance(latency_ms, (int, float)) and abs(latency_ms) != float("inf") and latency_ms == latency_ms else None,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "failover_count": failover_count,
                    "error": safe_error,
                }
            )
            try:
                log_path = Path(self.audit_log_path).expanduser()
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")
            except OSError:
                pass

    def get_window_token_usage(self, pool_id: str, lookback_seconds: float, now_ts: float | None = None) -> dict[str, int]:
        now = now_ts if now_ts is not None else time.time()
        since = now - lookback_seconds
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS requests,
                    COALESCE(SUM(COALESCE(prompt_tokens, 0)), 0) AS prompt_tokens,
                    COALESCE(SUM(COALESCE(completion_tokens, 0)), 0) AS completion_tokens
                FROM request_events
                WHERE pool_id = ? AND ts >= ?
                """,
                (pool_id, since),
            ).fetchone()
        return {
            "requests": int(row["requests"]) if row else 0,
            "prompt_tokens": int(row["prompt_tokens"]) if row else 0,
            "completion_tokens": int(row["completion_tokens"]) if row else 0,
            "total_tokens": (int(row["prompt_tokens"]) + int(row["completion_tokens"])) if row else 0,
        }

    def get_recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ts_iso, protocol, tier, pool_id, model, upstream_model,
                       status_code, latency_ms, prompt_tokens, completion_tokens,
                       failover_count, error
                FROM request_events
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_tier_2xx_model(self, tier: str, *, min_ts: float = 0.0) -> tuple[str, str, float] | None:
        """Return (pool_id, model, ts) for the latest 2xx request on `tier` with ts >= min_ts."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT pool_id, model, ts
                FROM request_events
                WHERE tier = ? AND status_code >= 200 AND status_code < 300 AND ts >= ?
                ORDER BY ts DESC, id DESC
                LIMIT 1
                """,
                (tier, float(min_ts)),
            ).fetchone()
        if not row:
            return None
        return str(row["pool_id"]), str(row["model"]), float(row["ts"])
