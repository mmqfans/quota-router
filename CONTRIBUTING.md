# Contributing to quota-router

Thank you for contributing to `quota-router`.

## Design Principles

1. **Zero mandatory third-party dependencies**: Core functionality runs on Python 3.11+ standard library. Optional extras belong in `pyproject.toml`.
2. **Protocol-preserving passthrough**: Preserve incoming request and response schemas and `usage` fields without lossy cross-protocol translation.
3. **Never store or log secrets**: Credentials are referenced via `env`, `env_file`, or `command` only.
4. **Fail loud on exhaustion**: When all candidates in a tier are exhausted, return HTTP `503` with `Retry-After` rather than silently escalating to a different tier.

## Running Tests

Run the built-in test suite with `unittest`:

```bash
PYTHONPATH=src python3.11 -m unittest discover -s tests -v
```

## Adding a Quota Probe Adapter

See [docs/ADAPTER_GUIDE.md](docs/ADAPTER_GUIDE.md) for the `QuotaProbe` interface and registration steps. Include unit tests using mocked responses and a redacted example block in `config.example.toml`.
