#!/usr/bin/env python3
"""Idle-only Chrome housekeeping. The Telegram bridge runs it every 12 hours."""
from __future__ import annotations

import argparse
import ast
import asyncio
from datetime import datetime, timezone
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import urllib.request


HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
ENDPOINT = "http://127.0.0.1:9222"
AGE_SECONDS = 12 * 3600
KEEP = 5
# Read-only safety inspection. Never navigate, click, submit, or return field values.
INSPECT = r"""(() => {
  const changed = [...document.querySelectorAll('input,textarea,select')].some(e => {
    if (e.type === 'file') return e.files && e.files.length > 0;
    if (e.type === 'checkbox' || e.type === 'radio') return e.checked !== e.defaultChecked;
    if (e.tagName === 'SELECT') return [...e.options].some(o => o.selected !== o.defaultSelected);
    return e.value !== e.defaultValue;
  });
  const editor = !!document.querySelector(
    '[contenteditable]:not([contenteditable="false"]),.monaco-editor,.CodeMirror,.cm-editor');
  // Embedded apps can hold unsaved state we cannot inspect safely across origins.
  const embedded = !!document.querySelector('iframe');
  const playing = [...document.querySelectorAll('audio,video')].some(e => !e.paused && !e.ended);
  return {url: location.href, title: document.title, origin: performance.timeOrigin,
    protected: changed || editor || embedded || playing};
})()"""


def selected_title() -> str:
    """Actual X11 selection; MCP focus emulation makes DOM focus unreliable."""
    result = subprocess.run(["xprop", "-root", "_NET_ACTIVE_WINDOW"], capture_output=True, text=True, timeout=3, check=True)
    window = re.search(r"0x[0-9a-fA-F]+", result.stdout)
    if not window or int(window.group(), 16) == 0:
        raise RuntimeError("Desktop selection cannot be verified")
    result = subprocess.run(["xprop", "-id", window.group(), "_NET_WM_NAME", "WM_NAME"], capture_output=True, text=True, timeout=3, check=True)
    for line in result.stdout.splitlines():
        if " = " in line:
            title = ast.literal_eval(line.split(" = ", 1)[1])
            if isinstance(title, str):
                for suffix in [" - Chromium", " - Google Chrome", " - Chromium Web Browser"]:
                    if title.endswith(suffix):
                        return title[:-len(suffix)]
                return title
    raise RuntimeError("Desktop selection cannot be verified")


def protect_selected(snapshot: dict, title: str) -> dict:
    snapshot = dict(snapshot)
    # Duplicate page titles are deliberately all retained.
    snapshot["protected"] = snapshot["protected"] or snapshot.get("title") == title
    return snapshot


def busy_reason(home: Path, now: float) -> str | None:
    """Unreadable/stale work state fails closed; never discount our own cron."""
    try:
        state = json.loads((home / "gateway_state.json").read_text())
        updated = datetime.fromisoformat(state["updated_at"]).timestamp()
        if not 0 <= now - updated <= 180 or state.get("gateway_state") != "running":
            return "gateway state is stale or not running"
        if int(state["active_agents"]) > 0:
            return "gateway has active work"
        # Read metadata only, never task text or delegation results.
        with sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True, timeout=2) as db:
            if db.execute("SELECT 1 FROM async_delegations WHERE state IN ('running','finalizing') LIMIT 1").fetchone():
                return "background delegation is active"
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                args = (proc / "cmdline").read_bytes().split(b"\0")
                executables = {Path(a.decode(errors="replace")).name for a in args[:2]}
                if executables & {"codex", "claude"}:
                    return "interactive coding agent is running"
                if "hermes" in executables and not any(a in args for a in [b"gateway", b"dashboard", b"cron", b"auth", b"usage"]):
                    return "interactive Hermes session is running"
            except (OSError, IndexError):
                continue
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return "activity state could not be verified"
    return None


def fingerprint(snapshot: dict) -> str:
    return hashlib.sha256(json.dumps([snapshot["url"], snapshot["origin"]]).encode()).hexdigest()


def update_observations(snapshots: dict, previous: dict, now: float, patterns: list[str]) -> dict:
    records = {}
    for target, snapshot in snapshots.items():
        signature = fingerprint(snapshot)
        old = previous.get(target, {})
        unchanged = old.get("fingerprint") == signature
        protected = snapshot["protected"] or any(fnmatch.fnmatchcase(snapshot["url"], p) for p in patterns)
        records[target] = {
            "fingerprint": signature,
            "first_seen": old.get("first_seen", now) if unchanged else now,
            "idle_since": old.get("idle_since", now) if unchanged and not protected and not old.get("protected", True) else now,
            "origin": snapshot["origin"],
            "protected": bool(protected),
        }
    return records


def candidates(records: dict, now: float, keep: int = KEEP) -> list[str]:
    newest = set(sorted(records, key=lambda k: (records[k]["first_seen"], records[k]["origin"]), reverse=True)[:max(1, keep)])
    return [k for k, record in records.items()
            if k not in newest and not record["protected"] and now - record["idle_since"] >= AGE_SECONDS]


