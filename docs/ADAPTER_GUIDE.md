# Writing Custom Quota Probe Adapters

`quota-router` uses a minimal `QuotaProbe` contract (`src/quota_router/probes/base.py`) so adding a new subscription plan takes ~40 lines of Python.

## 1. Built-in Adapters

| Adapter Name | Mechanism | Typical Use Case |
|---|---|---|
| `opencode_go` | CLI JSON quota output (configurable `probe_command`) | Subscription plans with CLI usage reporting |
| `commandcode` | HTTP billing credits API (Bearer token) | Subscription plans with HTTP window-limit endpoints |
| `volcengine_ark` | CLI plan periods JSON with cached fallback | Expiring multi-window subscription plans |
| `manual` | Control-plane calibration + auto-expiring 5h/weekly windows | Closed consumer/OAuth pools without public quota APIs |
| `metering` | Local SQLite token counting + upstream 429 cooldowns | Pay-as-you-go or API-key pools without quota APIs |

## 2. Implementing a New Adapter

Create a module under `src/quota_router/probes/my_provider.py`:

```python
from quota_router.config import PoolConfig
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.probes.base import QuotaProbe
from quota_router.store import StateStore


class MyProviderProbe(QuotaProbe):
    adapter_name = "my_provider"

    def fetch(self, pool: PoolConfig, store: StateStore) -> QuotaSnapshot:
        # 1. Resolve credentials via quota_router.credentials.resolve_credential(pool.credential)
        # 2. Query your provider's usage endpoint or CLI with a bounded timeout (<=15s)
        # 3. Return a normalized QuotaSnapshot
        return QuotaSnapshot(
            pool_id=pool.pool_id,
            ok=True,
            source="api",
            windows={
                "five_hour": WindowQuota(name="five_hour", used_percent=25.0, window_seconds=5 * 3600),
                "weekly": WindowQuota(name="weekly", used_percent=40.0, window_seconds=7 * 86400),
            },
            expires_at=pool.expires_at,
        )
```

## 3. Registering the Adapter

Register your class in `src/quota_router/probes/__init__.py`:

```python
reg.register("my_provider", MyProviderProbe)
```

Then reference `probe = "my_provider"` in `config.toml` and verify with `qrouter doctor --probe`.

## 4. Adapter Best Practices

- **Never block proxy requests**: Probes run exclusively in the background scheduler or on explicit `status --refresh` / `doctor --probe`.
- **Fail gracefully**: On network or auth error, return `QuotaSnapshot(pool_id=..., ok=False, source=..., error=...)` or fall back to the previous cached snapshot marked `stale=True`.
- **Redact secrets**: Never include API keys or Authorization headers in `error` or `metadata`.
