#!/usr/bin/env python3
"""Authenticated message channel between Barney and a native Claude Code session.

This process transports messages only. Claude Code owns tools, planning, and
security decisions. Run it as an MCP subprocess with the channel flag enabled.
"""
from __future__ import annotations
import argparse
import copy
import hmac
import json
import mimetypes
import os
import re
import stat
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 65536
STALL_SECONDS = 600
ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
PERMISSION_ID = re.compile(r"[a-km-z]{5}\Z")
FINAL = {"completed", "needs_approval", "denied", "failed", "stopped"}
ENDED = ("The Mac session ended before this task finished. The task may be partly done. "
         "It is not run again automatically. Check the result on the Mac before you send it again.")
INSTRUCTIONS = """This is Barney's authenticated request channel on the owner's Mac.
Call ready once after you load this channel. Requests arrive as channel events
with job_id and topic. Follow this project's security instructions before work.
Use your own tools to carry out accepted requests. Call reply with that exact
job_id for progress at least once a minute during long work, and again when
complete, blocked, or denied. If a tool prevents updates, report that before
starting it. A terminal
reply ends the request; never continue its work afterward. If reply says a
job has ended, stop that work. The supervisor ends a request that shows no
reply and no activity for 30 minutes, so do not wait in silence. Do not send Telegram
messages yourself. Barney delivers your replies to the originating topic.
Copy requested artifacts into the export directory reported by ready before
including their absolute paths in reply.files. Stop events mean stop the work
and reply with state stopped. The bridge does not execute tools for you."""


