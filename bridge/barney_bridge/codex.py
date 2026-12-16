"""Runs a topic message in the Codex CLI: one that starts with "codex:", or
any message without "claude:" when DEFAULT_AGENT is codex.

Each topic keeps one Codex thread, separate from its Claude session. Codex
runs in the topic's folder with the same freedom as Claude: no sandbox and no
approvals, inside the container.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from collections.abc import Callable
from pathlib import Path

from .runner import Result

log = logging.getLogger(__name__)

PREFIX = "codex:"
CLAUDE_PREFIX = "claude:"
CODEX = "codex"
# Same limit as a Claude turn: a run with no event for this long is stopped.
INACTIVITY_SECONDS = 1800
# A command's output arrives in one JSON line.
LINE_LIMIT = 64 * 1024 * 1024
# Like Claude's bypassPermissions: the container is the boundary.
SANDBOX = ["--dangerously-bypass-approvals-and-sandbox"]
# A final-message line that names a file to send. Hermes used the same form.
FILE_LINE = re.compile(r"^[ \t]*MEDIA:[ \t]*(\S.*?)[ \t]*$\n?", re.M)
# Codex reads AGENTS.md. Most project folders have only CLAUDE.md.
PROJECT_DOCS = ["-c", 'project_doc_fallback_filenames=["CLAUDE.md"]', "-c", "project_doc_max_bytes=131072"]
# Sent on every turn: a thread that started before this could be told otherwise.
FILES_NOTE = """[To send a file to the user's Telegram topic, put a line with
MEDIA:/absolute/path/to/file in your final message, one line per file. Images
appear inline. The limit is 50 MB. The bridge removes these lines from the reply.]

"""


def split_prefix(text: str, prefix: str = PREFIX) -> tuple[str, bool]:
    """Remove a leading prefix ("codex:" by default). Returns the rest and
    whether it was there."""
    stripped = text.lstrip()
    if stripped[:len(prefix)].lower() == prefix:
        return stripped[len(prefix):].lstrip(), True
    return text, False


def route(text: str, default_codex: bool) -> tuple[str, bool]:
    """Remove a leading "codex:" or "claude:". Returns the rest and whether it
    goes to Codex. A message with neither goes to the default agent."""
    rest, to_codex = split_prefix(text)
    if to_codex:
        return rest, True
    rest, to_claude = split_prefix(text, CLAUDE_PREFIX)
    if to_claude:
        return rest, False
    return text, default_codex


def split_files(text: str) -> tuple[str, list[Path]]:
    """Remove the MEDIA: lines. Returns the rest and the files they name."""
    files = [Path(match).expanduser() for match in FILE_LINE.findall(text)]
    return FILE_LINE.sub("", text).strip(), files


def note(topic: str, folder: Path) -> str:
    return f"""[Barney's Telegram bridge: the user wrote this from the "{topic}" topic
of the configured Telegram group, usually on a phone. Your final message is
posted to the topic. Lead with the answer
and keep it short. Your working folder is {folder}.
Claude Code also works in this folder from the same topic, in a separate
conversation that you do not see.]

"""


def _command(command: str) -> str:
    match = re.fullmatch(r"/bin/(?:ba)?sh -lc (['\"])(.*)\1", command, re.S)
    return match.group(2) if match else command


def _tool(item: dict) -> tuple[str, dict] | None:
    """The item as a Claude tool call, for the progress message."""
    kind = item.get("type")
    if kind == "command_execution":
        return "Bash", {"command": _command(item.get("command", ""))}
    if kind == "file_change":
        changes = item.get("changes") or [{}]
        return "Edit", {"file_path": changes[0].get("path", "")}
    if kind == "mcp_tool_call":
        return f"mcp__{item.get('server', '')}__{item.get('tool', '')}", {}
    if kind == "web_search":
        return "WebSearch", {"query": item.get("query", "")}
    return None


def model_args(model: str | None, effort: str | None) -> list[str]:
    """Codex flags for the model and reasoning effort. Set on every turn, so a
    resumed thread uses them too. None keeps the value from config.toml."""
    args = ["-m", model] if model else []
    return args + (["-c", f'model_reasoning_effort="{effort}"'] if effort else [])


async def run_turn(
    *,
    topic: str,
    folder: Path,
    prompt: str,
    thread_id: str | None,
    on_thread: Callable[[str], None],
    on_text: Callable[[str], None],
    on_tool: Callable[[str, dict], None],
    on_process: Callable[[asyncio.subprocess.Process | None], None],
    model: str | None = None,
    effort: str | None = None,
) -> Result:
    choice = PROJECT_DOCS + model_args(model, effort)
    attempts = [thread_id, None] if thread_id else [None]
    for resume in attempts:
        if resume:
            args = [CODEX, "exec", "resume", "--json", "--skip-git-repo-check", *SANDBOX, *choice, "--", resume, FILES_NOTE + prompt]
        else:
            args = [CODEX, "exec", "--json", "--skip-git-repo-check", *SANDBOX, *choice, "--", note(topic, folder) + FILES_NOTE + prompt]
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=folder, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=LINE_LIMIT, start_new_session=True,
        )
        on_process(proc)
        stderr: list[str] = []

        async def read_stderr() -> None:
            async for line in proc.stderr:
                stderr[:] = (stderr + [line.decode(errors="replace").rstrip()])[-20:]

        reader = asyncio.create_task(read_stderr())
        started, finished, timed_out = False, False, False
        text, errors = "", []
        try:
            while True:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), INACTIVITY_SECONDS)
                except asyncio.TimeoutError:
                    log.error("No Codex event for %ds in %s, stopping it", INACTIVITY_SECONDS, topic)
                    timed_out = True
                    break
                if not line:
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = event.get("type")
                item = event.get("item") or {}
                if kind == "thread.started":
                    started = True
                    on_thread(event.get("thread_id", ""))
                elif kind == "item.started" and (call := _tool(item)):
                    on_tool(*call)
                elif kind == "item.completed" and item.get("type") == "agent_message":
                    text = item.get("text", "")
                    on_text(text)
                elif kind == "item.completed" and item.get("type") == "file_change" and (call := _tool(item)):
                    on_tool(*call)
                elif kind == "turn.completed":
                    finished = True
                elif kind in ("turn.failed", "error"):
                    message = (event.get("error") or {}).get("message") or event.get("message") or "unknown error"
                    if message.startswith("Reconnecting"):
                        # Codex retries by itself, and the turn can still finish.
                        on_text(message)
                    elif message not in errors:
                        errors.append(message)
        finally:
            if proc.returncode is None and (timed_out or not finished):
                await stop(proc)
            code = await proc.wait()
            await reader
            on_process(None)
        if resume and not started:
            log.warning("Codex could not resume %s in %s, starting a new thread: %s", resume, topic, stderr[-3:])
            continue
        log.info("Codex result in %s: exit=%s, finished=%s, errors=%d, reply_chars=%d", topic, code, finished, len(errors), len(text))
        if timed_out:
            return Result(is_error=True, errors=[f"No activity for {INACTIVITY_SECONDS // 60} minutes, so Codex was stopped."])
        if finished and text.strip():
            return Result(text=text)
        if errors:
            return Result(is_error=True, errors=errors)
        if not finished:
            return Result(interrupted=True, errors=stderr[-5:])
        return Result(is_error=True, errors=["Codex ended without a final message."])
    raise AssertionError("unreachable")


async def stop(proc: asyncio.subprocess.Process) -> None:
    """End Codex and the commands it started."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), 10)
            return
        except asyncio.TimeoutError:
            pass
