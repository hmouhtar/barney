"""Codex runs, with a fake codex executable. No model calls."""

import asyncio
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    from barney_bridge import codex
except ImportError:
    codex = None


def events(*items):
    return "\n".join(json.dumps(item) for item in items)


THREAD = {"type": "thread.started", "thread_id": "th-1"}
COMMAND = {"type": "item.started", "item": {"type": "command_execution", "command": "/bin/bash -lc 'ls -la'"}}
ANSWER = {"type": "item.completed", "item": {"type": "agent_message", "text": "Two files."}}
DONE = {"type": "turn.completed", "usage": {}}


@unittest.skipIf(codex is None, "barney_bridge is not importable")
class SplitTest(unittest.TestCase):
    def test_prefix(self):
        self.assertEqual(codex.split_prefix("codex: fix the quote"), ("fix the quote", True))
        self.assertEqual(codex.split_prefix("  Codex:check"), ("check", True))
        self.assertEqual(codex.split_prefix("ask codex: later"), ("ask codex: later", False))

    def test_route(self):
        self.assertEqual(codex.route("codex: fix it", False), ("fix it", True))
        self.assertEqual(codex.route("fix it", False), ("fix it", False))
        self.assertEqual(codex.route("fix it", True), ("fix it", True))
        self.assertEqual(codex.route("Claude: fix it", True), ("fix it", False))
        self.assertEqual(codex.route("codex: fix it", True), ("fix it", True))

    def test_files(self):
        text = "Here they are.\nMEDIA:/tmp/a b.png\n\n  MEDIA: /tmp/c.pdf\nDone. See MEDIA:/not/this.png"
        self.assertEqual(codex.split_files(text), (
            "Here they are.\n\nDone. See MEDIA:/not/this.png",
            [Path("/tmp/a b.png"), Path("/tmp/c.pdf")],
        ))
        self.assertEqual(codex.split_files("No files."), ("No files.", []))


