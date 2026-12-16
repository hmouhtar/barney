"""Standard-library tests for the parts that do not need Telegram or Claude.

Run: PYTHONPATH=bridge python3 -m unittest discover bridge/tests
"""

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from barney_bridge.__main__ import prepare_environment
from barney_bridge.config import load, parse_env
from barney_bridge.schedule import Schedule, parse_time
from barney_bridge.sessions import link, slug
from barney_bridge.state import State
from barney_bridge.telegram_format import split_markdown, to_html


class FormatTest(unittest.TestCase):
    def test_inline(self):
        self.assertEqual(
            to_html("**bold** and *it* with `a<b>` and [x](https://e.com/?a=1&b=2)"),
            '<b>bold</b> and <i>it</i> with <code>a&lt;b&gt;</code> and <a href="https://e.com/?a=1&amp;b=2">x</a>',
        )

    def test_snake_case_is_not_italic(self):
        self.assertEqual(to_html("use my_var_name here"), "use my_var_name here")

    def test_code_block_is_escaped_and_untouched(self):
        self.assertEqual(to_html("```py\nx = a**2 < 3\n```"), '<pre><code class="language-py">x = a**2 &lt; 3</code></pre>')

    def test_headings_bullets_tables(self):
        self.assertEqual(to_html("## Title\n- one\n| a | b |\n| 1 | 2 |"), "<b>Title</b>\n• one\n<pre>| a | b |\n| 1 | 2 |</pre>")

    def test_split_keeps_code_blocks_balanced(self):
        text = "intro\n```sh\n" + "\n".join(f"echo {i}" for i in range(400)) + "\n```\nend"
        chunks = split_markdown(text, limit=500)
        self.assertGreater(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 520)
            self.assertEqual(chunk.count("```") % 2, 0, chunk)
        self.assertTrue(chunks[0].startswith("intro"))
        self.assertTrue(chunks[-1].endswith("end"))

    def test_split_long_line(self):
        chunks = split_markdown("x" * 2000, limit=500)
        self.assertEqual("".join(chunks), "x" * 2000)


class StateTest(unittest.TestCase):
    def test_routing_and_sessions_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = State(path, "general")
            state.link("Store", 3007)
            state.set_session("Store", "abc")
            state.set_session("general", "gen")
            again = State(path, "general")
            self.assertEqual(again.folder_for_thread(3007), "Store")
            self.assertEqual(again.folder_for_thread(None), "general")
            self.assertIsNone(again.folder_for_thread(999))
            self.assertEqual(again.session("Store"), "abc")
            self.assertEqual(again.session("general"), "gen")

    def test_relink_moves_topic_and_keeps_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json", "general")
            state.link("old", 5)
            state.set_session("old", "s1")
            state.link("new", 5)
            self.assertEqual(state.folder_for_thread(5), "new")
            self.assertEqual(state.session("old"), "s1")


