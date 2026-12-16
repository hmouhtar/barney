#!/usr/bin/env python3
"""MCP server that lets Barney control SketchUp on the Mac.

It runs in the container as a stdio MCP server and forwards each tool call to
the bridge plugin inside SketchUp (sketchup/plugin/barney_sketchup/server.rb).
Standard library only, so it needs no virtualenv.

Configuration (environment):
  BARNEY_SKETCHUP_HOST   default host.docker.internal
  BARNEY_SKETCHUP_PORT   default 9878
  BARNEY_SKETCHUP_TOKEN  default: read from /workspace/.sketchup/token
"""

from __future__ import annotations

import base64
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

HOST = os.environ.get("BARNEY_SKETCHUP_HOST", "host.docker.internal")
PORT = int(os.environ.get("BARNEY_SKETCHUP_PORT", "9878"))
SHARED = Path(os.environ.get("BARNEY_SKETCHUP_SHARED", "/workspace/.sketchup"))
SHOTS = SHARED / "shots"
MOUNTINFO = Path("/proc/self/mountinfo")
# Docker Desktop shows the Mac's /Users as this mount source.
HOST_MARK = "/run/host_mark"

PATH_NOTE = (
    "Code runs in SketchUp on the Mac, so file paths in Ruby must be Mac paths. "
    "sketchup_status lists how container folders map to Mac folders."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "sketchup_status",
        "description": "Check that SketchUp is reachable and describe the open model: path, "
        "modified state, units, entity counts, tags, scenes, selection, bounds, and loaded "
        "extensions. Also lists container to Mac path mappings. Call this first.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "sketchup_eval",
        "description": "Run Ruby code in the running SketchUp on the Mac, with the full SketchUp "
        "Ruby API (Sketchup.active_model and so on). Returns the inspected value of the last "
        "expression, everything printed with puts, or the error with its backtrace. By default "
        "the code runs as one undo step, and an error rolls the whole step back. Local "
        "variables persist between calls. SketchUp's UI is blocked while the code runs. "
        "Internal lengths are inches: use 1.m, 50.cm, or 20.mm. " + PATH_NOTE,
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Ruby source"},
                "undo_name": {"type": "string", "description": "Name of the undo step"},
                "operation": {"type": "boolean", "description": "Wrap in one undo step (default true). Use false for code that opens, saves, or closes models, or manages its own operations."},
                "timeout_seconds": {"type": "number", "description": "How long to wait for the result (default 300)"},
            },
            "required": ["code"],
        },
    },
    {
        "name": "sketchup_run_file",
        "description": "Run a Ruby file in SketchUp. Give a container path or a Mac path. The file "
        "runs like sketchup_eval, with __FILE__ and __dir__ set to its Mac path. Use this for "
        "project scripts and reusable libraries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "undo_name": {"type": "string"},
                "operation": {"type": "boolean", "description": "Wrap in one undo step (default true)"},
                "timeout_seconds": {"type": "number"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "sketchup_screenshot",
        "description": "Capture the current SketchUp viewport as a PNG and show it to you. The file "
        "is also saved under /workspace/.sketchup/shots so you can send it with send_file. Set the "
        "camera with sketchup_eval first if you need another view.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "width": {"type": "integer", "description": "Pixels (default 1600)"},
                "height": {"type": "integer", "description": "Pixels (default 1000)"},
                "zoom_extents": {"type": "boolean", "description": "Zoom to fit the whole model first"},
            },
        },
    },
    {
        "name": "sketchup_reload_plugin",
        "description": "Reload the bridge plugin in SketchUp after its source "
        "(/workspace/src/sketchup/plugin/barney_sketchup/server.rb) changes. No restart needed.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class BridgeError(Exception):
    pass


def token() -> str:
    value = os.environ.get("BARNEY_SKETCHUP_TOKEN", "")
    if not value:
        try:
            value = (SHARED / "token").read_text().strip()
        except OSError:
            pass
    if not value:
        raise BridgeError(f"No bridge token. Run sketchup/install.sh on the Mac to create {SHARED / 'token'}.")
    return value


def call(op: str, timeout: float = 30, **fields: Any) -> dict[str, Any]:
    payload = json.dumps({"op": op, "token": token(), **fields}).encode() + b"\n"
    try:
        with socket.create_connection((HOST, PORT), timeout=10) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload)
            data = bytearray()
            while not data.endswith(b"\n"):
                chunk = sock.recv(1 << 20)
                if not chunk:
                    break
                data += chunk
    except ConnectionRefusedError:
        raise BridgeError(
            f"Nothing listens on {HOST}:{PORT}. SketchUp is not running, or the Barney bridge plugin "
            "is not loaded. Ask the user to open SketchUp 2026 on the Mac (the plugin starts with it), "
            "or to run sketchup/install.sh and restart SketchUp."
        ) from None
    except socket.timeout:
        raise BridgeError(
            f"No answer from SketchUp after {timeout:g} s. It may still be running the code, or be "
            "blocked by a dialog on the Mac."
        ) from None
    except OSError as exc:
        raise BridgeError(f"Cannot reach SketchUp at {HOST}:{PORT}: {exc}") from None
    if not data:
        raise BridgeError("SketchUp closed the connection without an answer. Check workspace/.sketchup/bridge.log.")
    return json.loads(data)


def path_map() -> list[tuple[str, str]]:
    """(container path, Mac path) pairs for Docker Desktop bind mounts, longest first."""
    pairs = []
    try:
        lines = MOUNTINFO.read_text().splitlines()
    except OSError:
        return pairs
    for line in lines:
        left, _, right = line.partition(" - ")
        fields, extra = left.split(), right.split()
        if len(fields) < 5 or len(extra) < 2 or not extra[1].startswith(HOST_MARK):
            continue
        decode = lambda s: s.replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
        inside, mac = decode(fields[4]), extra[1][len(HOST_MARK):] + decode(fields[3])
        if os.path.isdir(inside):
            pairs.append((inside, mac))
    return sorted(pairs, key=lambda p: len(p[0]), reverse=True)


