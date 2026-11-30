"""Tests for configuration loading, validation, and safe credential resolution."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from quota_router.config import load_config, load_config_from_dict
from quota_router.credentials import CredentialRef, mask_secret, redact_secrets, resolve_credential


class TestConfigAndCredentials(unittest.TestCase):
    def test_redact_and_mask_secrets(self) -> None:
        self.assertEqual(mask_secret(None), "<missing>")
        self.assertEqual(mask_secret("short"), "***")
        self.assertEqual(mask_secret("sk-1234567890abcdef"), "sk-1...def")
        cleaned = redact_secrets("Authorization: Bearer sk-secret123456789 failed")
        self.assertNotIn("sk-secret123456789", cleaned)
        self.assertIn("[REDACTED]", cleaned)

    def test_resolve_credential_env_and_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text('TEST_QROUTER_KEY="sk-fromfile123456"\n', encoding="utf-8")

            ref = CredentialRef(env="TEST_QROUTER_KEY", env_file=str(env_file))
            os.environ.pop("TEST_QROUTER_KEY", None)
            secret, src = resolve_credential(ref)
            self.assertEqual(secret, "sk-fromfile123456")
            self.assertIn("env_file:", src)

            os.environ["TEST_QROUTER_KEY"] = "sk-fromenv987654"
            try:
                secret2, src2 = resolve_credential(ref)
                self.assertEqual(secret2, "sk-fromenv987654")
                self.assertEqual(src2, "env:TEST_QROUTER_KEY")
            finally:
                os.environ.pop("TEST_QROUTER_KEY", None)

    def test_non_loopback_requires_auth_token(self) -> None:
        cfg = load_config_from_dict({"server": {"host": "0.0.0.0", "port": 41580}})
        errs = cfg.validate()
        self.assertTrue(any("Non-loopback" in e for e in errs))

        cfg_ok = load_config_from_dict({"server": {"host": "127.0.0.1", "port": 41580}})
        self.assertEqual(cfg_ok.validate(), [])

    def test_load_example_toml(self) -> None:
        example = Path(__file__).resolve().parents[1] / "config.example.toml"
        cfg = load_config(str(example))
        self.assertEqual(cfg.validate(), [])
        self.assertIn("provider_a", cfg.pools)
        self.assertIn("long", cfg.tiers)
        self.assertTrue(cfg.tiers["long"].sticky)
        self.assertFalse(cfg.tiers["fast"].sticky)


if __name__ == "__main__":
    unittest.main()
