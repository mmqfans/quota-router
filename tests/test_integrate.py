"""Tests for safe harness integration (dry-run, apply, backup, revert)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from quota_router.config import load_config_from_dict
from quota_router.integrate import integrate_harness, revert_harness


class TestHarnessIntegrate(unittest.TestCase):
    def test_codex_dry_run_apply_and_revert(self) -> None:
        cfg = load_config_from_dict({"server": {"host": "127.0.0.1", "port": 41580}})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            backup_dir = home / "backups"
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            original = 'model_provider = "openai"\nmodel = "gpt-example"\n'
            codex_cfg.write_text(original, encoding="utf-8")

            preview = integrate_harness("codex", cfg, apply=False, home_dir=home, backup_dir=backup_dir)
            self.assertFalse(preview["applied"])
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), original)

            applied = integrate_harness("codex", cfg, apply=True, home_dir=home, backup_dir=backup_dir)
            self.assertTrue(applied["applied"])
            updated = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("[model_providers.quota-router]", updated)
            self.assertIn('model_provider = "openai"', updated)

            ok, _ = revert_harness("codex", backup_dir=backup_dir)
            self.assertTrue(ok)
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), original)

    def test_hermes_creates_isolated_profile(self) -> None:
        cfg = load_config_from_dict({"server": {"host": "127.0.0.1", "port": 41580}})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            backup_dir = home / "backups"
            res = integrate_harness("hermes", cfg, apply=True, home_dir=home, backup_dir=backup_dir)
            self.assertTrue(res["applied"])
            profile = home / ".hermes" / "profiles" / "quota-router" / "config.yaml"
            self.assertTrue(profile.is_file())
            self.assertIn("auto:long", profile.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
