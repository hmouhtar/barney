#!/usr/bin/env python3
"""Profile migrations using an isolated temporary Hermes home."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

spec = importlib.util.spec_from_file_location("barney_bootstrap", Path(__file__).resolve().parents[1] / "hermes-bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


class ConfigMigrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.defaults = self.home / "defaults.yaml"
        self.defaults.write_text(yaml.safe_dump({
            "display": {"busy_input_mode": "steer"},
            "providers": {"antigravity": {"session_affinity_header": "X-Hermes-Session"}},
        }))
        self.path = self.home / "config.yaml"
        for mock in (patch.object(bootstrap, "HOME", self.home), patch.object(bootstrap, "source_file", return_value=self.defaults)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_existing_queue_migrates_and_provider_settings_survive(self):
        self.path.write_text(yaml.safe_dump({"display": {"busy_input_mode": "queue"}, "model": {"default": "saved-model"}, "providers": {"antigravity": {"api": "http://localhost/custom"}}}))
        bootstrap.prepare_config()
        config = yaml.safe_load(self.path.read_text())
        self.assertEqual(config["display"]["busy_input_mode"], "steer")
        self.assertEqual(config["providers"]["antigravity"]["session_affinity_header"], "X-Hermes-Session")
        self.assertEqual(config["providers"]["antigravity"]["api"], "http://localhost/custom")
        self.assertEqual(config["model"]["default"], "saved-model")
        self.assertTrue(self.path.with_suffix(".yaml.bak-barney").exists())

    def test_later_explicit_queue_choice_is_preserved(self):
        bootstrap.prepare_config()
        config = yaml.safe_load(self.path.read_text())
        config["display"]["busy_input_mode"] = "queue"
        self.path.write_text(yaml.safe_dump(config))
        bootstrap.prepare_config()
        self.assertEqual(yaml.safe_load(self.path.read_text())["display"]["busy_input_mode"], "queue")

    def test_other_busy_mode_is_not_overwritten(self):
        self.path.write_text(yaml.safe_dump({"display": {"busy_input_mode": "interrupt"}}))
        bootstrap.prepare_config()
        self.assertEqual(yaml.safe_load(self.path.read_text())["display"]["busy_input_mode"], "interrupt")


class TelegramCredentialsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        for mock in (
            patch.object(bootstrap, "HOME", self.home),
            patch.object(bootstrap.Path, "home", return_value=self.home),
            patch.dict(bootstrap.os.environ, {"BARNEY_TELEGRAM_BOT_TOKEN": "", "BARNEY_TELEGRAM_OWNER_ID": ""}),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_environment_values_win(self):
        (self.home / ".env").write_text("TELEGRAM_BOT_TOKEN=1:saved\nTELEGRAM_ALLOWED_USERS=2\n")
        with patch.dict(bootstrap.os.environ, {"BARNEY_TELEGRAM_BOT_TOKEN": "3:env", "BARNEY_TELEGRAM_OWNER_ID": "4"}):
            self.assertEqual(bootstrap.telegram_credentials(), ("3:env", "4"))

    def test_restart_reuses_saved_profile_values(self):
        (self.home / ".env").write_text("TELEGRAM_BOT_TOKEN=1:saved\nTELEGRAM_ALLOWED_USERS=2\n")
        self.assertEqual(bootstrap.telegram_credentials(), ("1:saved", "2"))

    def test_missing_values_stay_empty(self):
        self.assertEqual(bootstrap.telegram_credentials(), ("", ""))


if __name__ == "__main__":
    unittest.main()