class DevTools:
    def __init__(self, socket):
        self.socket, self.sequence = socket, 0

    async def call(self, method: str, params: dict | None = None, session: str | None = None):
        self.sequence += 1
        message = {"id": self.sequence, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        await self.socket.send(json.dumps(message))
        async with asyncio.timeout(5):
            while True:
                reply = json.loads(await self.socket.recv())
                if reply.get("id") != self.sequence:
                    continue
                if "error" in reply:
                    raise RuntimeError("DevTools command failed")
                return reply.get("result", {})

    async def inspect(self, target: str) -> dict:
        session = (await self.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
        try:
            result = await self.call("Runtime.evaluate", {"expression": INSPECT, "returnByValue": True}, session)
            value = result.get("result", {}).get("value")
            if result.get("exceptionDetails") or not isinstance(value, dict):
                raise RuntimeError("Tab safety inspection failed")
            if not isinstance(value.get("protected"), bool) or not isinstance(value.get("origin"), (int, float)) or not isinstance(value.get("url"), str):
                raise RuntimeError("Tab safety inspection incomplete")
            return value
        finally:
            await self.call("Target.detachFromTarget", {"sessionId": session})

    async def close(self, target: str):
        # Page.close gives the page its normal beforeunload handling, unlike forced target closure.
        session = (await self.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
        try:
            await self.call("Page.close", session=session)
        finally:
            try:
                await self.call("Target.detachFromTarget", {"sessionId": session})
            except RuntimeError:
                pass  # Successful closure also destroys the session.


async def cleanup(home: Path, dry_run: bool):
    from websockets.asyncio.client import connect

    state_path = home / "chrome-tab-cleanup-state.json"
    try:
        previous = json.loads(state_path.read_text()) if state_path.exists() else {}
        if not isinstance(previous, dict):
            raise ValueError("invalid observations")
    except (OSError, ValueError):
        previous = {}  # Lost history must start a new 12-hour observation period.
    reason = busy_reason(home, time.time())
    if reason and not dry_run:
        # No DevTools traffic during active work. Restart the idle waiting period
        # because this run could not establish that any tab stayed unused.
        for record in previous.values():
            record["idle_since"] = time.time()
        save_observations(state_path, previous)
        log_summary(home, {"at": datetime.now(timezone.utc).isoformat(), "inspected": 0,
                          "eligible": 0, "closed": 0, "dry_run": False, "skip_reason": reason})
        return
    keep_file = home / "chrome-tab-cleanup-keep.txt"
    patterns = [s.strip() for s in keep_file.read_text().splitlines() if s.strip() and not s.lstrip().startswith("#")] if keep_file.exists() else []
    with urllib.request.urlopen(ENDPOINT + "/json/version", timeout=5) as response:
        url = json.load(response)["webSocketDebuggerUrl"]
    async with connect(url, open_timeout=5, max_size=2**20) as socket:
        client = DevTools(socket)
        desktop_title = selected_title()
        targets = (await client.call("Target.getTargets"))["targetInfos"]
        snapshots = {}
        for target in targets:
            if target.get("type") != "page":
                continue
            try:
                snapshots[target["targetId"]] = protect_selected(await client.inspect(target["targetId"]), desktop_title)
            except (RuntimeError, TimeoutError, KeyError):
                pass  # Unknown tabs are always retained.
        now = time.time()
        records = update_observations(snapshots, previous, now, patterns)
        eligible = candidates(records, now)
        reason = busy_reason(home, now)
        closed = 0
        if not dry_run and not reason:
            for target in eligible:
                reason = busy_reason(home, time.time())
                if reason:
                    break
                try:
                    snapshot = protect_selected(await client.inspect(target), selected_title())
                    if snapshot["protected"] or fingerprint(snapshot) != records[target]["fingerprint"]:
                        records[target]["idle_since"] = time.time()
                        continue
                    if busy_reason(home, time.time()):
                        reason = "work started during cleanup"
                        break
                    live_targets = (await client.call("Target.getTargets"))["targetInfos"]
                    if sum(t.get("type") == "page" for t in live_targets) <= KEEP:
                        break
                    await client.close(target)
                except (RuntimeError, TimeoutError, KeyError):
                    continue
            remaining = {t["targetId"] for t in (await client.call("Target.getTargets"))["targetInfos"]}
            closed = sum(t not in remaining for t in eligible)
            records = {k: v for k, v in records.items() if k in remaining}
    save_observations(state_path, records)
    summary = {"at": datetime.now(timezone.utc).isoformat(), "inspected": len(snapshots),
               "eligible": len(eligible), "closed": closed, "dry_run": dry_run, "skip_reason": reason}
    log_summary(home, summary)
    if dry_run:
        print(json.dumps(summary))


def save_observations(state_path: Path, records: dict):
    temporary = state_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(records))
    temporary.chmod(0o600)
    temporary.replace(state_path)


def log_summary(home: Path, summary: dict):
    log = home / "logs" / "chrome-tab-cleanup.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as stream:
        stream.write(json.dumps(summary) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Inspect and seed observations without closing tabs")
    args = parser.parse_args()
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "chrome-tab-cleanup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        asyncio.run(cleanup(HOME, args.dry_run))


if __name__ == "__main__":
    main()
