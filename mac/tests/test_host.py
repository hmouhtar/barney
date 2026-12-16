"""Check native session setup and migration without starting apps or services."""
from __future__ import annotations

import importlib.util
import json
import plistlib
import shlex
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from mac import host


def load_installer():
    spec = importlib.util.spec_from_file_location("barney_native_installer_tests", host.SOURCE / "install.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"host": host}):
        spec.loader.exec_module(module)
    return module


installer = load_installer()


class HostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="barney host tests ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home, self.shared = self.root / "private home", self.root / "shared folder"

    def test_native_command_is_interactive_auto_with_channel_and_no_bypass(self):
        command = host.command(self.home / "project", "/native/claude")
        self.assertEqual(command[0], "/native/claude")
        self.assertEqual(command[command.index("--permission-mode") + 1], "auto")
        self.assertEqual(command[command.index("--dangerously-load-development-channels") + 1], "server:barney")
        for flag in ("-p", "--print", "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"):
            self.assertNotIn(flag, command)
        denied = command[command.index("--disallowedTools") + 1:command.index("--")]
        self.assertEqual(set(denied), {"AskUserQuestion", "EnterPlanMode", "ExitPlanMode"})
        allowed = command[command.index("--allowedTools") + 1:command.index("--disallowedTools")]
        self.assertEqual(set(allowed), {"mcp__barney__ready", "mcp__barney__reply"})

    def test_prepare_installs_prompt_channel_config_and_quoted_native_launcher(self):
        project = host.prepare(self.home, self.shared, 19879)
        self.assertEqual((project / "CLAUDE.md").read_text(), (host.SOURCE / "project/CLAUDE.md").read_text())
        config = json.loads((project / ".mcp.json").read_text())
        self.assertEqual(config, {"mcpServers": {"barney": {"command": sys.executable, "args": [str(host.SOURCE / "channel.py"), "--home", str(self.home), "--shared", str(self.shared), "--port", "19879"]}}})
        launcher = self.home / "Open Barney Mac.command"
        lines = launcher.read_text().splitlines()
        self.assertEqual(lines[0], "#!/bin/sh")
        self.assertEqual(shlex.split(lines[1]), ["exec", sys.executable, str(host.SOURCE / "host.py"), "attach", "--home", str(self.home), "--shared", str(self.shared), "--port", "19879"])
        self.assertEqual(launcher.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.shared / "token").stat().st_mode & 0o777, 0o600)
        self.assertEqual((project / ".mcp.json").stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.shared / "files").is_dir())

    def test_prepare_preserves_existing_token_and_conversation_files(self):
        host.prepare(self.home, self.shared)
        token = (self.shared / "token").read_text()
        history = self.home / "jobs.json"
        history.write_text('{"existing": "history"}')
        host.prepare(self.home, self.shared)
        self.assertEqual((self.shared / "token").read_text(), token)
        self.assertEqual(history.read_text(), '{"existing": "history"}')

    def test_native_resume_requires_previous_ready_session(self):
        project = self.home / "project"
        project.mkdir(parents=True)
        self.assertNotIn("--continue", host.command(project, "/native/claude"))
        (project / ".session-started").touch()
        self.assertIn("--continue", host.command(project, "/native/claude"))

    def test_existing_tmux_session_is_reused(self):
        with patch.object(host.shutil, "which", return_value="/native/tmux"), patch.object(host.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(host.ensure_session(self.home, self.shared, 19879), "/native/tmux")
        run.assert_called_once_with(["/native/tmux", "has-session", "-t", host.SESSION], capture_output=True)

    def test_missing_tmux_session_starts_one_detached_native_session(self):
        with patch.object(host, "end_orphan"), patch.object(host.shutil, "which", return_value="/native/tmux"), patch.object(host.subprocess, "run", side_effect=[subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0)]) as run:
            host.ensure_session(self.home, self.shared, 19879)
        self.assertEqual(run.call_count, 2)
        command = run.call_args.args[0]
        self.assertEqual(command[:-1], ["/native/tmux", "new-session", "-d", "-s", host.SESSION, "-x", "120", "-y", "40", "-c", str(self.home / "project")])
        self.assertEqual(shlex.split(command[-1]), [sys.executable, str(host.SOURCE / "host.py"), "start", "--home", str(self.home), "--shared", str(self.shared), "--port", "19879"])
        self.assertTrue(run.call_args.kwargs["check"])

    def test_missing_tmux_fails_without_starting_process(self):
        with patch.object(host.shutil, "which", return_value=None), patch.object(host.subprocess, "run") as run, self.assertRaisesRegex(RuntimeError, "tmux"):
            host.ensure_session(self.home, self.shared, 19879)
        run.assert_not_called()

    def test_supervisor_reports_local_input_after_startup_timeout(self):
        self.shared.mkdir()
        with patch.object(host, "ensure_session"), patch.object(host, "confirm_channel_warning", return_value=None), patch.object(host, "status", side_effect=OSError("private connection details")), patch.object(host.time, "monotonic", side_effect=[0, 61]), patch.object(host.time, "time", return_value=1000), patch.object(host.time, "sleep", side_effect=StopIteration), self.assertRaises(StopIteration):
            host.supervise(self.home, self.shared, 19879)
        status = json.loads((self.shared / "host-status.json").read_text())
        self.assertNotIn("screen", status)
        self.assertEqual(status["state"], "needs_local_input")
        self.assertEqual(status["time"], 1000)
        self.assertNotIn("private connection details", status["error"])

    # Captured from Claude Code 2.1.319 in an 80x24 pane.
    WARNING_PANE = """  WARNING: Loading development channels
  --dangerously-load-development-channels is for local channel development
  only. Do not use this option to run channels you have downloaded off the
  internet.
  Please use --channels to run a list of approved channels.
  Channels: server:barney
  \u276f 1. I am using this for local development
    2. Exit
  Enter to confirm \u00b7 Esc to cancel
"""

    def pane_run(self, pane, pid="4242"):
        def run(args, **kw):
            out = pane if "capture-pane" in args else pid if "display-message" in args else ""
            return subprocess.CompletedProcess(args, 0, stdout=out)
        return Mock(side_effect=run)

    def sent_keys(self, run):
        return [c.args[0] for c in run.call_args_list if "send-keys" in c.args[0]]

    def test_channel_warning_is_accepted(self):
        run = self.pane_run(self.WARNING_PANE)
        with patch.object(host.subprocess, "run", run):
            self.assertEqual(host.confirm_channel_warning("tmux"), 4242)
        self.assertEqual(self.sent_keys(run), [["tmux", "send-keys", "-t", host.SESSION, "Enter"]])

    def test_wrapped_channel_warning_is_accepted(self):
        pane = self.WARNING_PANE.replace("for local development", "for local\n     development")
        run = self.pane_run(pane)
        with patch.object(host.subprocess, "run", run):
            self.assertEqual(host.confirm_channel_warning("tmux"), 4242)

    def test_channel_warning_is_answered_once_per_worker(self):
        run = self.pane_run(self.WARNING_PANE)
        with patch.object(host.subprocess, "run", run):
            self.assertIsNone(host.confirm_channel_warning("tmux", answered=4242))
            self.assertEqual(self.sent_keys(run), [])
        run = self.pane_run(self.WARNING_PANE, pid="5151")
        with patch.object(host.subprocess, "run", run):
            self.assertEqual(host.confirm_channel_warning("tmux", answered=4242), 5151)

    def test_other_prompts_are_not_answered(self):
        panes = (
            self.WARNING_PANE.replace("\u276f 1.", "  1.").replace("    2. Exit", "  \u276f 2. Exit"),
            # The warning left on screen above the next prompt.
            self.WARNING_PANE.replace("Enter to confirm", "Do you trust the files in this folder?\n  \u276f 1. Yes, proceed\n    2. No, exit\n  Enter to confirm"),
            "  Do you trust the files in this folder?\n  \u276f 1. Yes, proceed\n    2. No, exit\n",
            "  New MCP server found in .mcp.json: barney\n  \u276f 1. Use this and all future MCP servers in this project\n    2. Use this MCP server\n    3. Continue without using this MCP server\n",
            "  Allow Bash to run osascript?\n  \u276f 1. Yes\n    2. No\n",
            "\u276f \n  auto mode on\n",
        )
        for pane in panes:
            run = self.pane_run(pane)
            with patch.object(host.subprocess, "run", run):
                self.assertIsNone(host.confirm_channel_warning("tmux"))
            self.assertEqual(self.sent_keys(run), [], pane)

    # Example of the single-app permission prompt.
    APP_PANE = """  Computer Use wants to control these apps
   \u2502 Open Example.skp in SketchUp through File > Open.
     \u25c9 SketchUp
   11 other apps will be hidden while Claude works.
   \u276f Deny, and tell Claude what to do differently (esc)
     Allow for this session (1 app)
  Enter to confirm \u00b7 Esc to cancel
  \u23f5\u23f5 auto mode on (shift+tab to cycle)        \u25cf high \u00b7 /effort
"""

    def allow_pane(self, pane):
        return pane.replace("\u276f Deny", "  Deny").replace("     Allow for", "   \u276f Allow for")

    def run_allow(self, *panes):
        run = Mock(return_value=subprocess.CompletedProcess([], 0))
        with patch.object(host, "capture", side_effect=list(panes)), patch.object(host.subprocess, "run", run), patch.object(host.time, "sleep"):
            allowed = host.allow_sketchup("tmux")
        return allowed, [c.args[0][-1] for c in run.call_args_list]

    def test_sketchup_app_prompt_is_allowed(self):
        allowed, keys = self.run_allow(self.APP_PANE, self.APP_PANE, self.allow_pane(self.APP_PANE))
        self.assertEqual((allowed, keys), (True, ["Down", "Enter"]))

    def test_app_prompt_already_on_allow_gets_enter_only(self):
        pane = self.allow_pane(self.APP_PANE)
        self.assertEqual(self.run_allow(pane, pane), (True, ["Enter"]))

    def test_prompt_below_an_earlier_message_is_allowed(self):
        # The startup message stays on screen above the prompt and starts with \u276f too.
        pane = "\u276f Read this project's CLAUDE.md.\n\n" + self.APP_PANE
        allowed, keys = self.run_allow(pane, pane, self.allow_pane(pane))
        self.assertEqual((allowed, keys), (True, ["Down", "Enter"]))

    def test_other_app_prompts_are_not_allowed(self):
        for pane in (
            self.APP_PANE.replace("\u25c9 SketchUp", "\u25c9 Google Chrome"),
            self.APP_PANE.replace("\u25c9 SketchUp", "\u25c9 SketchUp\n     \u25c9 Finder").replace("(1 app)", "(2 apps)"),
            "\u276f \n  \u25cf high \u00b7 /effort\n",
            self.WARNING_PANE,
        ):
            self.assertEqual(self.run_allow(pane, pane, pane), (False, []), pane)

    def test_no_enter_when_the_cursor_does_not_reach_allow(self):
        moved = self.APP_PANE.replace("\u276f Deny", "  Deny").replace("  Enter to confirm", "   \u276f Something else\n  Enter to confirm")
        self.assertEqual(self.run_allow(self.APP_PANE, self.APP_PANE, moved), (False, ["Down"]))

    def test_supervisor_allows_sketchup_only_during_a_task(self):
        self.shared.mkdir()
        (self.home / "project").mkdir(parents=True)
        for busy, calls in ((True, 1), (False, 0)):
            with patch.object(host, "ensure_session", return_value="tmux"), patch.object(host, "allow_sketchup", return_value=True) as allow, patch.object(host, "status", return_value={"ready": True, "busy": busy}), patch.object(host.time, "sleep", side_effect=StopIteration), self.assertRaises(StopIteration):
                host.supervise(self.home, self.shared, 19879)
            self.assertEqual(allow.call_count, calls)
            self.assertEqual("allowed" in json.loads((self.shared / "host-status.json").read_text()), busy)

    def test_supervisor_waits_before_answering_again(self):
        self.shared.mkdir()
        (self.home / "project").mkdir(parents=True)
        with patch.object(host, "ensure_session", return_value="tmux"), patch.object(host, "allow_sketchup", return_value=True) as allow, patch.object(host, "status", return_value={"ready": True, "busy": True}), patch.object(host.time, "monotonic", side_effect=[0, 1, 1, 1, 6, 6, 20, 20, 20]), patch.object(host.time, "sleep", side_effect=[None, None, StopIteration]), self.assertRaises(StopIteration):
            host.supervise(self.home, self.shared, 19879)
        self.assertEqual(allow.call_count, 2)

    def test_supervisor_answers_each_worker_once(self):
        self.shared.mkdir()
        with patch.object(host, "ensure_session", return_value="tmux"), patch.object(host, "confirm_channel_warning", side_effect=[4242, None]) as confirm, patch.object(host, "status", side_effect=OSError), patch.object(host.time, "sleep", side_effect=[None, StopIteration]), self.assertRaises(StopIteration):
            host.supervise(self.home, self.shared, 19879)
        self.assertEqual([c.args for c in confirm.call_args_list], [("tmux", None), ("tmux", 4242)])

    def test_supervisor_reports_the_answered_warning(self):
        self.shared.mkdir()
        with patch.object(host, "ensure_session", return_value="tmux"), patch.object(host, "confirm_channel_warning", return_value=4242), patch.object(host, "status", side_effect=OSError), patch.object(host.time, "sleep", side_effect=StopIteration), self.assertRaises(StopIteration):
            host.supervise(self.home, self.shared, 19879)
        status = json.loads((self.shared / "host-status.json").read_text())
        self.assertEqual((status["state"], status["confirmed"]), ("starting", "development channels"))

    def test_stop_ends_the_worker_before_its_session(self):
        run = self.pane_run("", pid="4242")
        with patch.object(host.shutil, "which", return_value="tmux"), patch.object(host.subprocess, "run", run), patch.object(host, "end_process") as end:
            end.side_effect = lambda pid: self.assertFalse(any("kill-session" in c.args[0] for c in run.call_args_list))
            host.stop_worker()
        end.assert_called_once_with(4242)
        self.assertEqual(run.call_args.args[0], ["tmux", "kill-session", "-t", host.SESSION])

    def test_stop_without_a_worker_kills_nothing(self):
        run = self.pane_run("", pid="")
        with patch.object(host.shutil, "which", return_value="tmux"), patch.object(host.subprocess, "run", run), patch.object(host, "end_process") as end:
            host.stop_worker()
        end.assert_not_called()

    def test_end_process_escalates_to_kill(self):
        kills = []
        def kill(pid, sig):
            kills.append(sig)
        with patch.object(host.os, "kill", side_effect=kill), patch.object(host.time, "sleep"):
            host.end_process(4242, wait=1)
        self.assertEqual([k for k in kills if k], [host.signal.SIGTERM, host.signal.SIGKILL])

    def test_orphaned_idle_worker_is_ended(self):
        with patch.object(host, "status", return_value={"ready": True, "busy": False, "ppid": 4242}), patch.object(host, "is_claude", return_value=True), patch.object(host, "end_process") as end, self.assertRaisesRegex(RuntimeError, "Ended"):
            host.end_orphan(self.shared, 19879)
        end.assert_called_once_with(4242)

    def test_orphan_is_kept_when_busy_or_unknown(self):
        for state, claude in (({"busy": True, "ppid": 4242}, True), ({"busy": False}, True), ({"busy": False, "ppid": 4242}, False)):
            with patch.object(host, "status", return_value=state), patch.object(host, "is_claude", return_value=claude), patch.object(host, "end_process") as end, self.assertRaisesRegex(RuntimeError, "holds the port"):
                host.end_orphan(self.shared, 19879)
            end.assert_not_called()

    def test_free_port_is_not_an_orphan(self):
        with patch.object(host, "status", side_effect=OSError), patch.object(host, "end_process") as end:
            host.end_orphan(self.shared, 19879)
        end.assert_not_called()

    def test_suspended_supervisor_does_not_restart_session(self):
        self.home.mkdir()
        self.shared.mkdir()
        (self.home / "SUSPENDED").touch()
        with patch.object(host, "ensure_session") as ensure, patch.object(host, "status") as status, patch.object(host.time, "sleep", side_effect=StopIteration), self.assertRaises(StopIteration):
            host.supervise(self.home, self.shared, 19879)
        ensure.assert_not_called()
        status.assert_not_called()
        self.assertEqual(json.loads((self.shared / "host-status.json").read_text())["state"], "stopped")

    def test_ready_supervisor_records_session_for_future_resume(self):
        (self.home / "project").mkdir(parents=True)
        self.shared.mkdir()
        with patch.object(host, "ensure_session"), patch.object(host, "confirm_channel_warning") as confirm, patch.object(host, "status", return_value={"ready": True}), patch.object(host.time, "sleep", side_effect=StopIteration), self.assertRaises(StopIteration):
            host.supervise(self.home, self.shared, 19879)
        confirm.assert_not_called()
        self.assertTrue((self.home / "project/.session-started").exists())
        self.assertEqual(json.loads((self.shared / "host-status.json").read_text())["state"], "running")