class ChannelError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(value, name, limit=20000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ChannelError(400, f"{name} must be a nonempty string of at most {limit} characters.")
    return value


class Channel:
    def __init__(self, home, shared, token, emit):
        if not isinstance(token, str) or len(token) < 24:
            raise ValueError("The channel token must contain at least 24 characters.")
        self.home, self.shared, self.token, self.emit = Path(home).resolve(), Path(shared).resolve(), token, emit
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path, self.pause = self.home / "jobs.json", self.home / "PAUSED"
        self.lock, self.active, self.ready = threading.RLock(), None, False
        self.seen_permissions = set()
        self.jobs = json.loads(self.path.read_text()) if self.path.exists() else {}
        if not isinstance(self.jobs, dict) or any(not isinstance(j, dict) for j in self.jobs.values()):
            raise ValueError("Invalid channel job history. Preserve jobs.json before repair.")
        for job in self.jobs.values():
            if job.get("state") not in FINAL or job.get("permission"):
                self.end(job, ENDED, "session_ended")
        self.save()

    def end(self, job, summary, reason):
        """Fail a job that did not finish. Keep its last summary: it shows how far the work went."""
        job.update(state="failed", last_summary=job.get("summary"), summary=summary, reason=reason, finished_at=time.time())
        job.pop("permission", None)
        job.pop("permission_queue", None)

    def save(self):
        fd = os.open(self.path.with_suffix(".tmp"), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.jobs, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.path.with_suffix(".tmp"), self.path)

    def notify(self, method, params):
        self.emit({"jsonrpc": "2.0", "method": method, "params": params})

    def status(self):
        with self.lock:
            current = self.jobs.get(self.active) if self.active else next(reversed(self.jobs.values()), None)
            return {"ok": True, "service": "barney-mac-channel", "mode": "native_claude_code",
                    "ready": self.ready, "busy": self.active is not None, "paused": self.pause.exists(),
                    "current_job": self.active, "current_state": current["state"] if self.active else None,
                    "current_created": current.get("created_at") if self.active else None,
                    "export_directory": str(self.shared / "files"),
                    # The supervisor uses ppid to end a worker that lost its tmux session.
                    "pid": os.getpid(), "ppid": os.getppid(),
                    **self.activity(current), "supervisor": self.supervisor(),
                    "security": "Native Claude Code permissions and project security instructions"}

    def supervisor(self):
        """The supervisor's last report, if it is fresh. It reads the screen; the channel cannot."""
        try:
            report = json.loads((self.shared / "host-status.json").read_text())
            if isinstance(report, dict) and abs(time.time() - report["time"]) < 60:
                report.pop("screen", None)  # Older supervisors included terminal output.
                return report
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def blocked(self, job):
        """Why the supervisor says this active job is blocked, or None."""
        report = self.supervisor() or {}
        if not job or self.active != job.get("job_id") or report.get("state") != "blocked" or report.get("job_id") != self.active:
            return None
        return {key: report.get(key) for key in ("reason", "detail", "action", "since", "ends_at")}

    def activity(self, job):
        """Report missing progress without replaying, releasing, or ending work."""
        last = max((job.get(key, 0) for key in ("created_at", "updated_at", "finished_at")), default=0) if job else None
        idle = max(0, int(time.time() - last)) if last is not None else None
        stalled = bool(job and self.active == job.get("job_id") and job.get("state") == "running" and idle >= STALL_SECONDS)
        reason = ("Native Claude Code has sent no progress for 10 minutes. Inspect its session for a local prompt or a long-running tool. "
                  "Do not submit the task again: this request remains active. The supervisor ends it if it shows no progress.") if stalled else None
        return {"last_activity": last, "idle_seconds": idle, "stalled": stalled, "stalled_reason": reason, "blocked": self.blocked(job)}

    def get_job(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise ChannelError(404, "Unknown job ID.")
            job = copy.deepcopy(self.jobs[job_id])
            job.update(self.activity(job))
            return job

    def request(self, body):
        if set(body) - {"task", "topic", "request_id"}:
            raise ChannelError(400, "Unknown request field. Send a task, not individual clicks.")
        task = require(body.get("task"), "task")
        topic = require(body.get("topic", "general"), "topic", 200)
        rid = body.get("request_id", uuid.uuid4().hex)
        if not isinstance(rid, str) or not ID.fullmatch(rid):
            raise ChannelError(400, "Invalid request_id.")
        with self.lock:
            for job in self.jobs.values():
                if job.get("request_id") == rid:
                    if (job["task"], job["topic"]) != (task, topic):
                        raise ChannelError(409, "This request_id belongs to a different request.")
                    return copy.deepcopy(job)
            if self.pause.exists():
                raise ChannelError(423, "Mac channel is paused. Resume it locally on the Mac.")
            if not self.ready:
                report = self.supervisor() or {}
                hint = f" {report['detail']} {report['action']}" if report.get("state") == "needs_local_input" and report.get("detail") else ""
                raise ChannelError(503, "Native Claude Code has not acknowledged the channel. Start its session first." + hint)
            if self.active:
                blocked = self.blocked(self.jobs[self.active])
                hint = f" That job is blocked. {blocked['detail']} {blocked['action']}" if blocked else ""
                raise ChannelError(409, f"Native Claude Code is busy with job {self.active}.{hint}")
            jid = uuid.uuid4().hex
            job = {"job_id": jid, "request_id": rid, "task": task, "topic": topic,
                   "state": "running", "summary": "Delivered to native Claude Code; waiting for its reply.",
                   "created_at": time.time(), "files": []}
            self.jobs[jid], self.active = job, jid
            try:
                self.save()
            except Exception:
                self.jobs.pop(jid)
                self.active = None
                raise
            try:
                self.notify("notifications/claude/channel", {"content": task, "meta": {"job_id": jid, "topic": topic}})
            except Exception:
                job.update(state="failed", summary="Could not deliver to the native Claude session.", finished_at=time.time())
                self.active = None
                self.save()
                raise
            return copy.deepcopy(job)

    def exports(self, paths):
        if not isinstance(paths, list) or len(paths) > 20:
            raise ChannelError(400, "files must contain at most 20 exported file paths.")
        root = self.shared / "files"
        if root.is_symlink():
            raise ChannelError(400, "The export folder must not be a symlink.")
        root = root.resolve()
        result = []
        for given in paths:
            require(given, "file path", 8000)
            path = Path(given)
            if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(root):
                raise ChannelError(400, "Export files must be inside the shared files folder.")
            if any(p.is_symlink() for p in (path, *path.parents)):
                raise ChannelError(400, "Export paths must not contain symlinks.")
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 25 * 1024 * 1024:
                raise ChannelError(400, "Export only regular files of at most 25 MB.")
            if path.samefile(self.shared / "token"):
                raise ChannelError(400, "The channel token cannot be exported.")
            result.append({"relative_path": "files/" + path.relative_to(root).as_posix(), "name": path.name,
                           "mime": mimetypes.guess_type(path.name)[0] or "application/octet-stream", "bytes": info.st_size})
        return result

    def reply(self, body):
        if set(body) - {"job_id", "state", "summary", "files"}:
            raise ChannelError(400, "Unknown reply field.")
        jid, state = body.get("job_id"), body.get("state")
        summary = require(body.get("summary"), "summary", 30000)
        if state not in FINAL | {"running"}:
            raise ChannelError(400, "Invalid reply state.")
        with self.lock:
            if not isinstance(jid, str) or self.active != jid:
                raise ChannelError(409, "Reply must name the current active job. If this job has ended, stop its work now and wait for a new request.")
            job = self.jobs[jid]
            files = self.exports(body.get("files", []))
            # Native terminal approvals do not send a resolution event. A
            # reply proves Claude progressed. Close stale relays with deny,
            # which is a no-op if the terminal already resolved the prompt.
            for pending in job.get("permission_queue", []):
                self.notify("notifications/claude/channel/permission", {"request_id": pending["permission_id"], "behavior": "deny"})
            job.pop("permission_queue", None)
            job.pop("permission", None)
            job.update(state=state, summary=summary, files=files, updated_at=time.time())
            if state in FINAL:
                job["finished_at"] = time.time()
                self.active = None
            self.save()
            return {"ok": True, "job_id": jid, "state": state}

    def permission_request(self, params):
        with self.lock:
            if not self.active:
                return
            pid = params.get("request_id")
            if not isinstance(pid, str) or not PERMISSION_ID.fullmatch(pid) or pid in self.seen_permissions:
                return
            fields = {k: require(params.get(k), k, 30000) for k in ("tool_name", "description", "input_preview")}
            self.seen_permissions.add(pid)
            if self.pause.exists():
                self.notify("notifications/claude/channel/permission", {"request_id": pid, "behavior": "deny"})
                return
            job = self.jobs[self.active]
            queue = job.setdefault("permission_queue", [])
            queue.append({"permission_id": pid, **fields})
            job.update(state="needs_approval", summary="Native Claude Code needs permission for this tool call.",
                       permission=queue[0], updated_at=time.time())
            self.save()

    def permission(self, body):
        if set(body) != {"job_id", "permission_id", "decision"} or body.get("decision") not in {"allow", "deny"}:
            raise ChannelError(400, "Supply job_id, permission_id, and decision allow or deny.")
        with self.lock:
            if self.pause.exists() and body["decision"] == "allow":
                raise ChannelError(423, "Mac channel is paused. No tool can be approved remotely while paused.")
            jid = body["job_id"]
            if not isinstance(jid, str) or self.active != jid:
                raise ChannelError(409, "Permission does not belong to the active request.")
            job = self.jobs[jid]
            if job.get("permission", {}).get("permission_id") != body["permission_id"]:
                raise ChannelError(409, "This permission is missing, stale, or already answered.")
            self.notify("notifications/claude/channel/permission", {"request_id": body["permission_id"], "behavior": body["decision"]})
            job.pop("permission")
            job.update(state="running", summary="Permission decision delivered to native Claude Code.", updated_at=time.time())
            job["permission_queue"].pop(0)
            if job["permission_queue"]:
                job.update(state="needs_approval", permission=job["permission_queue"][0])
            else:
                job.pop("permission_queue")
            self.save()
            return copy.deepcopy(job)

    def fail(self, body):
        """The supervisor ends the active job. It ends the worker next, so no
        request is accepted until a new worker is ready."""
        if set(body) != {"job_id", "reason", "summary"} or not isinstance(body["reason"], str) or not ID.fullmatch(body["reason"]):
            raise ChannelError(400, "Supply job_id, reason, and summary.")
        summary = require(body["summary"], "summary", 2000)
        with self.lock:
            jid = body["job_id"]
            if not isinstance(jid, str) or self.active != jid:
                raise ChannelError(409, "Only the active job can be ended.")
            job = self.jobs[jid]
            for pending in job.get("permission_queue", []):
                self.notify("notifications/claude/channel/permission", {"request_id": pending["permission_id"], "behavior": "deny"})
            self.end(job, summary, body["reason"])
            self.active, self.ready = None, False
            self.save()
            return {"ok": True, "job_id": jid, "state": "failed"}

    def stop(self):
        with self.lock:
            self.pause.touch(mode=0o600)
            if self.active:
                job = self.jobs[self.active]
                for pending in job.pop("permission_queue", []):
                    self.notify("notifications/claude/channel/permission", {"request_id": pending["permission_id"], "behavior": "deny"})
                job.pop("permission", None)
                job.update(state="running", summary="Stop requested. Waiting for native Claude Code to acknowledge.")
                self.save()
                self.notify("notifications/claude/channel", {"content": "Stop the active request now. Do not run more tools. Reply with state stopped.",
                            "meta": {"job_id": self.active, "event": "stop"}})
            return {"ok": True, "paused": True, "current_job": self.active,
                    "summary": "Stop requested. This is cooperative; interrupt native Claude Code locally to stop an in-flight tool immediately."}


TOOLS = [
    {"name": "ready", "description": "Acknowledge this channel after loading its instructions. Returns the export directory and connection state.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "reply", "description": "Return progress or a final result to the originating Barney topic. A final reply ends the task.",
     "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}, "state": {"type": "string", "enum": ["running", *sorted(FINAL)]},
        "summary": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}}}, "required": ["job_id", "state", "summary"], "additionalProperties": False}},
]