@unittest.skipIf(codex is None, "barney_bridge is not importable")
class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def fake(self, script: str) -> Path:
        """A codex executable. It records its arguments, one per line."""
        path = self.dir / "codex"
        path.write_text("#!/bin/bash\nprintf '%s\\n' \"$@\" >> \"$(dirname \"$0\")/args\"\n" + script)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return path

    def run_codex(self, script, thread_id=None, during=None, **choice):
        calls = {"thread": [], "tools": [], "procs": []}

        async def main():
            task = asyncio.ensure_future(codex.run_turn(
                topic="test", folder=self.dir, prompt="list the files", thread_id=thread_id,
                on_thread=calls["thread"].append, on_text=lambda text: None,
                on_tool=lambda name, args: calls["tools"].append((name, args)),
                on_process=calls["procs"].append, **choice,
            ))
            if during:
                await during(calls)
            return await asyncio.wait_for(task, 10)

        with mock.patch.object(codex, "CODEX", str(self.fake(script))):
            result = asyncio.run(main())
        args = (self.dir / "args").read_text().splitlines() if (self.dir / "args").exists() else []
        return result, calls, args

    def test_new_thread_answers(self):
        result, calls, args = self.run_codex(f"cat <<'EOF'\n{events(THREAD, COMMAND, ANSWER, DONE)}\nEOF\n")
        self.assertEqual(result.text, "Two files.")
        self.assertFalse(result.is_error)
        self.assertEqual(calls["thread"], ["th-1"])
        self.assertEqual(calls["tools"], [("Bash", {"command": "ls -la"})])
        self.assertEqual(calls["procs"][-1], None)
        self.assertNotIn("resume", args)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", args)
        # The prompt spans several lines: the bridge's note, then the message.
        self.assertEqual(args[-1], "list the files")
        self.assertIn("Telegram", "\n".join(args))

    def test_resume_continues_the_thread(self):
        result, _, args = self.run_codex(f"cat <<'EOF'\n{events(THREAD, ANSWER, DONE)}\nEOF\n", thread_id="th-1")
        self.assertEqual(result.text, "Two files.")
        self.assertEqual(args[:3], ["exec", "resume", "--json"])
        self.assertIn("th-1", args)
        self.assertEqual(args[-1], "list the files")
        # A thread that started before file sending learns about it here.
        self.assertIn("MEDIA:", "\n".join(args))

    def test_model_and_effort_go_on_every_run(self):
        script = (
            'if [ "$2" = resume ]; then echo "no such thread" >&2; exit 1; fi\n'
            f"cat <<'EOF'\n{events(THREAD, ANSWER, DONE)}\nEOF\n"
        )
        _, _, args = self.run_codex(script, thread_id="gone", model="gpt-6.2-sol", effort="high")
        # The resume attempt and the new thread both get them, before the prompt.
        self.assertEqual(args.count("gpt-6.2-sol"), 2)
        self.assertEqual(args.count('model_reasoning_effort="high"'), 2)
        self.assertLess(args.index("-m"), args.index("--"))

    def test_no_choice_keeps_the_codex_config(self):
        _, _, args = self.run_codex(f"cat <<'EOF'\n{events(THREAD, ANSWER, DONE)}\nEOF\n")
        self.assertNotIn("-m", args)
        self.assertFalse(any("model_reasoning_effort" in arg for arg in args))
        # Codex reads CLAUDE.md when a folder has no AGENTS.md.
        self.assertIn('project_doc_fallback_filenames=["CLAUDE.md"]', args)

    def test_model_args(self):
        self.assertEqual(codex.model_args(None, None), [])
        self.assertEqual(codex.model_args("gpt-6.2-sol", None), ["-m", "gpt-6.2-sol"])
        self.assertEqual(codex.model_args(None, "high"), ["-c", 'model_reasoning_effort="high"'])

    def test_lost_thread_starts_a_new_one(self):
        script = (
            'if [ "$2" = resume ]; then echo "no such thread" >&2; exit 1; fi\n'
            f"cat <<'EOF'\n{events(THREAD, ANSWER, DONE)}\nEOF\n"
        )
        result, calls, args = self.run_codex(script, thread_id="gone")
        self.assertEqual(result.text, "Two files.")
        self.assertEqual(calls["thread"], ["th-1"])
        self.assertEqual(args.count("exec"), 2)

    def test_failed_turn_is_an_error(self):
        failed = {"type": "turn.failed", "error": {"message": "usage limit reached"}}
        result, _, _ = self.run_codex(f"cat <<'EOF'\n{events(THREAD, failed)}\nEOF\n")
        self.assertTrue(result.is_error)
        self.assertEqual(result.errors, ["usage limit reached"])

    def test_turn_that_recovers_after_reconnecting_answers(self):
        retry = {"type": "error", "message": "Reconnecting... 1/5 (workspace routing discovery failed)"}
        result, _, _ = self.run_codex(f"cat <<'EOF'\n{events(THREAD, retry, ANSWER, DONE)}\nEOF\n")
        self.assertFalse(result.is_error)
        self.assertEqual(result.text, "Two files.")

    def test_failure_reports_once_without_the_retries(self):
        retry = {"type": "error", "message": "Reconnecting... 5/5 (workspace routing discovery failed)"}
        error = {"type": "error", "message": "workspace routing discovery failed"}
        failed = {"type": "turn.failed", "error": {"message": "workspace routing discovery failed"}}
        result, _, _ = self.run_codex(f"cat <<'EOF'\n{events(THREAD, retry, error, failed)}\nEOF\nexit 1\n")
        self.assertTrue(result.is_error)
        self.assertEqual(result.errors, ["workspace routing discovery failed"])

    def test_no_final_message_is_an_error(self):
        result, _, _ = self.run_codex(f"cat <<'EOF'\n{events(THREAD, COMMAND, DONE)}\nEOF\n")
        self.assertTrue(result.is_error)

    def test_stop_ends_codex_and_its_commands(self):
        marker = self.dir / "child-alive"
        script = (
            f"echo '{json.dumps(THREAD)}'\n"
            f"(sleep 3; touch {marker}) &\n"
            "sleep 30\n"
        )

        async def during(calls):
            while not calls["thread"]:
                await asyncio.sleep(0.05)
            await codex.stop(calls["procs"][0])

        started = time.monotonic()
        result, _, _ = self.run_codex(script, during=during)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(result.interrupted)
        time.sleep(3.5)
        self.assertFalse(marker.exists(), "a command that Codex started outlived the stop")


if __name__ == "__main__":
    unittest.main()
