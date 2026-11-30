"""SQLite persistence for quota snapshots, EWMA burn rates, local metering, session pins, and cooldowns."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from quota_router.credentials import redact_secrets
from quota_router.models import QuotaSnapshot, utc_now_iso

MIN_BURN_DT_HOURS = 30.0 / 3600.0  # Ignore <30s sub-intervals to prevent EWMA spikes
MAX_INST_BURN_PCT_PER_HOUR = 500.0


class StateStore:
    """Thread-safe SQLite store for quota-router runtime state and request telemetry."""

    def __init__(self, db_path: str, audit_log_path: str | None = None) -> None:
        self.db_path = db_path
        self.audit_log_path = audit_log_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA busy_timeout=5000;
                CREATE TABLE IF NOT EXISTS quota_snapshots (
                    pool_id TEXT PRIMARY KEY,
                    snapshot_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS burn_rates (
                    pool_id TEXT NOT NULL,
                    window_name TEXT NOT NULL,
                    ewma_pct_per_hour REAL NOT NULL DEFAULT 0.0,
                    last_used_pct REAL NOT NULL DEFAULT 0.0,
                    last_ts REAL NOT NULL,
                    PRIMARY KEY (pool_id, window_name)
                );
                CREATE TABLE IF NOT EXISTS cooldowns (
                    pool_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    until_ts REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (pool_id, model)
                );
                CREATE TABLE IF NOT EXISTS session_pins (
                    session_key TEXT PRIMARY KEY,
                    tier TEXT NOT NULL,
                    pool_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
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
                );
                CREATE INDEX IF NOT EXISTS idx_request_events_ts ON request_events(ts);
                CREATE INDEX IF NOT EXISTS idx_request_events_pool_ts ON request_events(pool_id, ts);
                CREATE TABLE IF NOT EXISTS manual_states (
                    pool_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    # --- Snapshots & EWMA Burn Rate ---

    def save_snapshot(self, snapshot: QuotaSnapshot, ewma_alpha: float = 0.35, now_ts: float | None = None) -> None:
        now = now_ts if now_ts is not None else time.time()
        payload = json.dumps(snapshot.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO quota_snapshots(pool_id, snapshot_json, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(pool_id) DO UPDATE SET
                    snapshot_json = excluded.snapshot_json,
                    updated_at = excluded.updated_at
                """,
                (snapshot.pool_id, payload, now),
            )
            # Never pollute EWMA burn rate with stale fallback snapshots
            if snapshot.ok and snapshot.source != "fallback":
                for win_name, win in snapshot.windows.items():
                    if win.stale:
                        continue
                    self._update_burn_rate_locked(snapshot.pool_id, win_name, win.used_percent, ewma_alpha, now)
            self._conn.commit()

    def _update_burn_rate_locked(
        self,
        pool_id: str,
        window_name: str,
        used_pct: float,
        ewma_alpha: float,
        now: float,
    ) -> None:
        row = self._conn.execute(
            "SELECT ewma_pct_per_hour, last_used_pct, last_ts FROM burn_rates WHERE pool_id = ? AND window_name = ?",
            (pool_id, window_name),
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO burn_rates(pool_id, window_name, ewma_pct_per_hour, last_used_pct, last_ts) VALUES(?, ?, 0.0, ?, ?)",
                (pool_id, window_name, used_pct, now),
            )
            return

        prev_ewma = float(row["ewma_pct_per_hour"])
        prev_used = float(row["last_used_pct"])
        prev_ts = float(row["last_ts"])
        dt_hours = (now - prev_ts) / 3600.0
        if dt_hours < MIN_BURN_DT_HOURS:
            return
        delta_pct = used_pct - prev_used
        if delta_pct < -1.0:
            new_ewma = prev_ewma * (1.0 - ewma_alpha)
        else:
            inst_rate = min(MAX_INST_BURN_PCT_PER_HOUR, max(0.0, delta_pct) / dt_hours)
            new_ewma = ewma_alpha * inst_rate + (1.0 - ewma_alpha) * prev_ewma

        self._conn.execute(
            """
            UPDATE burn_rates
            SET ewma_pct_per_hour = ?, last_used_pct = ?, last_ts = ?
            WHERE pool_id = ? AND window_name = ?
            """,
            (new_ewma, used_pct, now, pool_id, window_name),
        )

    def get_snapshot(self, pool_id: str) -> QuotaSnapshot | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT snapshot_json FROM quota_snapshots WHERE pool_id = ?", (pool_id,)
            ).fetchone()
        if not row:
            return None
        return QuotaSnapshot.from_dict(json.loads(row["snapshot_json"]))

    def get_all_snapshots(self) -> dict[str, QuotaSnapshot]:
        with self._lock:
            rows = self._conn.execute("SELECT pool_id, snapshot_json FROM quota_snapshots").fetchall()
        return {str(r["pool_id"]): QuotaSnapshot.from_dict(json.loads(r["snapshot_json"])) for r in rows}

    def get_burn_rate(self, pool_id: str, window_name: str = "five_hour") -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT ewma_pct_per_hour FROM burn_rates WHERE pool_id = ? AND window_name = ?",
                (pool_id, window_name),
            ).fetchone()
        return float(row["ewma_pct_per_hour"]) if row else 0.0

    # --- Cooldowns ---

    def set_cooldown(self, pool_id: str, model: str, seconds: float, reason: str, now_ts: float | None = None) -> None:
        now = now_ts if now_ts is not None else time.time()
        until = now + max(1.0, seconds)
        with self._lock:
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
            self._conn.commit()

    def clear_cooldown(self, pool_id: str, model: str | None = None) -> int:
        with self._lock:
            if model:
                cur = self._conn.execute("DELETE FROM cooldowns WHERE pool_id = ? AND model = ?", (pool_id, model))
            else:
                cur = self._conn.execute("DELETE FROM cooldowns WHERE pool_id = ?", (pool_id,))
            self._conn.commit()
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
        with self._lock:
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
            self._conn.commit()

    # --- Manual / Closed Pool State ---

    def get_manual_state(self, pool_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT state_json FROM manual_states WHERE pool_id = ?", (pool_id,)).fetchone()
        return json.loads(row["state_json"]) if row else {}

    def save_manual_state(self, pool_id: str, state: dict[str, Any], now_ts: float | None = None) -> None:
        now = now_ts if now_ts is not None else time.time()
        payload = json.dumps(state, ensure_ascii=False)
        with self._lock:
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
            self._conn.commit()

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
        with self._lock:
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
                    round(latency_ms, 2),
                    prompt_tokens,
                    completion_tokens,
                    failover_count,
                    session_id,
                    safe_error,
                ),
            )
            self._conn.commit()

        if self.audit_log_path:
            entry = {
                "ts": ts_iso,
                "protocol": protocol,
                "tier": tier,
                "pool_id": pool_id,
                "model": model,
                "upstream_model": upstream_model,
                "status": status_code,
                "latency_ms": round(latency_ms, 1),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "failover_count": failover_count,
                "error": safe_error,
            }
            try:
                log_path = Path(self.audit_log_path).expanduser()
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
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
