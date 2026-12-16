"""Tests for sketchup/mcp_server.py against a fake bridge. No SketchUp needed.

Run: python3 -m unittest sketchup/test_mcp_server.py
"""

from __future__ import annotations

import base64
import io
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import mcp_server  # noqa: E402

PNG = base64.b64encode(b"\x89PNG fake").decode()


class FakeBridge:
    """Answers one JSON line per connection, like the SketchUp plugin."""

    def __init__(self, token: str):
        self.token = token
        self.requests: list[dict] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    data += conn.recv(65536)
                request = json.loads(data)
                self.requests.append(request)
                conn.sendall(json.dumps(self.reply(request)).encode() + b"\n")

    def reply(self, request: dict) -> dict:
        if request["token"] != self.token:
            return {"ok": False, "error": {"class": "Unauthorized", "message": "Bad or missing token."}}
        if request["op"] == "eval" and "raise" in request["code"]:
            return {"ok": False, "error": {"class": "RuntimeError", "message": "boom", "backtrace": ["(barney):1"]}, "stdout": "", "undone": True}
        if request["op"] == "eval":
            return {"ok": True, "result": "42", "stdout": "hi\n", "seconds": 0.01}
        if request["op"] == "screenshot":
            return {"ok": True, "width": request["width"], "height": request["height"], "png": PNG}
        if request["op"] == "info":
            return {"ok": True, "info": {"title": "test"}}
        return {"ok": True}


class McpServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.shared = Path(self.tmp.name).resolve()
        (self.shared / "token").write_text("secret\n")
        self.bridge = FakeBridge("secret")
        patches = [
            mock.patch.object(mcp_server, "HOST", "127.0.0.1"),
            mock.patch.object(mcp_server, "PORT", self.bridge.port),
            mock.patch.object(mcp_server, "SHARED", self.shared),
            mock.patch.object(mcp_server, "SHOTS", self.shared / "shots"),
            mock.patch.dict("os.environ", {"BARNEY_SKETCHUP_TOKEN": ""}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.bridge.sock.close)
        self.addCleanup(self.tmp.cleanup)

    def rpc(self, *messages: dict) -> list[dict]:
        stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
        stdout = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout):
            mcp_server.main()
        return [json.loads(line) for line in stdout.getvalue().splitlines()]

    def call_tool(self, name: str, **arguments) -> dict:
        return self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})[0]["result"]

    def test_handshake_and_tool_list(self) -> None:
        replies = self.rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        names = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertEqual(names, set(mcp_server.HANDLERS))

    def test_eval_sends_token_and_formats_result(self) -> None:
        result = self.call_tool("sketchup_eval", code="6 * 7", undo_name="Math")
        self.assertNotIn("isError", result)
        self.assertIn("=> 42", result["content"][0]["text"])
        self.assertIn("hi", result["content"][0]["text"])
        request = self.bridge.requests[-1]
        self.assertEqual((request["token"], request["undo_name"], request["operation"]), ("secret", "Math", True))

    def test_eval_error_reports_rollback(self) -> None:
        result = self.call_tool("sketchup_eval", code="raise 'x'")
        self.assertTrue(result["isError"])
        self.assertIn("RuntimeError: boom", result["content"][0]["text"])
        self.assertIn("rolled back", result["content"][0]["text"])

    def test_bad_token_is_an_error(self) -> None:
        (self.shared / "token").write_text("wrong")
        self.assertTrue(self.call_tool("sketchup_status")["isError"])

    def test_screenshot_returns_image_and_saves_file(self) -> None:
        result = self.call_tool("sketchup_screenshot", width=640, height=480)
        image, note = result["content"]
        self.assertEqual((image["type"], image["data"]), ("image", PNG))
        saved = list((self.shared / "shots").glob("*.png"))
        self.assertEqual(len(saved), 1)
        self.assertIn(str(saved[0]), note["text"])

    def test_run_file_sends_file_with_mac_filename(self) -> None:
        script = self.shared / "box.rb"
        script.write_text("puts 1\n")
        with mock.patch.object(mcp_server, "path_map", return_value=[(str(self.shared), "/Users/me/shared")]):
            self.call_tool("sketchup_run_file", path=str(script))
        request = self.bridge.requests[-1]
        self.assertEqual(request["code"], "puts 1\n")
        self.assertEqual(request["filename"], "/Users/me/shared/box.rb")

    def test_unreachable_bridge_explains_what_to_do(self) -> None:
        with mock.patch.object(mcp_server, "PORT", 1):
            result = self.call_tool("sketchup_status")
        self.assertTrue(result["isError"])
        self.assertIn("SketchUp", result["content"][0]["text"])

    def test_path_map_reads_docker_desktop_mounts(self) -> None:
        mountinfo = self.shared / "mountinfo"
        mountinfo.write_text(
            f"1 0 0:45 /me/Local\\040Sites/site {self.shared} rw - fakeowner /run/host_mark/Users rw\n"
            "2 0 0:46 / /proc rw - proc proc rw\n"
        )
        with mock.patch.object(mcp_server, "MOUNTINFO", mountinfo):
            self.assertEqual(mcp_server.path_map(), [(str(self.shared), "/Users/me/Local Sites/site")])
            self.assertEqual(mcp_server.to_mac(f"{self.shared}/a.rb"), "/Users/me/Local Sites/site/a.rb")
            self.assertEqual(mcp_server.to_container("/Users/me/Local Sites/site/a.rb"), f"{self.shared}/a.rb")


if __name__ == "__main__":
    unittest.main()