class SessionsTest(unittest.TestCase):
    def test_slug_matches_claude_code(self):
        self.assertEqual(slug(Path("/Users/me/Local Sites/a_b/wp-content")), "-Users-me-Local-Sites-a-b-wp-content")

    def test_link_moves_history_merges_and_repeats(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            project, projects_dir = tmp / "Store", tmp / "claude-projects"
            (project / ".git" / "info").mkdir(parents=True)
            shared = project / ".claude-sessions"
            (shared / "memory").mkdir(parents=True)
            (shared / "memory" / "MEMORY.md").write_text("mac notes")
            (shared / "mac.jsonl").write_text("m")
            history = projects_dir / slug(project)
            (history / "memory").mkdir(parents=True)
            (history / "memory" / "MEMORY.md").write_text("container notes")
            (history / "box.jsonl").write_text("b")
            (history / "mac.jsonl").write_text("m")

            self.assertIn("existing history moved in", link(project, projects_dir, "container"))
            self.assertTrue(history.is_symlink())
            self.assertEqual(sorted(p.name for p in shared.iterdir()), ["box.jsonl", "conflicts", "mac.jsonl", "memory"])
            self.assertEqual((shared / "memory" / "MEMORY.md").read_text(), "mac notes")
            self.assertEqual((shared / "conflicts" / "container" / "memory" / "MEMORY.md").read_text(), "container notes")
            self.assertIn("/.claude-sessions/", (project / ".git" / "info" / "exclude").read_text())

            self.assertIn("already linked", link(project, projects_dir, "container"))
            self.assertEqual((project / ".git" / "info" / "exclude").read_text().count(".claude-sessions"), 1)


class ScheduleTest(unittest.TestCase):
    def test_parse_time_needs_offset(self):
        self.assertEqual(parse_time("2026-10-22T09:00:00-04:00"), datetime(2026, 10, 22, 13, tzinfo=timezone.utc))
        self.assertEqual(parse_time("2026-10-22T13:00:00Z"), datetime(2026, 10, 22, 13, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            parse_time("2026-10-22T09:00:00")

    def test_jobs_persist_and_run_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedule.json"
            now = datetime(2026, 10, 20, tzinfo=timezone.utc)
            schedule = Schedule(path)
            soon = schedule.add("Store", now + timedelta(days=2), "check build")
            later = schedule.add("Store", now + timedelta(days=5), "later")
            schedule.add("OtherProject", now + timedelta(days=1), "other")
            again = Schedule(path)
            self.assertEqual([job["id"] for job in again.for_folder("Store")], [soon["id"], later["id"]])
            self.assertFalse(again.cancel("OtherProject", soon["id"]))
            self.assertTrue(again.cancel("Store", later["id"]))
            due = again.take_due(now + timedelta(days=3))
            self.assertEqual(sorted(job["prompt"] for job in due), ["check build", "other"])
            self.assertEqual(Schedule(path).jobs, [])


class ConfigTest(unittest.TestCase):
    def test_parse_env(self):
        self.assertEqual(parse_env("# c\nA=1\nB='two'\nC=\"x=y\"\n\nbad"), {"A": "1", "B": "two", "C": "x=y"})

    def load_config(self, extra: str):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config.env").write_text("TELEGRAM_BOT_TOKEN=t\nCHAT_ID=-1\nALLOWED_USERS=1\n" + extra)
            return load(home)

    def test_private_settings(self):
        cfg = self.load_config("TELEGRAM_BOT_TOKEN=private-value")
        self.assertNotIn(cfg.token, repr(cfg))
        with patch.dict(os.environ, TELEGRAM_BOT_TOKEN="a", BARNEY_TELEGRAM_BOT_TOKEN="b", OTHER="c"):
            prepare_environment()
            self.assertNotIn("TELEGRAM_BOT_TOKEN", os.environ)
            self.assertNotIn("BARNEY_TELEGRAM_BOT_TOKEN", os.environ)
            self.assertEqual(os.environ["OTHER"], "c")

    def test_require_group_and_valid_allowlist(self):
        for bad in ("CHAT_ID=1", "CHAT_ID=0", "ALLOWED_USERS=, ,", "ALLOWED_USERS=1,-2", "ALLOWED_USERS=abc"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.load_config(bad)
        self.assertEqual(self.load_config("ALLOWED_USERS=1, 2,1").allowed_users, {1, 2})

    def test_model_and_effort(self):
        cfg = self.load_config("CLAUDE_MODEL=claude-opus-5-5\nCLAUDE_EFFORT=high\nCODEX_MODEL=gpt-6.2-sol\nCODEX_EFFORT=high\n")
        self.assertEqual((cfg.model, cfg.effort, cfg.codex_model, cfg.codex_effort), ("claude-opus-5-5", "high", "gpt-6.2-sol", "high"))

    def test_empty_model_and_effort_use_the_tool_settings(self):
        cfg = self.load_config("CLAUDE_MODEL=\nCLAUDE_EFFORT=\n")
        self.assertEqual((cfg.model, cfg.effort, cfg.codex_model, cfg.codex_effort), (None, None, None, None))

    def test_default_agent(self):
        self.assertTrue(self.load_config("DEFAULT_AGENT=Codex\n").default_codex)
        self.assertFalse(self.load_config("DEFAULT_AGENT=claude\n").default_codex)
        self.assertFalse(self.load_config("").default_codex)


if __name__ == "__main__":
    unittest.main()
