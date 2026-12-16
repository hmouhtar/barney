"""Check message routing and native permission relay without a model or desktop."""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from mac.channel import Channel, ChannelError, dispatch, make_server

TOKEN = "test-channel-token-not-a-secret"


class ChannelFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.shared = self.root / "shared"
        (self.shared / "files").mkdir(parents=True)
        (self.shared / "token").write_text(TOKEN)
        self.emit = Mock()
        self.channel = Channel(self.root / "home", self.shared, TOKEN, self.emit)
        self.channel.ready = True

    def request(self, **changes):
        return self.channel.request({"task": "Inspect the requested design", "topic": "DemoStudio", "request_id": "req1", **changes})

    def permission_prompt(self, jid):
        params = {"request_id": "abcde", "tool_name": "Bash", "description": "Write a file", "input_preview": '{"command":"example"}'}
        dispatch(self.channel, {"jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request", "params": params})
        return self.channel.get_job(jid)


class ChannelTests(ChannelFixture, unittest.TestCase):
    def test_request_routes_exact_task_and_topic_once(self):
        job = self.request()
        notice = self.emit.call_args.args[0]
        self.assertEqual(notice["method"], "notifications/claude/channel")
        self.assertEqual(notice["params"], {"content": job["task"], "meta": {"job_id": job["job_id"], "topic": "DemoStudio"}})
        self.assertEqual(self.request()["job_id"], job["job_id"])
        self.emit.assert_called_once()
        with self.assertRaisesRegex(ChannelError, "different request"):
            self.request(task="Different task")
        with self.assertRaisesRegex(ChannelError, "busy"):
            self.request(request_id="req2")

    def test_not_ready_or_paused_never_delivers(self):
        self.channel.ready = False
        with self.assertRaisesRegex(ChannelError, "acknowledged"):
            self.request()
        self.channel.ready = True
        self.channel.pause.touch()
        with self.assertRaisesRegex(ChannelError, "paused"):
            self.request()
        self.emit.assert_not_called()

    def test_missing_progress_reports_stall_without_replaying_or_ending_work(self):
        with patch("mac.channel.time.time", return_value=1000):
            job = self.request()
        with patch("mac.channel.time.time", return_value=1599):
            self.assertFalse(self.channel.get_job(job["job_id"])["stalled"])
        saved = self.channel.path.read_bytes()
        with patch("mac.channel.time.time", return_value=1600):
            result = self.channel.get_job(job["job_id"])
            self.assertTrue(result["stalled"])
            self.assertEqual(result["last_activity"], 1000)
            self.assertIn("Do not submit the task again", result["stalled_reason"])
            self.assertEqual(result["state"], "running")
            self.assertEqual(self.channel.status()["stalled"], True)
            self.assertEqual(self.channel.active, job["job_id"])
            self.assertEqual(self.channel.path.read_bytes(), saved)
            self.emit.assert_called_once()
        with patch("mac.channel.time.time", return_value=1601):
            self.channel.reply({"job_id": job["job_id"], "state": "running", "summary": "The tool is still running."})
            self.assertFalse(self.channel.status()["stalled"])
            self.assertEqual(self.channel.status()["last_activity"], 1601)

    def test_finished_or_explicit_permission_wait_is_not_a_silent_stall(self):
        with patch("mac.channel.time.time", return_value=1000):
            job = self.request()
            self.permission_prompt(job["job_id"])
        with patch("mac.channel.time.time", return_value=2000):
            self.assertFalse(self.channel.get_job(job["job_id"])["stalled"])
            self.assertEqual(self.channel.get_job(job["job_id"])["state"], "needs_approval")
            self.channel.reply({"job_id": job["job_id"], "state": "completed", "summary": "Finished after local approval."})
        with patch("mac.channel.time.time", return_value=3000):
            self.assertFalse(self.channel.get_job(job["job_id"])["stalled"])
            self.assertFalse(self.channel.status()["stalled"])
            self.assertEqual(self.channel.status()["last_activity"], 2000)

    def test_ready_tool_and_capability_contract(self):
        self.channel.ready = False
        init = dispatch(self.channel, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})["result"]
        self.assertEqual(init["capabilities"]["experimental"], {"claude/channel": {}, "claude/channel/permission": {}})
        result = dispatch(self.channel, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ready"}})
        self.assertNotIn("isError", result["result"])
        self.assertTrue(self.channel.ready)
        self.assertIn("export_directory", result["result"]["content"][0]["text"])

    def test_reply_progress_and_result_preserve_identity(self):
        job = self.request()
        self.channel.reply({"job_id": job["job_id"], "state": "running", "summary": "Checking the model"})
        self.assertEqual(self.channel.active, job["job_id"])
        self.channel.reply({"job_id": job["job_id"], "state": "completed", "summary": "Finished"})
        result = self.channel.get_job(job["job_id"])
        self.assertEqual(result["task"], job["task"])
        self.assertEqual(result["topic"], "DemoStudio")
        self.assertEqual(result["summary"], "Finished")
        self.assertIsNone(self.channel.active)
        with self.assertRaisesRegex(ChannelError, "active"):
            self.channel.reply({"job_id": job["job_id"], "state": "completed", "summary": "Duplicate"})

    def test_blocked_security_reply_ends_request(self):
        job = self.request()
        self.channel.reply({"job_id": job["job_id"], "state": "needs_approval", "summary": "Confirm overwriting this file"})
        self.assertIsNone(self.channel.active)
        self.assertEqual(self.channel.get_job(job["job_id"])["state"], "needs_approval")

    def test_permission_is_bound_to_active_request_and_one_shot(self):
        job = self.request()
        pending = self.permission_prompt(job["job_id"])
        self.assertEqual(pending["state"], "needs_approval")
        self.assertEqual(pending["permission"]["permission_id"], "abcde")
        self.assertEqual(self.channel.active, job["job_id"])
        with self.assertRaises(ChannelError):
            self.channel.permission({"job_id": "other", "permission_id": "abcde", "decision": "allow"})
        with self.assertRaises(ChannelError):
            self.channel.permission({"job_id": job["job_id"], "permission_id": "wrong", "decision": "allow"})
        answer = {"job_id": job["job_id"], "permission_id": "abcde", "decision": "deny"}
        result = self.channel.permission(answer)
        self.assertEqual(result["state"], "running")
        self.assertNotIn("permission", result)
        self.assertEqual(self.emit.call_args.args[0]["params"], {"request_id": "abcde", "behavior": "deny"})
        with self.assertRaises(ChannelError):
            self.channel.permission(answer)
        self.permission_prompt(job["job_id"])
        self.assertNotIn("permission", self.channel.get_job(job["job_id"]))

    def test_native_reply_closes_stale_permission_without_allowing_it(self):
        job = self.request()
        self.permission_prompt(job["job_id"])
        self.emit.reset_mock()
        self.channel.reply({"job_id": job["job_id"], "state": "completed", "summary": "The owner approved locally; work is complete."})
        self.assertEqual(self.emit.call_args.args[0]["params"], {"request_id": "abcde", "behavior": "deny"})
        self.assertEqual(self.channel.get_job(job["job_id"])["state"], "completed")
        self.assertNotIn("permission", self.channel.get_job(job["job_id"]))
        self.assertIsNone(self.channel.active)
        with self.assertRaises(ChannelError):
            self.channel.permission({"job_id": job["job_id"], "permission_id": "abcde", "decision": "allow"})

    def test_restart_fails_unfinished_and_pending_requests_without_replay(self):
        job = self.request()
        self.channel.reply({"job_id": job["job_id"], "state": "running", "summary": "Opened the model."})
        self.permission_prompt(job["job_id"])
        self.emit.reset_mock()
        resumed = Channel(self.channel.home, self.shared, TOKEN, self.emit)
        saved = resumed.get_job(job["job_id"])
        self.assertEqual((saved["state"], saved["reason"]), ("failed", "session_ended"))
        self.assertIn("may be partly done", saved["summary"])
        self.assertIn("not run again automatically", saved["summary"])
        self.assertNotIn("permission", saved)
        self.assertFalse(resumed.ready)
        self.assertIsNone(resumed.active)
        # The same request ID returns the failed job. Nothing is delivered again.
        resumed.ready = True
        self.assertEqual(resumed.request({"task": job["task"], "topic": job["topic"], "request_id": "req1"})["state"], "failed")
        self.emit.assert_not_called()

    def supervisor_report(self, **report):
        (self.shared / "host-status.json").write_text(json.dumps({"time": 1000, "state": "blocked", "reason": "permission_prompt",
            "detail": "Claude Code waits at a prompt on the Mac screen.", "action": "Answer it on the Mac.", "screen": "Claude wants to use SketchUp",
            "since": 940, "ends_at": 2740, "internal": "not shown in a job", **report}))

    def test_supervisor_ends_the_active_job_and_frees_the_queue(self):
        job = self.request()
        self.channel.reply({"job_id": job["job_id"], "state": "running", "summary": "Opened the model."})
        self.permission_prompt(job["job_id"])
        self.emit.reset_mock()
        with self.assertRaisesRegex(ChannelError, "active job"):
            self.channel.fail({"job_id": "other", "reason": "no_progress", "summary": "Ended."})
        with self.assertRaises(ChannelError):
            self.channel.fail({"job_id": job["job_id"], "reason": "no progress!", "summary": "Ended."})
        self.assertEqual(self.channel.active, job["job_id"])
        result = self.channel.fail({"job_id": job["job_id"], "reason": "permission_prompt", "summary": "Ended by the supervisor. The task may be partly done."})
        self.assertEqual(result["state"], "failed")
        saved = json.loads(self.channel.path.read_text())[job["job_id"]]
        self.assertEqual((saved["state"], saved["reason"], saved["last_summary"]), ("failed", "permission_prompt", "Native Claude Code needs permission for this tool call."))
        self.assertIn("may be partly done", saved["summary"])
        self.assertNotIn("permission", saved)
        # The pending permission is denied, never allowed.
        self.assertEqual([c.args[0]["params"]["behavior"] for c in self.emit.call_args_list], ["deny"])
        # The worker ends next: nothing is delivered until a new worker is ready.
        self.assertIsNone(self.channel.active)
        with self.assertRaisesRegex(ChannelError, "acknowledged"):
            self.request(request_id="req2")
        self.assertEqual(self.request()["state"], "failed")
        with self.assertRaisesRegex(ChannelError, "has ended, stop its work"):
            self.channel.reply({"job_id": job["job_id"], "state": "completed", "summary": "Late result"})
        self.assertEqual(self.channel.get_job(job["job_id"])["state"], "failed")

    def test_blocked_report_reaches_the_job_result_and_status(self):
        job = self.request()
        self.assertIsNone(self.channel.get_job(job["job_id"])["blocked"])
        self.supervisor_report(job_id=job["job_id"])
        with patch("mac.channel.time.time", return_value=1010):
            result = self.channel.get_job(job["job_id"])
            self.assertEqual(result["blocked"], {"reason": "permission_prompt", "detail": "Claude Code waits at a prompt on the Mac screen.",
                "action": "Answer it on the Mac.", "since": 940, "ends_at": 2740})
            self.assertEqual(result["state"], "running")
            status = self.channel.status()
            self.assertNotIn("screen", status["supervisor"])
            self.assertEqual((status["blocked"]["reason"], status["supervisor"]["state"]), ("permission_prompt", "blocked"))
            self.assertEqual((status["current_state"], status["current_created"]), ("running", job["created_at"]))
            with self.assertRaisesRegex(ChannelError, "busy with job .* That job is blocked. Claude Code waits at a prompt.* Answer it on the Mac"):
                self.request(request_id="req2")
        # A report for another job, an old report, or a finished job says nothing.
        with patch("mac.channel.time.time", return_value=1061):
            self.assertIsNone(self.channel.get_job(job["job_id"])["blocked"])
            self.assertIsNone(self.channel.status()["supervisor"])
        self.supervisor_report(job_id="other")
        with patch("mac.channel.time.time", return_value=1010):
            self.assertIsNone(self.channel.get_job(job["job_id"])["blocked"])
            self.supervisor_report(job_id=job["job_id"])
            self.channel.reply({"job_id": job["job_id"], "state": "completed", "summary": "Done"})
            self.assertIsNone(self.channel.get_job(job["job_id"])["blocked"])
        (self.shared / "host-status.json").write_text("broken")
        self.assertIsNone(self.channel.status()["supervisor"])

    def test_request_to_a_worker_that_is_not_ready_gives_the_reason(self):
        self.channel.ready = False
        self.supervisor_report(state="needs_local_input", reason="login_expired", detail="The Claude Code login on the Mac has expired.", action="Enter /login on the Mac.")
        with patch("mac.channel.time.time", return_value=1010), self.assertRaisesRegex(ChannelError, "acknowledged.* login on the Mac has expired. Enter /login"):
            self.request()
        self.emit.assert_not_called()

    def test_ready_says_that_earlier_requests_ended(self):
        result = dispatch(self.channel, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ready"}})
        self.assertIn("Every earlier request has ended", json.loads(result["result"]["content"][0]["text"])["note"])
        self.request()
        result = dispatch(self.channel, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ready"}})
        self.assertNotIn("note", json.loads(result["result"]["content"][0]["text"]))

    def test_multiple_permission_prompts_are_not_overwritten(self):
        job = self.request()
        self.permission_prompt(job["job_id"])
        self.channel.permission_request({"request_id": "abcdf", "tool_name": "Write", "description": "Write file", "input_preview": "example"})
        result = self.channel.permission({"job_id": job["job_id"], "permission_id": "abcde", "decision": "allow"})
        self.assertEqual(result["state"], "needs_approval")
        self.assertEqual(result["permission"]["permission_id"], "abcdf")
        self.channel.stop()
        self.assertNotIn("permission", self.channel.get_job(job["job_id"]))
        sent = [call.args[0] for call in self.emit.call_args_list]
        self.assertIn({"jsonrpc": "2.0", "method": "notifications/claude/channel/permission", "params": {"request_id": "abcdf", "behavior": "deny"}}, sent)
        with self.assertRaisesRegex(ChannelError, "paused"):
            self.channel.permission({"job_id": job["job_id"], "permission_id": "abcdf", "decision": "allow"})
        self.channel.permission_request({"request_id": "abcdg", "tool_name": "Write", "description": "Write file", "input_preview": "example"})
        self.assertEqual(self.emit.call_args.args[0]["params"], {"request_id": "abcdg", "behavior": "deny"})

    def test_failed_persistence_never_sends_or_keeps_undelivered_job(self):
        with patch.object(self.channel, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.request()
        self.assertEqual(self.channel.jobs, {})
        self.assertIsNone(self.channel.active)
        self.emit.assert_not_called()

    def test_failed_notification_becomes_failed_without_replay(self):
        self.emit.side_effect = BrokenPipeError()
        with self.assertRaises(BrokenPipeError):
            self.request()
        job = self.request()
        self.assertEqual(job["state"], "failed")
        self.emit.assert_called_once()
        self.assertIsNone(self.channel.active)

    def test_cooperative_stop_pauses_and_does_not_claim_tool_stopped(self):
        job = self.request()
        result = self.channel.stop()
        self.assertTrue(result["paused"])
        self.assertIn("cooperative", result["summary"])
        self.assertEqual(self.channel.active, job["job_id"])
        self.assertEqual(self.emit.call_args.args[0]["params"]["meta"]["event"], "stop")
        self.channel.reply({"job_id": job["job_id"], "state": "stopped", "summary": "Stopped the work"})
        self.assertIsNone(self.channel.active)
        with self.assertRaises(ChannelError):
            self.request(request_id="req2")

    def test_export_metadata_and_path_boundaries(self):
        file = self.shared / "files" / "design.txt"
        file.write_text("fixture")
        row = self.channel.exports([str(file)])[0]
        self.assertEqual(row["relative_path"], "files/design.txt")
        outside = self.root / "private.txt"
        outside.write_text("not exported")
        link = self.shared / "files" / "link.txt"
        link.symlink_to(outside)
        for path in (str(outside), str(link), str(self.shared / "token"), "design.txt", str(file.parent / ".." / "token")):
            with self.subTest(path=path), self.assertRaises(ChannelError):
                self.channel.exports([path])
        linked_token = self.shared / "files" / "copied-token"
        linked_token.hardlink_to(self.shared / "token")
        with self.assertRaises(ChannelError):
            self.channel.exports([str(linked_token)])

    def test_exports_reject_oversized_and_directory(self):
        path = self.shared / "files" / "large.bin"
        with path.open("wb") as f:
            f.truncate(25 * 1024 * 1024 + 1)
        for given in (path, path.parent):
            with self.assertRaises(ChannelError):
                self.channel.exports([str(given)])


class HTTPTests(ChannelFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.channel, port=0)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=3)

    def call(self, path, data=None, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        self.addCleanup(conn.close)
        conn.request("POST" if data is not None else "GET", path, json.dumps(data) if data is not None else None,
                     {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_http_auth_routing_and_permission(self):
        for path, data in (("/status", None), ("/jobs/nope", None), ("/request", {}), ("/permission", {}), ("/stop", {})):
            self.assertEqual(self.call(path, data, token="wrong")[0], 401)
        self.assertEqual(self.call("/status")[0], 200)
        status, job = self.call("/request", {"task": "Read the design", "topic": "DemoStudio", "request_id": "http1"})
        self.assertEqual(status, 202)
        self.assertEqual(self.call("/jobs/" + job["job_id"])[1]["topic"], "DemoStudio")
        self.permission_prompt(job["job_id"])
        self.assertEqual(self.call("/permission", {"job_id": job["job_id"], "permission_id": "abcde", "decision": "deny"})[0], 200)
        self.assertEqual(self.call("/fail", {"job_id": job["job_id"], "reason": "no_progress", "summary": "Ended."}, token="wrong")[0], 401)
        self.assertEqual(self.call("/fail", {"job_id": "other", "reason": "no_progress", "summary": "Ended."})[0], 409)
        self.assertEqual(self.call("/fail", {"job_id": job["job_id"], "reason": "no_progress", "summary": "Ended."})[1]["state"], "failed")
        self.assertEqual(self.call("/jobs/" + job["job_id"])[1]["reason"], "no_progress")
        self.assertEqual(self.call("/stop", {})[1]["paused"], True)
        self.assertEqual(self.call("/resume", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
