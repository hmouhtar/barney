#!/usr/bin/env python3
"""Barney's stdio MCP client for the local Claude Code channel. Standard library only."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

HOST = os.environ.get("BARNEY_MAC_HOST", "host.docker.internal")
PORT = int(os.environ.get("BARNEY_MAC_PORT", "9879"))
SHARED = Path(os.environ.get("BARNEY_MAC_SHARED", "/workspace/.mac-helper"))
MAX_IMAGE = 3 * 1024 * 1024
MAX_RESPONSE = 8 * 1024 * 1024


class BridgeError(Exception):
    pass


class ChannelUnavailable(BridgeError):
    pass


def text(value: Any, error: bool = False) -> dict:
    result = {"content": [{"type": "text", "text": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}]}
    if error:
        result["isError"] = True
    return result


def call(path: str, payload: dict | None = None) -> dict:
    try:
        token = (SHARED / "token").read_text().strip()
    except OSError:
        raise BridgeError("Mac channel token is missing. Run mac/install.sh on the Mac.") from None
    if not token:
        raise BridgeError("Mac channel token is empty. Run mac/install.sh on the Mac.")
    request = urllib.request.Request(
        f"http://{HOST}:{PORT}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST" if payload is not None else "GET",
    )
    # A local connection must not inherit HTTP proxy settings.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            raw = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read(MAX_BODY_LIMIT)).get("error", str(exc))
        except (ValueError, AttributeError):
            detail = f"HTTP {exc.code}"
        raise BridgeError(str(detail)) from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise ChannelUnavailable(f"Cannot reach the Mac channel at {HOST}:{PORT}. Run mac/ctl.sh status on the Mac. If a request timed out, reuse its request_id to avoid duplicate work.") from None
    if len(raw) > MAX_RESPONSE:
        raise BridgeError("Mac channel response exceeded the size limit.")
    try:
        result = json.loads(raw)
    except ValueError:
        raise BridgeError("Mac channel returned invalid JSON.") from None
    if not isinstance(result, dict):
        raise BridgeError("Mac channel returned an invalid result.")
    return result


MAX_BODY_LIMIT = 65536


def status_task(args: dict) -> dict:
    try:
        return text(call("/status"))
    except ChannelUnavailable as exc:
        try:
            with (SHARED / "host-status.json").open() as stream:
                status = json.loads(stream.read(MAX_BODY_LIMIT + 1))
            if not isinstance(status, dict) or status.get("state") not in {"starting", "running", "blocked", "needs_local_input", "stopped"}:
                raise ValueError("Invalid native session state.")
            timestamp = status.get("time")
            if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
                raise ValueError("Invalid native session timestamp.")
            if "error" in status and not isinstance(status["error"], str):
                raise ValueError("Invalid native session error.")
            native = {"state": status["state"], "time": timestamp}
            if "error" in status:
                native["error"] = status["error"]
            # Why the session waits, what the user must do, and the last job the supervisor ended.
            native.update({key: status[key] for key in ("reason", "detail", "action", "job_id") if isinstance(status.get(key), str)})
            if isinstance(status.get("ended"), dict):
                native["ended"] = status["ended"]
            age = time.time() - timestamp
            if age > 60 or age < -5:
                native.update(state="stale", last_state=status["state"])
            return text({"ok": False, "error": str(exc), "native_session": native})
        except (OSError, ValueError, TypeError):
            raise exc


def file_content(job: dict) -> dict:
    result = text(job)
    mapped = []
    for item in job.get("files", []):
        relative = item.get("relative_path", "") if isinstance(item, dict) else ""
        if not isinstance(relative, str):
            raise BridgeError("Mac channel returned an invalid export path.")
        pure = PurePosixPath(relative)
        if not relative or pure.is_absolute() or any(p in {"..", ".", ""} for p in relative.split("/")) or len(pure.parts) < 2 or pure.parts[0] != "files" or "\\" in relative:
            raise BridgeError("Mac channel returned an invalid export path.")
        path = (SHARED / relative).resolve()
        root = (SHARED / "files").resolve()
        if root != SHARED.resolve() / "files" or not path.is_relative_to(root) or path == root:
            raise BridgeError("Mac channel export points outside its shared folder.")
        mapped.append({**item, "path": str(path)})
        mime = item.get("mime", "")
        if mime in {"image/png", "image/jpeg"} and path.is_file() and path.stat().st_size <= MAX_IMAGE:
            result["content"].append({"type": "image", "mimeType": mime, "data": base64.b64encode(path.read_bytes()).decode()})
    public = dict(job, files=mapped)
    result["content"][0]["text"] = json.dumps(public, ensure_ascii=False)
    if job.get("state") in {"failed", "denied"}:
        result["isError"] = True
    return result


def request_task(args: dict) -> dict:
    if set(args) - {"task", "topic", "request_id"}:
        raise BridgeError("Give only task, topic, and request_id. The bridge does not accept desktop actions.")
    payload = dict(args)
    payload.setdefault("topic", "general")
    payload.setdefault("request_id", uuid.uuid4().hex)
    try:
        return file_content(call("/request", payload))
    except BridgeError as exc:
        return text(f"{exc}\nRequest ID: {payload['request_id']}. Reuse this ID if delivery was uncertain.", error=True)


def result_task(args: dict) -> dict:
    if set(args) != {"job_id"}:
        raise BridgeError("Give exactly job_id.")
    job_id = args.get("job_id", "")
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise BridgeError("Give a valid job_id returned by mac_request.")
    return file_content(call("/jobs/" + job_id))


def permission_task(args: dict) -> dict:
    if set(args) != {"job_id", "permission_id", "decision"}:
        raise BridgeError("Give exactly job_id, permission_id, and decision.")
    for name in ("job_id", "permission_id"):
        value = args[name]
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise BridgeError(f"Give a valid {name} returned by the Mac channel.")
    if args["decision"] not in ("allow", "deny"):
        raise BridgeError("decision must be allow or deny.")
    return text(call("/permission", dict(args)))


TOOLS = [
    {"name": "mac_status", "description": "Check the local Claude Code channel on the Mac: connectivity, pause state, active task, and native session availability. Call this before Mac work. supervisor is the Mac supervisor's report: state blocked or needs_local_input comes with reason, detail and action (what the user must do). ended is the last task the supervisor ended. Tell the user the detail and the action.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "mac_request", "description": "Send the user's task to the native Claude Code session on the Mac. Claude Code uses its own tools, project security instructions, and native permission mode. This bridge only carries tasks and replies; it does not execute mouse actions or run a separate planner or classifier. Returns a job_id; poll mac_result. Include the user's actual task and project context. Do not invent authorization. Reuse request_id only for an identical task after uncertain delivery.", "inputSchema": {"type": "object", "properties": {
        "task": {"type": "string", "description": "The user's actual request, project context, and explicit decisions."},
        "topic": {"type": "string", "description": "Stable Telegram topic or project name."},
        "request_id": {"type": "string", "description": "Unique task ID. Reuse only for an identical request after uncertain delivery."},
    }, "required": ["task"], "additionalProperties": False}},
    {"name": "mac_result", "description": "Read a native Claude Code task's progress, replies, permission requests, and exported files. Poll every few seconds while running. If blocked is set, the task waits on the Mac: tell the user its detail, its action, and that the supervisor ends the task at ends_at (Unix time) if nothing changes, then stop polling. If stalled is true, report the blocker; do not poll endlessly or submit a duplicate task. A failed task with a reason was ended by the supervisor: it may be partly done and is never re-run automatically, so report the summary and resend only if the user asks. Relay permission requests to the user. Do not treat a permission request as completed work.", "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"], "additionalProperties": False}},
    {"name": "mac_permission", "description": "Forward the user's explicit allow or deny decision for one pending native Claude Code permission request. First show the user the requested operation and reason. Call allow only after the user explicitly approves that exact request. Never infer approval from the task, auto-approve, or fabricate a decision. Use the job_id and permission_id from mac_result.", "inputSchema": {"type": "object", "properties": {
        "job_id": {"type": "string"}, "permission_id": {"type": "string"},
        "decision": {"type": "string", "enum": ["allow", "deny"]},
    }, "required": ["job_id", "permission_id", "decision"], "additionalProperties": False}},
    {"name": "mac_stop", "description": "Pause new Mac tasks and send a cooperative stop request to native Claude Code. This does not guarantee interruption of an operation already in flight. Check mac_result for acknowledgement. Resume locally on the Mac.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
]

HANDLERS = {
    "mac_status": status_task,
    "mac_request": request_task,
    "mac_result": result_task,
    "mac_permission": permission_task,
    "mac_stop": lambda args: text(call("/stop", {})),
}


def dispatch(message: dict) -> dict | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    request_id = message.get("id")
    if request_id is None:
        return None
    reply = {"jsonrpc": "2.0", "id": request_id}
    method = message.get("method")
    if method == "initialize":
        params = message.get("params") or {}
        reply["result"] = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}}, "serverInfo": {"name": "barney-mac", "version": "3.0.0"}}
    elif method == "ping":
        reply["result"] = {}
    elif method == "tools/list":
        reply["result"] = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        handler = HANDLERS.get(params.get("name"))
        if handler is None:
            message = ("mac_action was removed. Send a task to native Claude Code with mac_request."
                       if params.get("name") == "mac_action" else "Unknown tool")
            reply["error"] = {"code": -32602, "message": message}
        else:
            try:
                arguments = params.get("arguments") or {}
                if not isinstance(arguments, dict):
                    raise BridgeError("Tool arguments must be an object.")
                reply["result"] = handler(arguments)
            except Exception as exc:
                reply["result"] = text(str(exc), error=True)
    else:
        reply["error"] = {"code": -32601, "message": "Unknown method"}
    return reply


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            reply = dispatch(json.loads(line))
        except (ValueError, TypeError, AttributeError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON request"}}
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