def dispatch(channel, message):
    method, rid, params = message.get("method"), message.get("id"), message.get("params") or {}
    if method == "notifications/claude/channel/permission_request":
        channel.permission_request(params)
        return None
    if rid is None:
        return None
    reply = {"jsonrpc": "2.0", "id": rid}
    if method == "initialize":
        reply["result"] = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "serverInfo": {"name": "barney-host", "version": "1.0.0"},
                           "capabilities": {"tools": {}, "experimental": {"claude/channel": {}, "claude/channel/permission": {}}}, "instructions": INSTRUCTIONS}
    elif method == "ping":
        reply["result"] = {}
    elif method == "tools/list":
        reply["result"] = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise ChannelError(400, "Tool arguments must be an object.")
            if params.get("name") == "ready" and not args:
                channel.ready = True
                value = channel.status()
                if not channel.active:
                    value["note"] = "No request is active. Every earlier request has ended. Never continue, repeat or answer one."
            elif params.get("name") == "reply":
                value = channel.reply(args)
            else:
                raise ChannelError(400, "Unknown tool or arguments.")
            reply["result"] = {"content": [{"type": "text", "text": json.dumps(value)}]}
        except Exception as exc:
            reply["result"] = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    else:
        reply["error"] = {"code": -32601, "message": "Unknown method"}
    return reply


