"""Check the stdio task client. These tests never start Claude or control apps."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from mac import mcp_server


class MCPTests(unittest.TestCase):
    def dispatch_tool(self, name, args):
        return mcp_server.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}})

    def test_tools_and_notifications(self):
        reply = mcp_server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual({t["name"] for t in reply["result"]["tools"]}, {"mac_status", "mac_request", "mac_result", "mac_permission", "mac_stop"})
        self.assertIsNone(mcp_server.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_task_dispatch_preserves_request_and_adds_topic(self):
        payload = {"task": "Inspect the example model", "request_id": "unique"}
        with patch.object(mcp_server, "call", return_value={"job_id": "new", "state": "queued"}) as call:
            reply = self.dispatch_tool("mac_request", payload)
        call.assert_called_once_with("/request", {**payload, "topic": "general"})
        self.assertNotIn("isError", reply["result"])
        self.assertNotIn("topic", payload)

    def test_task_does_not_accept_legacy_desktop_actions(self):
        with patch.object(mcp_server, "call") as call:
            reply = self.dispatch_tool("mac_request", {"task": "Click", "action": "click", "args": {"x": 5, "y": 5}})
        self.assertTrue(reply["result"]["isError"])
        call.assert_not_called()

    def test_removed_action_tool_fails_clearly(self):
        reply = self.dispatch_tool("mac_action", {"action": "observe", "args": {}})
        self.assertEqual(reply["error"]["code"], -32602)
        self.assertIn("mac_request", reply["error"]["message"])

    def test_uncertain_delivery_returns_reusable_request_id(self):
        with patch.object(mcp_server, "call", side_effect=mcp_server.BridgeError("timeout")):
            result = mcp_server.request_task({"task": "Inspect something", "request_id": "retry-this-id"})
        self.assertTrue(result["isError"])
        self.assertIn("retry-this-id", result["content"][0]["text"])

    def test_generated_request_id_is_in_uncertain_delivery_error(self):
        with patch.object(mcp_server, "call", side_effect=mcp_server.BridgeError("timeout")) as call:
            result = mcp_server.request_task({"task": "Inspect something"})
        request_id = call.call_args.args[1]["request_id"]
        self.assertEqual(len(request_id), 32)
        self.assertIn(request_id, result["content"][0]["text"])

    def test_result_validates_job_id_and_preserves_native_reply(self):
        payload = {"state": "needs_approval", "messages": [{"text": "Please approve saving."}], "permissions": [{"permission_id": "abcde"}]}
        with patch.object(mcp_server, "call", return_value=payload) as call:
            result = mcp_server.result_task({"job_id": "job-123"})
        call.assert_called_once_with("/jobs/job-123")
        self.assertEqual(json.loads(result["content"][0]["text"])["permissions"], payload["permissions"])
        for args in ({}, {"job_id": "../secret"}, {"job_id": 12}, {"job_id": "job-123", "extra": True}):
            with self.subTest(args=args), self.assertRaises(mcp_server.BridgeError):
                mcp_server.result_task(args)

    def test_permission_forwards_exact_user_decision(self):
        for decision in ("allow", "deny"):
            args = {"job_id": "job-123", "permission_id": "abcde", "decision": decision}
            with patch.object(mcp_server, "call", return_value={"ok": True}) as call:
                reply = self.dispatch_tool("mac_permission", args)
            call.assert_called_once_with("/permission", args)
            self.assertNotIn("isError", reply["result"])

    def test_permission_rejects_incomplete_or_modified_requests(self):
        valid = {"job_id": "job-123", "permission_id": "abcde", "decision": "allow"}
        for args in ({}, {**valid, "decision": "yes"}, {**valid, "decision": True}, {**valid, "permission_id": "../bad"}, {**valid, "extra": "bypass"}):
            with self.subTest(args=args), patch.object(mcp_server, "call") as call:
                reply = self.dispatch_tool("mac_permission", args)
                self.assertTrue(reply["result"]["isError"])
                call.assert_not_called()

    def test_status_and_stop_only_use_channel_endpoints(self):
        for tool, path, payload in (("mac_status", "/status", None), ("mac_stop", "/stop", {})):
            with patch.object(mcp_server, "call", return_value={"ok": True}) as call:
                self.dispatch_tool(tool, {})
            if payload is None:
                call.assert_called_once_with(path)
            else:
                call.assert_called_once_with(path, payload)

    def test_export_mapping_rejects_traversal_token_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / "shared"
            (shared / "files").mkdir(parents=True)
            outside = Path(directory) / "private"
            outside.write_text("private")
            (shared / "files/link").symlink_to(outside)
            with patch.object(mcp_server, "SHARED", shared):
                for path in ("../private", "/etc/passwd", "token", "files/link", "files/../token", "files/./file", "files//file", "files", "files/a\\b", 3):
                    with self.subTest(path=path), self.assertRaises(mcp_server.BridgeError):
                        mcp_server.file_content({"files": [{"relative_path": path}]})

    def test_export_root_symlink_cannot_expose_token(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory)
            (shared / "token").write_text("test token")
            (shared / "files").symlink_to(shared)
            with patch.object(mcp_server, "SHARED", shared), self.assertRaises(mcp_server.BridgeError):
                mcp_server.file_content({"files": [{"relative_path": "files/token", "mime": "image/jpeg"}]})

    def test_exported_image_maps_to_local_shared_files(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory)
            (shared / "files").mkdir()
            (shared / "files/shot.jpg").write_bytes(b"image test")
            with patch.object(mcp_server, "SHARED", shared):
                result = mcp_server.file_content({"state": "completed", "files": [{"relative_path": "files/shot.jpg", "mime": "image/jpeg"}]})
            self.assertEqual(result["content"][1]["type"], "image")
            self.assertEqual(json.loads(result["content"][0]["text"])["files"][0]["path"], str((shared / "files/shot.jpg").resolve()))


class HTTPClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.shared = Path(self.temp.name)
        (self.shared / "token").write_text("test-only-token")
        self.shared_patch = patch.object(mcp_server, "SHARED", self.shared)
        self.shared_patch.start()
        self.addCleanup(self.shared_patch.stop)

    def test_unavailable_channel_returns_fresh_or_stale_host_diagnostic(self):
        for timestamp, expected in ((1000, "needs_local_input"), (939, "stale")):
            (self.shared / "host-status.json").write_text(json.dumps({"state": "needs_local_input", "time": timestamp, "error": "Open the native session.", "ignored": "not public"}))
            with patch.object(mcp_server, "call", side_effect=mcp_server.ChannelUnavailable("Channel offline")), patch.object(mcp_server.time, "time", return_value=1000):
                result = json.loads(mcp_server.status_task({})["content"][0]["text"])
            self.assertFalse(result["ok"])
            self.assertEqual(result["native_session"]["state"], expected)
            self.assertNotIn("ignored", result["native_session"])
            if expected == "stale":
                self.assertEqual(result["native_session"]["last_state"], "needs_local_input")

    def test_unavailable_channel_returns_the_blocked_reason_and_action(self):
        (self.shared / "host-status.json").write_text(json.dumps({"state": "blocked", "time": 1000, "job_id": "job1", "reason": "permission_prompt",
            "detail": "Claude Code waits at a prompt on the Mac screen.", "action": "Answer it on the Mac.", "screen": "Claude wants to use SketchUp",
            "ended": {"job_id": "job0", "reason": "login_expired"}, "since": 940, "ignored": "not public"}))
        with patch.object(mcp_server, "call", side_effect=mcp_server.ChannelUnavailable("Channel offline")), patch.object(mcp_server.time, "time", return_value=1000):
            native = json.loads(mcp_server.status_task({})["content"][0]["text"])["native_session"]
        self.assertEqual(native, {"state": "blocked", "time": 1000, "job_id": "job1", "reason": "permission_prompt",
            "detail": "Claude Code waits at a prompt on the Mac screen.", "action": "Answer it on the Mac.",
            "ended": {"job_id": "job0", "reason": "login_expired"}})

    def test_failed_job_from_the_supervisor_is_an_error_result(self):
        job = {"job_id": "job1", "state": "failed", "reason": "permission_prompt", "summary": "The Mac supervisor ended this task. The task may be partly done.", "files": [], "blocked": None}
        with patch.object(mcp_server, "call", return_value=job):
            result = mcp_server.result_task({"job_id": "job1"})
        self.assertTrue(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["reason"], "permission_prompt")

    def test_invalid_host_status_preserves_connection_error(self):
        for status in (None, "broken json", json.dumps({"state": "running", "time": "now"}), json.dumps({"state": "unknown", "time": 1000})):
            path = self.shared / "host-status.json"
            if status is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(status)
            with self.subTest(status=status), patch.object(mcp_server, "call", side_effect=mcp_server.ChannelUnavailable("Channel offline")), self.assertRaisesRegex(mcp_server.ChannelUnavailable, "Channel offline"):
                mcp_server.status_task({})

    def test_host_diagnostic_does_not_hide_authentication_failure(self):
        (self.shared / "host-status.json").write_text(json.dumps({"state": "running", "time": 1000}))
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError("http://localhost", 401, "Unauthorized", {}, io.BytesIO(b'{"error":"Invalid token"}'))
        with patch.object(mcp_server.urllib.request, "build_opener", return_value=opener), self.assertRaisesRegex(mcp_server.BridgeError, "Invalid token"):
            mcp_server.status_task({})

    def test_authenticated_json_request_ignores_proxy(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"job_id":"new","state":"queued"}'
        opener = Mock()
        opener.open.return_value = response
        with patch.object(mcp_server.urllib.request, "build_opener", return_value=opener) as build:
            result = mcp_server.call("/request", {"task": "Hello"})
        self.assertEqual(result["job_id"], "new")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-only-token")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), {"task": "Hello"})
        self.assertEqual(build.call_args.args[0].proxies, {})

    def test_connection_errors_keep_details_private(self):
        opener = Mock()
        opener.open.side_effect = urllib.error.URLError("private network details")
        with patch.object(mcp_server.urllib.request, "build_opener", return_value=opener), self.assertRaises(mcp_server.BridgeError) as caught:
            mcp_server.call("/status")
        self.assertNotIn("private network details", str(caught.exception))
        self.assertIn("Cannot reach", str(caught.exception))

    def test_http_error_preserves_safe_channel_error(self):
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError("http://localhost", 409, "Conflict", {}, io.BytesIO(b'{"error":"Native session is busy."}'))
        with patch.object(mcp_server.urllib.request, "build_opener", return_value=opener), self.assertRaisesRegex(mcp_server.BridgeError, "Native session is busy"):
            mcp_server.call("/request", {"task": "Hello"})

    def test_missing_token_prevents_network_request(self):
        (self.shared / "token").unlink()
        with patch.object(mcp_server.urllib.request, "build_opener") as build, self.assertRaises(mcp_server.BridgeError):
            mcp_server.call("/status")
        build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