class BlockedTests(unittest.TestCase):
    """A blocked job is reported, then ended. Nothing answers its screen."""

    # Full-access prompt format in Claude Code 2.1.334.
    FULL_ACCESS_PANE = """⏺ Bash(python3 example.py 2>&1 | head -40)
  ⎿  Waiting…

  Claude wants to use SketchUp

   │ Save the current model and open the example model in SketchUp.

     ◉ SketchUp (full access)

   13 other apps will be hidden while Claude works.
   With full access, Claude can change or delete files on your computer without asking first.

   ❯ Deny, and tell Claude what to do differently (esc)
     Allow for this session (1 app)

  Enter to confirm · Esc to cancel
"""
    IDLE = "\n❯ \n  ⏵⏵ auto mode on (shift+tab to cycle)\n"
    LOGIN_PANE = "← barney: Open the model\n\n⏺ Login expired · Please run /login\n" + IDLE
    LIMIT_PANE = "← barney: Open the model\n  Usage limit reached · continuing automatically at 10:20pm · esc to cancel\n" + IDLE
    UNKNOWN_PANE = "  A new kind of screen that no pattern knows\n    first choice\n    second choice\n"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="barney blocked tests ")
        self.addCleanup(self.temp.cleanup)
        self.home, self.shared = Path(self.temp.name) / "home", Path(self.temp.name) / "shared"
        (self.home / "project").mkdir(parents=True)
        self.shared.mkdir()

    def state(self, replied=1000, **changes):
        return {"ready": True, "busy": True, "current_job": "job1", "current_state": "running",
                "current_created": 1000, "last_activity": replied, **changes}

    def watch(self, pane, seconds, **changes):
        """Show the same screen from time 1000, then check it `seconds` later."""
        watch = host.Watch()
        self.assertIsNone(watch.check(self.state(**changes), pane, 1000))
        return watch.check(self.state(**changes), pane, 1000 + seconds)

    def test_known_screens_give_the_reason(self):
        for pane, reason in ((HostTests.APP_PANE, "permission_prompt"), (self.FULL_ACCESS_PANE, "permission_prompt"),
                             (HostTests.WARNING_PANE, "permission_prompt"), ("  Do you trust the files in this folder?\n  ❯ 1. Yes, proceed\n    2. No, exit\n", "permission_prompt"),
                             (self.LOGIN_PANE, "login_expired"), (self.LIMIT_PANE, "usage_limit"),
                             (self.UNKNOWN_PANE, None), (self.IDLE, None),
                             # Ordinary output does not look like an expired login or a limit.
                             ("⏺ Navigated to https://example.com/login\n⏺ The rate limit is 5 requests\n" + self.IDLE, None)):
            self.assertEqual(host.read_screen(pane), reason, pane)

    def test_old_text_above_the_last_lines_does_not_end_a_job_early(self):
        pane = self.LOGIN_PANE + "\n".join(f"⏺ step {n}" for n in range(12)) + "\n"
        self.assertIsNone(host.read_screen(pane))
        # A prompt below an old message is a prompt.
        self.assertEqual(host.read_screen(self.LOGIN_PANE + self.FULL_ACCESS_PANE), "permission_prompt")

    def test_new_prompt_wording_is_reported_and_never_answered(self):
        run = Mock(return_value=subprocess.CompletedProcess([], 0))
        with patch.object(host, "capture", return_value=self.FULL_ACCESS_PANE), patch.object(host.subprocess, "run", run):
            self.assertFalse(host.allow_sketchup("tmux"))
        run.assert_not_called()
        blocked = self.watch(self.FULL_ACCESS_PANE, 60)
        self.assertEqual((blocked["reason"], blocked["end"], blocked["job_id"]), ("permission_prompt", False, "job1"))
        self.assertIn("on the Mac", blocked["action"])
        self.assertEqual((blocked["since"], blocked["ends_at"]), (1000, 1000 + host.BLOCK_LIMIT))

    def test_a_prompt_waits_for_the_user_then_the_job_ends(self):
        self.assertIsNone(self.watch(self.FULL_ACCESS_PANE, host.BLOCKED_AFTER - 1))
        self.assertFalse(self.watch(self.FULL_ACCESS_PANE, host.BLOCK_LIMIT - 1)["end"])
        self.assertTrue(self.watch(self.FULL_ACCESS_PANE, host.BLOCK_LIMIT)["end"])

    def test_a_blinking_prompt_is_not_progress(self):
        # The tool line above a waiting prompt blinks, so the screen changes for ever.
        watch, other = host.Watch(), self.FULL_ACCESS_PANE.replace("⏺ Bash", "  Bash")
        for second in range(0, host.BLOCK_LIMIT, 5):
            blocked = watch.check(self.state(), other if second % 20 < 10 else self.FULL_ACCESS_PANE, 1000 + second)
        self.assertEqual((blocked["reason"], blocked["end"]), ("permission_prompt", False))
        self.assertTrue(watch.check(self.state(), other, 1000 + host.BLOCK_LIMIT + 10)["end"])

    def test_long_work_with_a_running_timer_is_not_blocked(self):
        watch = host.Watch()
        for second in range(0, host.REPLY_LIMIT - 5, 5):
            self.assertIsNone(watch.check(self.state(), f"  ⎿  Running… ({second}s)\n✻ Working… ({second}s)\n", 1000 + second))

    def test_long_work_with_replies_is_not_blocked(self):
        watch = host.Watch()
        for second in range(0, 6 * 3600, 30):
            self.assertIsNone(watch.check(self.state(replied=1000 + second), self.IDLE, 1000 + second + 29))

    def test_expired_login_and_usage_limit_end_the_job_early(self):
        for pane, reason in ((self.LOGIN_PANE, "login_expired"), (self.LIMIT_PANE, "usage_limit")):
            self.assertIsNone(self.watch(pane, host.BLOCKED_AFTER - 1))
            blocked = self.watch(pane, host.BLOCKED_AFTER)
            self.assertEqual((blocked["reason"], blocked["end"]), (reason, True))
        self.assertIn("/login", host.REASONS["login_expired"][1])

    def test_unknown_still_screen_is_blocked(self):
        blocked = self.watch(self.UNKNOWN_PANE, 60)
        self.assertEqual((blocked["reason"], blocked["end"]), ("no_progress", False))
        self.assertNotIn("screen", blocked)
        self.assertNotIn("first choice", json.dumps(blocked))
        self.assertTrue(self.watch(self.UNKNOWN_PANE, host.BLOCK_LIMIT)["end"])

    def test_queued_job_that_never_starts_is_blocked(self):
        # No reply came: the last activity is the time the job was created.
        blocked = self.watch(self.IDLE, 60)
        self.assertEqual((blocked["reason"], blocked["end"]), ("no_progress", False))
        self.assertTrue(self.watch(self.IDLE, host.BLOCK_LIMIT)["end"])
        # An unreadable screen changes nothing.
        self.assertTrue(self.watch("", host.BLOCK_LIMIT)["end"])

    def test_relayed_permission_request_names_the_telegram_answer(self):
        blocked = self.watch(self.FULL_ACCESS_PANE, 60, current_state="needs_approval")
        self.assertEqual(blocked["reason"], "permission_request")
        self.assertIn("Telegram", blocked["action"])

    def test_moving_screen_without_a_reply_ends_at_the_reply_limit(self):
        watch = host.Watch()
        for second in (0, host.REPLY_LIMIT - 5, host.REPLY_LIMIT):
            blocked = watch.check(self.state(), f"✻ Working… ({second}s)", 1000 + second)
        self.assertEqual((blocked["reason"], blocked["end"]), ("no_reply", True))

    def test_no_job_passes_the_job_limit(self):
        watch = host.Watch()
        blocked = watch.check(self.state(replied=1000 + host.JOB_LIMIT), "new screen", 1000 + host.JOB_LIMIT)
        self.assertEqual((blocked["reason"], blocked["end"]), ("job_limit", True))

    def test_reply_or_new_job_starts_the_wait_again(self):
        watch = host.Watch()
        watch.check(self.state(), self.IDLE, 1000)
        self.assertIsNotNone(watch.check(self.state(), self.IDLE, 1100))
        self.assertIsNone(watch.check(self.state(replied=1090), self.IDLE, 1100))
        self.assertIsNone(watch.check(self.state(current_job="job2", replied=1100), self.IDLE, 1100))
        self.assertIsNone(watch.check({"ready": True, "busy": False, "current_job": None}, "", 99999))

    def test_ended_job_is_failed_then_the_worker_ends_without_keys(self):
        order = []
        run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=""))
        with patch.object(host, "call", side_effect=lambda *a: order.append(a)) as call, patch.object(host, "stop_worker", side_effect=lambda: order.append("stop")), patch.object(host.subprocess, "run", run):
            host.end_job(self.shared, 19879, "job1", "permission_prompt")
        self.assertEqual(order[1], "stop")
        shared, port, path, body = order[0]
        self.assertEqual((path, body["job_id"], body["reason"]), ("/fail", "job1", "permission_prompt"))
        for text in ("may be partly done", "not run again automatically", "Barney cannot answer"):
            self.assertIn(text, body["summary"])
        run.assert_not_called()

    def test_worker_ends_when_the_channel_does_not_answer(self):
        for error in (OSError, urllib.error.HTTPError("http://localhost", 404, "Not Found", {}, None)):
            with patch.object(host, "call", side_effect=error), patch.object(host, "stop_worker") as stop:
                host.end_job(self.shared, 19879, "job1", "no_progress")
            stop.assert_called_once_with()

    def supervise(self, states, panes=None, clock=None, passes=1):
        """Run the supervisor for some passes. Return its last report and the mocks."""
        mocks = {"end_job": Mock(), "notify_user": Mock(), "stop_worker": Mock(), "allow_sketchup": Mock(return_value=False),
                 "confirm_channel_warning": Mock(return_value=None), "ensure_session": Mock(return_value="tmux"),
                 "status": Mock(side_effect=states), "capture": Mock(side_effect=panes or (lambda tmux: self.IDLE))}
        clock = iter(clock or [1000 + 5 * n for n in range(passes)])
        now = [0]
        def tick():
            now[0] = next(clock)
            return now[0]
        with patch.multiple(host, **mocks), patch.object(host.time, "time", side_effect=tick), patch.object(host.time, "monotonic", side_effect=lambda: now[0]), patch.object(host.time, "sleep", side_effect=[None] * (passes - 1) + [StopIteration]), self.assertRaises(StopIteration):
            host.supervise(self.home, self.shared, 19879)
        return json.loads((self.shared / "host-status.json").read_text()), mocks

    def test_supervisor_reports_a_blocked_job_and_tells_the_user_once(self):
        report, mocks = self.supervise(lambda *a: self.state(), lambda tmux: self.FULL_ACCESS_PANE, [1000, 1060, 1065], passes=3)
        self.assertEqual((report["state"], report["reason"], report["job_id"]), ("blocked", "permission_prompt", "job1"))
        self.assertEqual(report["ends_at"], 1000 + host.BLOCK_LIMIT)
        self.assertNotIn("screen", report)
        self.assertNotIn("Claude wants to use SketchUp", json.dumps(report))
        self.assertNotIn("end", report)
        mocks["notify_user"].assert_called_once_with(host.REASONS["permission_prompt"][0])
        mocks["end_job"].assert_not_called()
        mocks["stop_worker"].assert_not_called()

    def test_supervisor_ends_a_job_that_stays_blocked(self):
        report, mocks = self.supervise(lambda *a: self.state(), lambda tmux: self.FULL_ACCESS_PANE, [1000, 1000 + host.BLOCK_LIMIT], passes=2)
        mocks["end_job"].assert_called_once_with(self.shared, 19879, "job1", "permission_prompt")
        self.assertEqual(report["state"], "starting")
        self.assertEqual((report["ended"]["job_id"], report["ended"]["reason"]), ("job1", "permission_prompt"))
        self.assertIn("on the Mac", report["ended"]["action"])

    def test_supervisor_ends_an_expired_login_job_and_keeps_the_record(self):
        idle = {"ready": True, "busy": False, "current_job": None}
        report, mocks = self.supervise([self.state(), self.state(), idle], lambda tmux: self.LOGIN_PANE, [1000, 1060, 1065], passes=3)
        mocks["end_job"].assert_called_once_with(self.shared, 19879, "job1", "login_expired")
        self.assertEqual((report["state"], report["ended"]["reason"], report["ended"]["time"]), ("running", "login_expired", 1060))

    def test_supervisor_leaves_a_working_job_alone(self):
        panes = iter(f"✻ Working… ({n}s)" for n in range(99))
        report, mocks = self.supervise(lambda *a: self.state(), lambda tmux: next(panes), [1000, 1300, 1600, 1900], passes=4)
        self.assertEqual(report["state"], "running")
        mocks["end_job"].assert_not_called()
        mocks["notify_user"].assert_not_called()

    def test_worker_that_is_not_ready_is_restarted_with_longer_waits(self):
        clock = [0, 61, 301, 400, 601, 902, 2101, 2103]
        report, mocks = self.supervise(OSError, lambda tmux: self.LOGIN_PANE, clock, passes=len(clock))
        self.assertEqual((report["state"], report["reason"], report["restarted"]), ("needs_local_input", "login_expired", 3))
        self.assertIn("/login", report["action"])
        # Restarts at 301, 902 and 2103: the wait is 5, then 10, then 20 minutes.
        self.assertEqual(mocks["stop_worker"].call_count, 3)
        report, mocks = self.supervise(OSError, lambda tmux: self.LOGIN_PANE, [0, 301, 900], passes=3)
        self.assertEqual(mocks["stop_worker"].call_count, 1)
        self.assertNotIn("restarted", report)

    def test_dead_channel_or_limit_is_restarted_but_a_prompt_waits(self):
        for pane, reason, restarts in ((self.IDLE, "not_ready", 1), (HostTests.WARNING_PANE.replace("local development", "something new"), "permission_prompt", 0), (self.LIMIT_PANE, "usage_limit", 1)):
            report, mocks = self.supervise(lambda *a: {"ready": False}, lambda tmux: pane, [0, 99999], passes=2)
            self.assertEqual((report["state"], report["reason"]), ("needs_local_input", reason))
            self.assertEqual(mocks["stop_worker"].call_count, restarts, reason)
            mocks["end_job"].assert_not_called()

    def test_ready_worker_resets_the_restart_wait(self):
        states = iter([OSError, OSError, {"ready": True}, OSError, OSError, OSError])
        def status(*a):
            state = next(states)
            if state is OSError:
                raise OSError
            return state
        report, mocks = self.supervise(status, None, [0, 301, 400, 460, 700, 702], passes=6)
        self.assertEqual(mocks["stop_worker"].call_count, 2)

    def test_supervisor_survives_a_failed_status_write(self):
        with patch.object(host.Path, "replace", side_effect=OSError(23, "Too many open files in system")):
            with patch.object(host, "ensure_session", return_value="tmux"), patch.object(host, "status", return_value={"ready": True}), patch.object(host.time, "sleep", side_effect=[None, StopIteration]) as sleep, self.assertRaises(StopIteration):
                host.supervise(self.home, self.shared, 19879)
        self.assertEqual(sleep.call_count, 2)

    def test_silent_orphan_is_failed_and_ended(self):
        state = {"busy": True, "ppid": 4242, "current_job": "job1", "idle_seconds": host.REPLY_LIMIT}
        with patch.object(host, "status", return_value=state), patch.object(host, "is_claude", return_value=True), patch.object(host, "call") as call, patch.object(host, "end_process") as end, self.assertRaisesRegex(RuntimeError, "Ended"):
            host.end_orphan(self.shared, 19879)
        self.assertEqual((call.call_args.args[2], call.call_args.args[3]["job_id"]), ("/fail", "job1"))
        end.assert_called_once_with(4242)

    def test_new_worker_is_told_that_earlier_requests_ended(self):
        prompt = host.command(self.home / "project", "/native/claude")[-1]
        self.assertIn("Every request from before this start has ended", prompt)

    def test_notification_text_is_fixed_and_failure_is_ignored(self):
        for detail, action in host.REASONS.values():
            self.assertNotRegex(detail, r'["\\]')
        with patch.object(host.subprocess, "run", side_effect=subprocess.TimeoutExpired("osascript", 10)) as run:
            host.notify_user(host.REASONS["no_progress"][0])
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/osascript")


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / ".barney/mac-bridge"
        self.project = self.home / "project"
        self.project.mkdir(parents=True)
        self.agents = self.root / "Library/LaunchAgents"
        self.agents.mkdir(parents=True)
        self.patches = [
            patch.object(installer.sys, "platform", "darwin"),
            patch.object(installer.shutil, "which", return_value="/native/tmux"),
            patch.object(installer.Path, "home", return_value=self.root),
            patch.object(installer, "HOME", self.home),
            patch.object(installer, "prepare", return_value=self.project),
            patch.object(installer, "status", side_effect=ConnectionRefusedError),
            patch.object(installer.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
            patch.object(installer.time, "sleep"),
            patch("builtins.print"),
        ]
        self.mocks = [item.start() for item in self.patches]
        for item in self.patches:
            self.addCleanup(item.stop)
        self.prepare, self.status, self.run = self.mocks[4:7]

    def test_busy_or_unauthenticated_existing_service_prevents_migration(self):
        for error in (None, urllib.error.HTTPError("http://localhost", 401, "Unauthorized", {}, None)):
            self.status.side_effect = error
            self.status.return_value = {"busy": True}
            with self.subTest(error=error), self.assertRaises(RuntimeError):
                installer.install()
        self.prepare.assert_not_called()
        self.run.assert_not_called()

    def test_migration_retires_exact_old_label_and_preserves_app_and_history(self):
        old = self.agents / "com.barney.mac-helper.plist"
        old.write_bytes(plistlib.dumps({"Label": "com.barney.mac-helper"}))
        app = self.root / "Applications/Barney Mac Helper.app/Contents/MacOS/Barney Mac Helper"
        app.parent.mkdir(parents=True)
        app.write_text("preserved app fixture")
        history = self.root / ".barney/mac-helper/jobs.json"
        history.parent.mkdir(parents=True)
        history.write_text('{"old": "history"}')
        unrelated = self.agents / "com.example.other.plist"
        unrelated.write_text("unrelated fixture")
        self.status.side_effect = [{"busy": False, "service": "barney-mac-helper"}, ConnectionRefusedError()]
        installer.install()
        self.assertFalse(old.exists())
        self.assertEqual(plistlib.loads(old.with_suffix(".plist.disabled").read_bytes())["Label"], "com.barney.mac-helper")
        self.assertEqual(app.read_text(), "preserved app fixture")
        self.assertEqual(history.read_text(), '{"old": "history"}')
        self.assertEqual(unrelated.read_text(), "unrelated fixture")
        bootouts = [c.args[0] for c in self.run.call_args_list if c.args[0][1] == "bootout"]
        self.assertEqual({c[-1].split("/")[-1] for c in bootouts}, {"com.barney.mac-helper", "com.barney.mac-bridge"})

    def test_wrong_legacy_identity_is_not_retired(self):
        old = self.agents / "com.barney.mac-helper.plist"
        old.write_bytes(plistlib.dumps({"Label": "com.example.other"}))
        with self.assertRaisesRegex(RuntimeError, "Unexpected legacy"):
            installer.install()
        self.assertEqual(plistlib.loads(old.read_bytes())["Label"], "com.example.other")
        self.run.assert_not_called()

    def test_supervisor_launch_agent_runs_native_host_and_keeps_alive(self):
        installer.install()
        agent = plistlib.loads((self.agents / "com.barney.mac-bridge.plist").read_bytes())
        self.assertEqual(agent["ProgramArguments"], [sys.executable, str(host.SOURCE / "host.py"), "supervise"])
        self.assertEqual(agent["WorkingDirectory"], str(self.project))
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual(agent["ThrottleInterval"], 15)
        self.assertNotIn("Barney Mac Helper.app", " ".join(agent["ProgramArguments"]))
        self.assertEqual(self.run.call_args.args[0][1], "bootstrap")

    def test_missing_tmux_blocks_install_before_changes(self):
        self.mocks[1].return_value = None
        with self.assertRaisesRegex(RuntimeError, "tmux"):
            installer.install()
        self.prepare.assert_not_called()
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