def make_server(channel, port=9879):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def setup(self):
            super().setup()
            self.connection.settimeout(10)
        def handle_request(self, post=False):
            status, response = 200, {}
            try:
                if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + channel.token).encode()):
                    raise ChannelError(401, "Invalid channel token.")
                body = {}
                if post:
                    size = int(self.headers.get("Content-Length", "0"))
                    if self.headers.get("Transfer-Encoding") or not 0 <= size <= MAX_BODY:
                        raise ChannelError(413, "Invalid body size or transfer encoding.")
                    body = json.loads(self.rfile.read(size)) if size else {}
                    if not isinstance(body, dict):
                        raise ChannelError(400, "Request must be a JSON object.")
                path = self.path.split("?", 1)[0]
                if not post and path == "/status": response = channel.status()
                elif not post and path.startswith("/jobs/"): response = channel.get_job(path[6:])
                elif post and path == "/request": response, status = channel.request(body), 202
                elif post and path == "/permission": response = channel.permission(body)
                elif post and path == "/fail": response = channel.fail(body)
                elif post and path == "/stop" and not body: response = channel.stop()
                else: raise ChannelError(404, "Unknown endpoint.")
            except ChannelError as exc: status, response = exc.status, {"error": str(exc)}
            except (ValueError, TypeError): status, response = 400, {"error": "Invalid request data."}
            except Exception: status, response = 500, {"error": "Channel request failed. Inspect the native Claude session."}
            data = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try: self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError): pass
        def do_GET(self): self.handle_request()
        def do_POST(self): self.handle_request(True)
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--shared", type=Path, required=True)
    parser.add_argument("--port", type=int, default=9879)
    args = parser.parse_args()
    output_lock = threading.Lock()
    def emit(message):
        with output_lock:
            print(json.dumps(message, ensure_ascii=False), flush=True)
    channel = Channel(args.home, args.shared, (args.shared / "token").read_text().strip(), emit)
    server = make_server(channel, args.port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for line in sys.stdin:
            try:
                reply = dispatch(channel, json.loads(line))
                if reply: emit(reply)
            except (ValueError, TypeError, AttributeError, ChannelError):
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid channel message"}})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


if __name__ == "__main__":
    main()