def to_mac(path: str) -> str:
    for inside, mac in path_map():
        if path == inside or path.startswith(inside.rstrip("/") + "/"):
            return mac + path[len(inside):]
    return path


def to_container(path: str) -> str | None:
    for inside, mac in sorted(path_map(), key=lambda p: len(p[1]), reverse=True):
        if path == mac or path.startswith(mac.rstrip("/") + "/"):
            return inside + path[len(mac):]
    return None


def text(value: str, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": value}]}
    if error:
        result["isError"] = True
    return result


def format_eval(reply: dict[str, Any]) -> dict[str, Any]:
    parts = []
    if reply.get("ok"):
        parts.append(f"=> {reply.get('result')}")
    else:
        err = reply.get("error", {})
        parts.append(f"{err.get('class')}: {err.get('message')}")
        if err.get("backtrace"):
            parts.append("Backtrace:\n" + "\n".join(err["backtrace"]))
        if reply.get("undone"):
            parts.append("The undo step was rolled back. The model is unchanged.")
    if reply.get("stdout"):
        parts.append("Output:\n" + reply["stdout"])
    if "seconds" in reply:
        parts.append(f"({reply['seconds']} s)")
    return text("\n\n".join(parts), error=not reply.get("ok"))


def run_code(code: str, args: dict[str, Any], filename: str | None = None) -> dict[str, Any]:
    timeout = float(args.get("timeout_seconds") or 300)
    fields: dict[str, Any] = {"code": code, "operation": args.get("operation", True)}
    if args.get("undo_name"):
        fields["undo_name"] = args["undo_name"]
    if filename:
        fields["filename"] = filename
    return format_eval(call("eval", timeout=timeout + 5, **fields))


def tool_status(args: dict[str, Any]) -> dict[str, Any]:
    reply = call("info")
    if not reply.get("ok"):
        return text(json.dumps(reply, indent=2), error=True)
    mapping = "\n".join(f"  {inside} -> {mac}" for inside, mac in sorted(path_map()))
    return text(json.dumps(reply["info"], indent=2) + "\n\nContainer to Mac paths:\n" + (mapping or "  (none found)"))


def tool_eval(args: dict[str, Any]) -> dict[str, Any]:
    return run_code(args["code"], args)


def tool_run_file(args: dict[str, Any]) -> dict[str, Any]:
    given = args["path"]
    local = Path(given) if Path(given).is_file() else Path(to_container(given) or given)
    if not local.is_file():
        return text(f"No file at {given}.", error=True)
    return run_code(local.read_text(), args, filename=to_mac(str(local.resolve())))


def tool_screenshot(args: dict[str, Any]) -> dict[str, Any]:
    reply = call(
        "screenshot",
        timeout=120,
        width=int(args.get("width") or 1600),
        height=int(args.get("height") or 1000),
        zoom_extents=bool(args.get("zoom_extents")),
    )
    if not reply.get("ok"):
        return text(json.dumps(reply.get("error")), error=True)
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / time.strftime("sketchup-%Y%m%d-%H%M%S.png")
    path.write_bytes(base64.b64decode(reply["png"]))
    return {
        "content": [
            {"type": "image", "data": reply["png"], "mimeType": "image/png"},
            {"type": "text", "text": f"Saved {path} ({reply['width']}x{reply['height']})."},
        ]
    }


def tool_reload(args: dict[str, Any]) -> dict[str, Any]:
    reply = call("reload")
    if not reply.get("ok"):
        return text(json.dumps(reply.get("error")), error=True)
    for _ in range(20):
        time.sleep(0.25)
        try:
            ping = call("ping", timeout=5)
            if ping.get("ok"):
                return text(f"Reloaded. Bridge {ping['bridge']} on SketchUp {ping['sketchup']}.")
        except BridgeError:
            continue
    return text("Reload was sent, but the bridge did not answer afterwards. Check workspace/.sketchup/bridge.log on the Mac.", error=True)


HANDLERS = {
    "sketchup_status": tool_status,
    "sketchup_eval": tool_eval,
    "sketchup_run_file": tool_run_file,
    "sketchup_screenshot": tool_screenshot,
    "sketchup_reload_plugin": tool_reload,
}


def respond(message_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def dispatch(message: dict[str, Any]) -> None:
    method, message_id = message.get("method"), message.get("id")
    if message_id is None:
        return  # a notification, such as notifications/initialized
    if method == "initialize":
        respond(message_id, {
            "protocolVersion": message.get("params", {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "sketchup", "version": "1.0.0"},
        })
    elif method == "ping":
        respond(message_id, {})
    elif method == "tools/list":
        respond(message_id, {"tools": TOOLS})
    elif method == "tools/call":
        params = message.get("params", {})
        handler = HANDLERS.get(params.get("name"))
        if handler is None:
            respond(message_id, error={"code": -32602, "message": f"Unknown tool {params.get('name')}"})
            return
        try:
            result = handler(params.get("arguments") or {})
        except BridgeError as exc:
            result = text(str(exc), error=True)
        except Exception as exc:  # report, do not crash the server
            result = text(f"{type(exc).__name__}: {exc}", error=True)
        respond(message_id, result)
    else:
        respond(message_id, error={"code": -32601, "message": f"Unknown method {method}"})


def main() -> None:
    for line in sys.stdin:
        if line.strip():
            try:
                dispatch(json.loads(line))
            except json.JSONDecodeError:
                continue


if __name__ == "__main__":
    main()
