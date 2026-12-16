"""Regression checks against installed Hermes; all state lives in a temporary home."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_home = tempfile.TemporaryDirectory(prefix="hermes-model-recovery-")
os.environ["HERMES_HOME"] = _home.name

from datetime import datetime
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionEntry, SessionSource, SessionStore, build_session_key
from gateway.session_recovery import SessionRecoveryMixin
from gateway.run_turn import GatewayTurnMixin
from agent.session_source import session_source_for

CHOICE = {"model": "gpt-6-astra", "provider": "openai-codex"}
RUNTIME = {"provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex",
           "api_mode": "codex_responses", "fallback_active": False}
SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id="regression-chat",
                       chat_type="group", thread_id="1", user_id="test-user")


class ModelRecoveryTests(unittest.TestCase):
    def recover(self, config, model="gpt-6-astra"):
        return SessionRecoveryMixin()._create_entry_from_recovered_row(
            row={"id": "recovered", "model": model, "model_config": config},
            session_key=build_session_key(SOURCE), source=SOURCE, now=datetime.now())

    def test_explicit_choice_beats_runtime_fallback(self):
        entry = self.recover({**CHOICE, "api_key": "secret", "api_mode": "private",
                              "gateway_runtime": {"provider": "antigravity", "fallback_active": True}},
                             model="gemini-3.1-pro-high")
        self.assertEqual(entry.model_override, CHOICE)
        self.assertNotIn("secret", json.dumps(entry.to_dict()))

    def test_inherited_runtime_restores_codex_provider(self):
        self.assertEqual(self.recover({"gateway_runtime": RUNTIME}).model_override,
                         {**CHOICE, "base_url": RUNTIME["base_url"]})

    def test_json_model_config(self):
        self.assertEqual(self.recover(json.dumps(CHOICE)).model_override, CHOICE)

    def test_transient_fallback_is_not_pinned(self):
        self.assertIsNone(self.recover({"gateway_runtime": {"fallback_active": True}},
                                      model="gemini-3.1-pro-high").model_override)

    def test_invalid_model_config_does_not_crash(self):
        for config in ("{broken", "[]", [], None):
            with self.subTest(config=config):
                self.assertIsNone(self.recover(config, model=None).model_override)

    def test_stale_route_recovers_choice_and_survives_cold_reload(self):
        with tempfile.TemporaryDirectory(dir=_home.name) as scratch:
            with patch.dict(os.environ, {"HERMES_HOME": scratch}):
                store = SessionStore(Path(scratch) / "sessions", GatewayConfig())
                entry = store.get_or_create_session(SOURCE)
                store._db.update_session_model(entry.session_id, CHOICE["model"], provider=CHOICE["provider"])
                store.set_model_override(entry.session_key, CHOICE)
                store._db.end_session(entry.session_id, end_reason="agent_close")
                recovered = store.get_or_create_session(SOURCE)
                self.assertEqual(recovered.session_id, entry.session_id)
                self.assertEqual(recovered.model_override, CHOICE)
                restarted = SessionStore(Path(scratch) / "sessions", GatewayConfig())
                self.assertEqual(restarted.get_or_create_session(SOURCE).model_override, CHOICE)

    def test_worker_source_ignores_inherited_telegram_context(self):
        with patch("agent.session_source.get_session_env", side_effect=lambda k, d=None:
                   "telegram" if k == "HERMES_SESSION_SOURCE" else d):
            self.assertEqual(session_source_for("subagent"), "subagent")
            self.assertEqual(session_source_for("telegram"), "telegram")


class ContinuationTests(unittest.IsolatedAsyncioTestCase):
    async def run_result(self, row):
        runner = MagicMock()
        runner._is_intentional_silence.return_value = False
        runner._clear_restart_failure_count = AsyncMock()
        runner.async_session_store.clear_resume_pending = AsyncMock()
        runner.async_session_store._save = AsyncMock()
        runner.async_session_store._record_gateway_session_peer = AsyncMock()
        runner._session_db.get_session = AsyncMock(return_value=row)
        entry = SessionEntry(session_key="test-key", session_id="parent",
                             created_at=datetime.now(), updated_at=datetime.now(), origin=SOURCE)
        await GatewayTurnMixin._hmwa_shape_agent_response(
            runner, {"session_id": "child", "final_response": "done", "completed": True},
            SOURCE, [], entry, "test-key", "test-key", 1, "parent", "telegram", time.time())
        return entry, runner

    async def test_worker_result_cannot_replace_topic(self):
        for row in ({"source": "subagent"},
                    {"source": "telegram", "model_config": {"_delegate_from": "parent"}},
                    {"source": "telegram", "model_config": '{"_delegate_from":"parent"}'}):
            with self.subTest(row=row):
                entry, runner = await self.run_result(row)
                self.assertEqual(entry.session_id, "parent")
                runner.async_session_store._save.assert_not_awaited()

    async def test_real_compression_continuation_is_published(self):
        entry, runner = await self.run_result({"source": "telegram", "model_config": {}})
        self.assertEqual(entry.session_id, "child")
        runner.async_session_store._save.assert_awaited_once()

    async def test_inherited_worker_marker_does_not_block_compression(self):
        entry, runner = await self.run_result(
            {"source": "telegram", "model_config": {"_delegate_from": "older-ancestor"}})
        self.assertEqual(entry.session_id, "child")


if __name__ == "__main__":
    unittest.main()
