"""Telegram side: routes forum topics to Claude and Codex in project folders."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from telegram import BotCommand, Message, ReplyParameters, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import Application, ApplicationHandlerStop, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters

from . import codex, runner, sessions
from .config import Config
from .schedule import Schedule
from .state import State
from .telegram_io import MEDIA_DEADLINE, Outbound, Outbox, Skipped

log = logging.getLogger(__name__)

# Albums and long pastes arrive as several updates. Wait this long for the
# burst to end before starting Claude.
QUIET_SECONDS = 1.2
# Progress edits share the group's allowance with every other topic (see
# telegram_io). Each topic edits at most this often, and less when several
# topics work at once.
PROGRESS_SECONDS = 5.0
# Hermes refreshes "typing…" every 2s. Telegram shows it for about 5s, so 4s
# keeps it on without a gap.
TYPING_SECONDS = 4.0
# A message that starts with this interrupts the current turn instead of
# waiting for it. A command cannot do this for a photo caption.
INTERRUPT_PREFIX = "!"
SCHEDULE_CHECK_SECONDS = 30
# Chrome housekeeping, formerly a Hermes cron job. The script only closes idle,
# unprotected tabs and skips while Claude works.
TAB_CLEANUP = Path("/workspace/src/container/chrome-tab-cleanup.py")
# Hermes's environment has the script's websockets dependency.
TAB_CLEANUP_PYTHON = "/opt/hermes/.venv/bin/python"
TAB_CLEANUP_SECONDS = 12 * 3600
TAB_CLEANUP_TIMEOUT = 600
# Hermes's polling health check: a queue of updates that Telegram holds on two
# probes in a row, or three failed probes, means a stuck poll. The bridge then
# exits, and the launcher starts it again.
HEALTH_SECONDS = 90
HEALTH_TIMEOUT = 15
EXIT_STUCK = 75
PHOTO_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
PHOTO_LIMIT = 10 * 1024 * 1024
# Bots can download files up to 20 MB.
DOWNLOAD_LIMIT = 20 * 1024 * 1024
# The state.json key of a topic's Codex thread.
CODEX_KEY = "codex_thread_id"
# The state.json key of a topic's own default agent, set by /codex and /claude.
AGENT_KEY = "agent"


def uses_codex(bridge, folder: str) -> bool:
    """Whether messages without a prefix go to Codex in this topic: its own
    choice from /codex or /claude, else DEFAULT_AGENT."""
    choice = bridge.state.session(folder, AGENT_KEY)
    return choice == "codex" if choice else bridge.cfg.default_codex

COMMANDS = [
    BotCommand("new", "Start a new conversation in this topic"),
    BotCommand("stop", "Interrupt the current turn"),
    BotCommand("codex", "Send this topic's messages to Codex"),
    BotCommand("claude", "Send this topic's messages to Claude"),
    BotCommand("status", "Show this topic's folder and session"),
    BotCommand("add", "Create a topic for a project folder"),
    BotCommand("link", "Link this topic to a project folder"),
]


def describe_tool(name: str, args: dict, cwd: Path) -> str:
    def short(value: object, size: int = 70) -> str:
        text = str(value).strip().splitlines()[0] if str(value).strip() else ""
        return text if len(text) <= size else text[: size - 1] + "…"

    def rel(path: object) -> str:
        try:
            return str(Path(str(path)).relative_to(cwd))
        except ValueError:
            return str(path)

    # Status and queue notices go to the group. Commands, signed URLs and
    # search patterns can all contain credentials or private content.
    if name in {"Bash", "Grep", "Glob", "WebFetch", "WebSearch", "Task", "Agent"}:
        return name
    if name in {"Read", "Edit", "Write", "NotebookEdit"}:
        return f"{name} {short(rel(args.get('file_path') or args.get('notebook_path', '')))}"
    if name.startswith("mcp__"):
        _, server, tool_name = (name.split("__", 2) + [""])[:3]
        return f"{server}.{tool_name}"
    return name


def message_parts(message: Message) -> list[str]:
    """What a message holds, for the log. Never its text."""
    names = (
        "text", "caption", "photo", "document", "video", "audio", "voice", "video_note",
        "animation", "sticker", "story", "paid_media", "external_reply", "media_group_id",
    )
    return [name for name in names if getattr(message, name, None)]


def split_interrupt(text: str) -> tuple[str, bool]:
    """Remove a leading INTERRUPT_PREFIX. Returns the rest and whether it was there."""
    stripped = text.lstrip()
    if stripped.startswith(INTERRUPT_PREFIX):
        return stripped[len(INTERRUPT_PREFIX):].lstrip(), True
    return text, False


def elapsed_text(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}m {seconds % 60:02d}s"


def waiting_text(count: int) -> str:
    return "1 message" if count == 1 else f"{count} messages"


class Progress:
    """One status message per turn, edited as Claude works, deleted at the end.

    Hermes keeps "typing…" on for the whole turn, so the topic shows work even
    when the status message is out of view. After a sent file pushes the status
    message up, it is posted again below.

    Every call is interim: it is skipped when the group's allowance is low, so
    progress never delays a reply.
    """

    def __init__(self, bridge: Bridge, thread_id: int | None, reply_to: int, cwd: Path, waiting: Callable[[], int] = lambda: 0, label: str = "Working"):
        self.bridge = bridge
        self.label = label
        self.thread_id, self.reply_to, self.cwd = thread_id, reply_to, cwd
        self.waiting = waiting
        self.started = time.monotonic()
        self.steps: list[str] = []
        self.note = ""
        self.message: Message | None = None
        # Earlier status messages that a repost replaced but could not delete.
        self.stale: list[Message] = []
        self.repost = False
        self.gone = False
        self.shown = ""
        self.task: asyncio.Task | None = None
        self.next_edit = 0.0
        self.next_typing = 0.0

    def tool(self, name: str, args: dict) -> None:
        self.steps = (self.steps + [describe_tool(name, args, self.cwd)])[-6:]

    def text(self, text: str) -> None:
        lines = [line for line in text.strip().splitlines() if line.strip()]
        if lines:
            self.note = lines[-1][:200]

    def bump(self) -> None:
        """Post the status again below a file that Claude sent."""
        self.repost = True
        self.next_edit = 0.0

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    @property
    def current(self) -> str:
        return self.steps[-1] if self.steps else ""

    def render(self) -> str:
        parts = [f"⏳ {self.label} · {elapsed_text(self.elapsed)}"]
        if self.note:
            parts.append(f"💬 {self.note}")
        if self.steps:
            parts.append("\n".join(f"• {step}" for step in self.steps))
        if waiting := self.waiting():
            parts.append(f"📥 {waiting_text(waiting)} waiting. Start a message with {INTERRUPT_PREFIX} to interrupt.")
        return "\n\n".join(parts)

    def interval(self) -> float:
        working = sum(1 for topic in self.bridge.topics.values() if topic.progress is not None or topic.codex_progress is not None)
        return max(PROGRESS_SECONDS, 3.0 * working)

    async def start(self) -> None:
        self.task = asyncio.create_task(self._loop())

    async def _update(self) -> None:
        out, cfg = self.bridge.out, self.bridge.cfg
        text = self.render()
        if self.message is None or self.repost:
            # Reply to the user's message only the first time. A repost sits
            # below the sent files, and a quote would point back up.
            reply = ReplyParameters(self.reply_to, allow_sending_without_reply=True) if self.reply_to and self.message is None else None
            message = await out.interim(
                out.bot.send_message, cfg.chat_id, text, message_thread_id=self.thread_id,
                reply_parameters=reply, disable_notification=True,
            )
            if self.message is not None:
                self.stale.append(self.message)
            self.message, self.repost = message, False
        elif text != self.shown:
            await out.interim(self.message.edit_text, text)
        self.shown = text

    async def _typing(self) -> None:
        """Hermes's typing refresh. It skips a flood cooldown and joins it on a
        flood error, so that it never makes the penalty longer."""
        out = self.bridge.out
        if time.monotonic() < out.flood_until:
            return
        try:
            await asyncio.wait_for(out.bot.send_chat_action(
                self.bridge.cfg.chat_id, ChatAction.TYPING, message_thread_id=self.thread_id,
            ), 3.0)
        except RetryAfter as exc:
            out._flooded(exc)
        except (TelegramError, asyncio.TimeoutError) as exc:
            log.debug("Typing indicator failed: %s", exc)

    async def _loop(self) -> None:
        while not self.gone:
            if time.monotonic() >= self.next_typing:
                self.next_typing = time.monotonic() + TYPING_SECONDS
                await self._typing()
            if self.stale:
                try:
                    await self.bridge.out.interim(self.stale[0].delete)
                    self.stale.pop(0)
                except Skipped:
                    pass
                except TelegramError:
                    self.stale.pop(0)
            if time.monotonic() >= self.next_edit:
                try:
                    await self._update()
                    self.next_edit = time.monotonic() + self.interval()
                except Skipped:
                    pass
                except BadRequest as exc:
                    if "not found" in str(exc).lower():
                        # The user deleted it. Stop editing.
                        self.gone = True
                    log.debug("Progress update failed: %s", exc)
                except TelegramError as exc:
                    log.debug("Progress update failed: %s", exc)
            await asyncio.sleep(1.0)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass

    async def delete(self) -> None:
        """Called after the reply, so that the reply never waits for it."""
        messages = self.stale + ([self.message] if self.message and not self.gone else [])
        for message in messages:
            try:
                await self.bridge.out.send(message.delete)
            except TelegramError:
                pass


class Topic:
    def __init__(self, bridge: Bridge, folder: str):
        self.bridge = bridge
        self.folder = folder
        self.pending: list[str] = []
        self.last_message_id = 0
        self.last_arrival = 0.0
        self.worker: asyncio.Task | None = None
        self.client = None
        self.stopping = False
        # A message that started with INTERRUPT_PREFIX stops the current turn.
        self.interrupting = False
        self.urgent = False
        self.progress: Progress | None = None
        # The one "queued" notice for the messages that wait for this turn.
        self.notice: Message | None = None
        self.notice_lock = asyncio.Lock()
        self.reply_to = 0
        # Background tasks keep the session open after the reply. While it
        # waits for them, a new message goes to the same session.
        self.holding = False
        self.ending = False
        self.wake = asyncio.Event()
        self.background_tasks: list[str] = []
        # Messages that start with "codex:" run in the Codex CLI, one at a
        # time, next to Claude's turns.
        self.codex_pending: list[str] = []
        self.codex_message_id = 0
        self.codex_arrival = 0.0
        self.codex_worker: asyncio.Task | None = None
        self.codex_process: asyncio.subprocess.Process | None = None
        self.codex_progress: Progress | None = None
        self.codex_stopping = False

    @property
    def path(self) -> Path:
        return self.bridge.cfg.projects_root / self.folder

    @property
    def thread_id(self) -> int | None:
        return self.bridge.state.thread_for(self.folder)

    @property
    def busy(self) -> bool:
        return self.worker is not None and not self.worker.done()

    @property
    def codex_busy(self) -> bool:
        return self.codex_worker is not None and not self.codex_worker.done()

    def submit(self, text: str, message_id: int, urgent: bool = False) -> None:
        rest, to_codex = codex.route(text, uses_codex(self.bridge, self.folder))
        if to_codex:
            self.codex_pending.append(rest)
            self.codex_message_id = message_id
            self.codex_arrival = time.monotonic()
            if not self.codex_busy:
                self.codex_worker = asyncio.create_task(self._codex_work())
            return
        self.pending.append(rest)
        self.last_message_id = message_id
        self.last_arrival = time.monotonic()
        if not self.busy:
            self.worker = asyncio.create_task(self._work())
            return
        if self.holding:
            self.wake.set()
            return
        if urgent and not self.interrupting:
            self.interrupting = self.urgent = True
            if self.client is not None:
                self.bridge.background(self.client.interrupt())
            # Otherwise set_client interrupts the turn when Claude starts.
        if message_id:
            self.bridge.background(self._show_notice(message_id))

    def notice_text(self) -> str:
        if self.interrupting:
            return "⏭ Interrupting the current turn. Your message runs next."
        progress = self.progress
        where = f"{elapsed_text(progress.elapsed)}" if progress else "starting"
        if progress and progress.current:
            where += f", now: {progress.current}"
        return (
            f"⏳ Queued ({waiting_text(len(self.pending))}). I am still on your earlier message ({where}). "
            f"This runs when that finishes.\n\n"
            f"Start a message with {INTERRUPT_PREFIX} to interrupt instead. /stop cancels everything."
        )

    async def _show_notice(self, message_id: int) -> None:
        """Hermes's busy reply. Later messages in the same wait edit it, so an
        album gets one notice."""
        out, cfg = self.bridge.out, self.bridge.cfg
        async with self.notice_lock:
            if not self.pending:
                return  # The turn for these messages has already started.
            text = self.notice_text()
            try:
                if self.notice is None:
                    self.notice = await out.send(
                        out.bot.send_message, cfg.chat_id, text, message_thread_id=self.thread_id,
                        reply_parameters=ReplyParameters(message_id, allow_sending_without_reply=True),
                        disable_notification=True,
                    )
                elif self.notice.text != text:
                    self.notice = await out.interim(self.notice.edit_text, text) or self.notice
            except (Skipped, TelegramError) as exc:
                log.debug("Queued notice failed: %s", exc)

    async def _clear_notice(self) -> None:
        async with self.notice_lock:
            notice, self.notice = self.notice, None
        if notice is not None:
            try:
                await self.bridge.out.send(notice.delete)
            except TelegramError:
                pass

    async def stop(self) -> tuple[bool, int]:
        """Interrupt the turn and drop waiting messages. Returns whether a turn
        ran, and how many messages were dropped."""
        dropped = len(self.pending) + len(self.codex_pending)
        self.pending.clear()
        self.codex_pending.clear()
        self.interrupting = self.urgent = False
        self.bridge.background(self._clear_notice())
        codex_ran = self.codex_process is not None
        if codex_ran:
            self.codex_stopping = True
            self.bridge.background(codex.stop(self.codex_process))
        if self.client is None:
            return codex_ran, dropped
        self.stopping = self.ending = True
        self.wake.set()
        if not self.holding:
            await self.client.interrupt()
        return True, dropped

    def _take(self) -> str:
        prompt = "\n\n".join(self.pending)
        if self.urgent:
            prompt = "[The user interrupted your previous turn to send this.]\n\n" + prompt
        self.pending.clear()
        self.interrupting = self.urgent = False
        self.bridge.background(self._clear_notice())
        return prompt

    async def _work(self) -> None:
        while self.pending:
            while (wait := QUIET_SECONDS - (time.monotonic() - self.last_arrival)) > 0:
                await asyncio.sleep(wait)
            try:
                await self._turn(self._take(), self.last_message_id)
            except Exception:
                log.exception("Turn failed in %s", self.folder)

    async def _codex_work(self) -> None:
        while self.codex_pending:
            while (wait := QUIET_SECONDS - (time.monotonic() - self.codex_arrival)) > 0:
                await asyncio.sleep(wait)
            prompt = "\n\n".join(self.codex_pending)
            self.codex_pending.clear()
            try:
                await self._codex_turn(prompt, self.codex_message_id)
            except Exception:
                log.exception("Codex turn failed in %s", self.folder)

    async def _codex_turn(self, prompt: str, reply_to: int) -> None:
        bridge, state = self.bridge, self.bridge.state
        self.codex_stopping = False
        progress = self.codex_progress = Progress(
            bridge, self.thread_id, reply_to, self.path, waiting=lambda: len(self.codex_pending), label="Codex working",
        )
        await progress.start()

        def set_process(proc) -> None:
            self.codex_process = proc

        try:
            result = await codex.run_turn(
                topic=self.folder, folder=self.path, prompt=prompt,
                thread_id=state.session(self.folder, CODEX_KEY),
                on_thread=lambda thread: state.set_session(self.folder, thread, CODEX_KEY),
                on_text=progress.text, on_tool=progress.tool, on_process=set_process,
                model=bridge.cfg.codex_model, effort=bridge.cfg.codex_effort,
            )
        except Exception as exc:
            log.exception("Codex failed in %s", self.folder)
            result = runner.Result(is_error=True, errors=[str(exc) or type(exc).__name__])
        self.codex_progress = None
        await progress.stop()
        text, files = codex.split_files(result.text)
        problems = await self._send_codex_files(files)
        if self.codex_stopping:
            text = (text + "\n\n" if text else "") + "⏹ Stopped."
        elif result.is_error or result.interrupted:
            detail = "\n".join(result.errors) or ("it ended before it finished" if result.interrupted else "unknown error")
            text = (text + "\n\n" if text else "") + f"⚠️ Codex failed: {detail[:1500]}"
        text = "\n\n".join(filter(None, [text, *problems])) or "Sent."
        await bridge.outbox.reply(self.thread_id, f"**Codex**\n\n{text}", reply_to)
        await progress.delete()

    async def _send_codex_files(self, files: list[Path]) -> list[str]:
        """Send the files that Codex named. Returns a line for each that failed."""
        problems = []
        for path in files:
            problem = runner.upload_problem(path)
            if not problem:
                try:
                    await self.bridge.send_file(self.thread_id, path, "")
                    continue
                except Exception as exc:
                    problem = f"Telegram rejected it: {exc}"
            log.warning("Could not send %s from Codex in %s: %s", path, self.folder, problem)
            problems.append(f"⚠️ Could not send {path}: {problem}")
        return problems

    async def _begin(self, reply_to: int) -> None:
        self.reply_to = reply_to
        self.progress = Progress(self.bridge, self.thread_id, reply_to, self.path, waiting=lambda: len(self.pending))
        await self.progress.start()

    # runner.Hold: the session that background tasks keep open.

    async def reply(self, result: runner.Result) -> None:
        await self._deliver(result)

    async def note(self, result: runner.Result) -> None:
        text = result.text.strip()
        if result.is_error:
            detail = "\n".join(result.errors) or "unknown error"
            text = (text + "\n\n" if text else "") + f"⚠️ Background work: {detail[:1500]}"
        if text:
            await self.bridge.outbox.reply(self.thread_id, text, 0)

    async def follow_up(self) -> str | None:
        self.holding = True
        try:
            while not self.ending:
                if not self.pending:
                    self.wake.clear()
                    await self.wake.wait()
                elif (wait := QUIET_SECONDS - (time.monotonic() - self.last_arrival)) > 0:
                    await asyncio.sleep(wait)
                else:
                    break
            if self.ending:
                return None
        finally:
            self.holding = False
        self.stopping = False
        prompt = self._take()
        await self._begin(self.last_message_id)
        return prompt

    def tasks(self, running: list[str]) -> None:
        self.background_tasks = running

    async def _turn(self, prompt: str, reply_to: int) -> None:
        bridge, state, cfg = self.bridge, self.bridge.state, self.bridge.cfg
        thread_id = self.thread_id
        self.stopping = self.ending = False
        await self._begin(reply_to)

        async def send_file(path: Path, caption: str) -> str:
            result = await bridge.send_file(thread_id, path, caption)
            if self.progress:
                self.progress.bump()
            return result

        def set_client(client) -> None:
            self.client = client
            if client is not None and self.interrupting:
                bridge.background(client.interrupt())

        def on_text(text: str) -> None:
            if self.progress:
                self.progress.text(text)

        def on_tool(name: str, args: dict) -> None:
            if self.progress:
                self.progress.tool(name, args)

        try:
            result = await runner.run_turn(
                topic=self.folder, folder=self.path, prompt=prompt,
                session_id=state.session(self.folder), model=cfg.model, effort=cfg.effort, send_file=send_file,
                schedule=bridge.schedule,
                on_session=lambda sid: state.set_session(self.folder, sid),
                on_text=on_text, on_tool=on_tool, on_client=set_client, hold=self,
            )
        except Exception as exc:
            log.exception("Claude failed in %s", self.folder)
            result = runner.Result(is_error=True, errors=[str(exc) or type(exc).__name__])
        left, self.background_tasks = self.background_tasks, []
        if result is not None:
            await self._deliver(result)
        elif self.progress:
            await self._deliver(runner.Result(interrupted=True))
        if self.ending and left:
            await bridge.outbox.reply(thread_id, "⏹ Stopped the background work: " + "; ".join(left), 0)

    async def _deliver(self, result: runner.Result) -> None:
        """Post the answer to the message in self.reply_to, then remove its progress."""
        progress, self.progress = self.progress, None
        if progress:
            await progress.stop()
        text = result.text.strip()
        if self.stopping:
            text = (text + "\n\n" if text else "") + "⏹ Stopped."
        elif self.interrupting:
            text = (text + "\n\n" if text else "") + "⏭ Interrupted for your newer message."
        elif result.is_error:
            detail = "\n".join(result.errors) or "unknown error"
            text = (text + "\n\n" if text else "") + f"⚠️ Claude failed: {detail[:1500]}"
        elif result.interrupted:
            text = (text + "\n\n" if text else "") + "⚠️ The turn ended before Claude confirmed completion."
        if not text:
            # A clean turn with no final message (often a background-task
            # notification that needed no answer). Say nothing rather than post
            # filler. Error, stop, interrupt, and cut-off turns set text above,
            # so they still report.
            log.info("No final reply in %s; sending nothing", self.folder)
            if progress:
                await progress.delete()
            return
        await self.bridge.outbox.reply(self.thread_id, text, self.reply_to)
        if progress:
            await progress.delete()


class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        cfg.home.mkdir(parents=True, exist_ok=True)
        (cfg.projects_root / cfg.general_folder).mkdir(parents=True, exist_ok=True)
        self.state = State(cfg.state_path, cfg.general_folder)
        self.schedule = Schedule(cfg.home / "schedule.json")
        self.topics: dict[str, Topic] = {}
        self.tasks: set[asyncio.Task] = set()
        self.app = (
            Application.builder().token(cfg.token)
            # Hermes's client settings. PTB's defaults (5s, pool timeout 1s)
            # fail under load.
            .connect_timeout(10).read_timeout(20).write_timeout(20).pool_timeout(8)
            .media_write_timeout(60).connection_pool_size(64)
            .get_updates_read_timeout(30).get_updates_connection_pool_size(2)
            .post_init(self._post_init).post_stop(self._post_stop)
            .build()
        )
        self.out = Outbound(self.app.bot, cfg.chat_id)
        self.outbox = Outbox(cfg.home / "outbox.json", self.out, self.topic_name)
        self.seen_path = cfg.home / "last_update"
        self.last_update = int(self.seen_path.read_text()) if self.seen_path.exists() else 0
        self.app.add_handler(TypeHandler(Update, self.admit), group=-1)
        allowed = filters.Chat(cfg.chat_id) & filters.User(list(cfg.allowed_users))
        for name, handler in [
            ("new", self.cmd_new), ("stop", self.cmd_stop), ("status", self.cmd_status),
            ("codex", self.cmd_codex), ("claude", self.cmd_claude),
            ("add", self.cmd_add), ("link", self.cmd_link),
        ]:
            self.app.add_handler(CommandHandler(name, handler, filters=allowed))
        content = filters.TEXT | filters.CAPTION | filters.PHOTO | filters.Document.ALL | filters.VIDEO | filters.AUDIO | filters.VOICE | filters.Sticker.ALL
        self.app.add_handler(MessageHandler(allowed & content & ~filters.COMMAND & ~filters.UpdateType.EDITED, self.on_message))
        dm = filters.ChatType.PRIVATE & filters.User(list(cfg.allowed_users))
        self.app.add_handler(MessageHandler(dm, self.on_private))
        self.app.add_error_handler(self.on_error)

    async def admit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Drop updates that Telegram sends again after a crash or restart."""
        if update.update_id <= self.last_update:
            log.info("Skipping repeated update %s", update.update_id)
            raise ApplicationHandlerStop
        self.last_update = update.update_id
        self.seen_path.write_text(str(update.update_id))
        if message := update.effective_message:
            log.info(
                "Update %s: chat=%s thread=%s user=%s message=%s has=%s quoted=%s",
                update.update_id, message.chat_id, self.thread_of(message), message.from_user and message.from_user.id,
                message.message_id, message_parts(message), message.reply_to_message and message_parts(message.reply_to_message),
            )

    def background(self, coro) -> None:
        """Keep a reference so the task is not garbage collected mid-run."""
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def topic_name(self, thread_id: int | None) -> str:
        return self.state.folder_for_thread(thread_id) or str(thread_id)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        if isinstance(context.error, NetworkError):
            log.warning("Telegram network error: %s", context.error)
        else:
            log.error("Unhandled error", exc_info=context.error)

    def share_history(self, folder: str) -> None:
        path = self.cfg.projects_root / folder
        if not path.is_dir():
            log.warning("Topic folder %s is missing", path)
            return
        try:
            log.info(sessions.link(path, origin="container"))
        except OSError:
            log.exception("Could not move the Claude history of %s into the project", folder)

    async def _post_init(self, app: Application) -> None:
        for folder in self.state.topics:
            self.share_history(folder)
        await app.bot.set_my_commands(COMMANDS)
        for job in (self.outbox.run(), self._run_schedule(), self._watch_polling(), self._clean_tabs()):
            self.background(job)
        self._resume_interrupted()
        log.info(
            "Bridge ready: %d topics, %d scheduled turns, %d replies to resend",
            len(self.state.topics), len(self.schedule.jobs), len(self.outbox.rows),
        )

    @property
    def interrupted_path(self) -> Path:
        return self.cfg.home / "interrupted.json"

    async def _post_stop(self, app: Application) -> None:
        """Tell busy topics that their turn stops, and keep queued messages."""
        saved = {}
        for topic in self.topics.values():
            if topic.codex_process is not None:
                await codex.stop(topic.codex_process)
            if topic.busy or topic.pending or topic.codex_busy or topic.codex_pending:
                pending = [f"{codex.CLAUDE_PREFIX} {text}" for text in topic.pending] + [f"{codex.PREFIX} {text}" for text in topic.codex_pending]
                saved[topic.folder] = {"pending": pending, "reply_to": topic.last_message_id or topic.codex_message_id}
        if not saved:
            return
        self.interrupted_path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
        note = "⚠️ The bridge is restarting, so this turn stops here. Send \"continue\" when it is back. Messages that were waiting will run after the restart."
        for folder in saved:
            try:
                await asyncio.wait_for(self.out.send(
                    app.bot.send_message, self.cfg.chat_id, note, message_thread_id=self.state.thread_for(folder),
                ), 10)
            except Exception as exc:
                log.warning("Could not post the restart notice in %s: %s", folder, exc)

    def _resume_interrupted(self) -> None:
        if not self.interrupted_path.exists():
            return
        saved = json.loads(self.interrupted_path.read_text(encoding="utf-8"))
        self.interrupted_path.unlink()
        for folder, entry in saved.items():
            if entry.get("pending") and (folder == self.cfg.general_folder or self.state.thread_for(folder) is not None):
                log.info("Resubmitting %d waiting messages in %s", len(entry["pending"]), folder)
                topic = self.topics.setdefault(folder, Topic(self, folder))
                for text in entry["pending"]:
                    topic.submit(text, entry.get("reply_to") or 0)

    async def _watch_polling(self) -> None:
        held = failures = 0
        while True:
            await asyncio.sleep(HEALTH_SECONDS)
            try:
                await asyncio.wait_for(self.app.bot.get_me(), HEALTH_TIMEOUT)
                info = await asyncio.wait_for(self.app.bot.get_webhook_info(), HEALTH_TIMEOUT)
                failures = 0
                held = held + 1 if info.pending_update_count else 0
            except (TelegramError, asyncio.TimeoutError) as exc:
                failures += 1
                log.warning("Telegram health check failed (%d): %s", failures, exc)
            if held >= 2 or failures >= 3:
                log.error("Polling looks stuck (held=%d, failures=%d). Exiting so the launcher restarts the bridge", held, failures)
                os._exit(EXIT_STUCK)

    async def _run_schedule(self) -> None:
        while True:
            for job in self.schedule.take_due():
                folder = job["folder"]
                if folder != self.cfg.general_folder and self.state.thread_for(folder) is None:
                    log.warning("Scheduled job %s dropped: %s has no topic", job["id"], folder)
                    continue
                created = datetime.fromisoformat(job["created"]).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                log.info("Running scheduled job %s in %s", job["id"], folder)
                topic = self.topics.setdefault(folder, Topic(self, folder))
                topic.submit(f"[Scheduled turn {job['id']}, set on {created}]\n{job['prompt']}", 0)
            await asyncio.sleep(SCHEDULE_CHECK_SECONDS)

    async def _clean_tabs(self) -> None:
        stamp = self.cfg.home / "tab-cleanup-last"
        while True:
            last = float(stamp.read_text()) if stamp.exists() else 0.0
            wait = last + TAB_CLEANUP_SECONDS - time.time()
            if wait > 0:
                await asyncio.sleep(min(wait, 600))
                continue
            stamp.write_text(str(time.time()))
            if not TAB_CLEANUP.exists():
                continue
            try:
                proc = await asyncio.create_subprocess_exec(
                    TAB_CLEANUP_PYTHON, str(TAB_CLEANUP),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                output, _ = await asyncio.wait_for(proc.communicate(), TAB_CLEANUP_TIMEOUT)
                log.info("Chrome tab cleanup exited %s %s", proc.returncode, output.decode(errors="replace").strip()[-300:])
            except asyncio.TimeoutError:
                proc.kill()
                log.warning("Chrome tab cleanup timed out")
            except OSError as exc:
                log.warning("Chrome tab cleanup failed: %s", exc)

    def run(self) -> None:
        self.app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1)

    # Routing

    @staticmethod
    def thread_of(message: Message) -> int | None:
        return message.message_thread_id if message.is_topic_message else None

    def topic_for(self, message: Message) -> Topic | None:
        folder = self.state.folder_for_thread(self.thread_of(message))
        if folder is None:
            return None
        return self.topics.setdefault(folder, Topic(self, folder))

    async def reply(self, message: Message, text: str) -> None:
        try:
            await self.out.send(message.reply_text, text, do_quote=True)
        except TelegramError as exc:
            log.warning("Could not reply: %s", exc)

    # Delivery

    async def send_file(self, thread_id: int | None, path: Path, caption: str) -> str:
        caption = caption[:1000] or None
        if path.suffix.lower() in PHOTO_SUFFIXES and path.stat().st_size <= PHOTO_LIMIT:
            try:
                # A Path, not an open handle, so that a retry uploads the whole file again.
                await self.out.send(self.app.bot.send_photo, self.cfg.chat_id, path, caption=caption, message_thread_id=thread_id, deadline=MEDIA_DEADLINE)
                return f"Sent {path.name} as a photo."
            except BadRequest as exc:
                log.info("Photo rejected (%s); sending as a document", exc)
        await self.out.send(self.app.bot.send_document, self.cfg.chat_id, path, caption=caption, message_thread_id=thread_id, filename=path.name, deadline=MEDIA_DEADLINE)
        return f"Sent {path.name} as a document."

    # Incoming

    async def collect(self, message: Message, topic: Topic) -> tuple[str, bool]:
        """Return the prompt text, and whether the message asks to interrupt."""
        parts = []
        quoted = message.reply_to_message
        if quoted and not quoted.forum_topic_created and quoted.message_id != message.message_thread_id:
            quoted_text = quoted.text or quoted.caption
            if quoted_text:
                parts.append(f"[Replying to: {quoted_text[:1500]}]")
        body, urgent = split_interrupt(message.text or message.caption or "")
        body, to_codex = codex.route(body, uses_codex(self, topic.folder))
        if body:
            parts.append(body)
        attachment = message.document or message.video or message.audio or message.voice or message.sticker
        if message.photo:
            attachment, name = message.photo[-1], f"photo-{message.message_id}.jpg"
        elif message.sticker:
            # Telegram can turn an image into a sticker, so it counts as an image.
            kind = "webm" if message.sticker.is_video else "tgs" if message.sticker.is_animated else "webp"
            name = f"sticker-{message.message_id}.{kind}"
        elif attachment:
            name = getattr(attachment, "file_name", None) or f"{type(attachment).__name__.lower()}-{message.message_id}"
        if attachment and (getattr(attachment, "file_size", 0) or 0) > DOWNLOAD_LIMIT:
            parts.append(f"[The user sent {name}, but it is over the 20 MB limit for bots, so it was not downloaded.]")
        elif attachment:
            inbox = self.cfg.inbox / topic.folder
            inbox.mkdir(parents=True, exist_ok=True)
            target = inbox / f"{message.message_id}-{re.sub(r'[^A-Za-z0-9._-]', '_', name)}"
            try:
                await (await attachment.get_file()).download_to_drive(target)
                parts.append(f"[Attached file: {target}]")
            except TelegramError as exc:
                parts.append(f"[An attachment could not be downloaded: {exc}]")
        if not parts:
            return "", False
        if to_codex:
            # "!" interrupts Claude's turn, so it does not apply to Codex.
            return f"{codex.PREFIX} " + "\n".join(parts), False
        return f"{codex.CLAUDE_PREFIX} " + "\n".join(parts), urgent

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        topic = self.topic_for(message)
        if topic is None:
            await self.reply(message, "This topic is not linked to a folder. Send /link <folder>.")
            return
        text, urgent = await self.collect(message, topic)
        if text.strip():
            topic.submit(text, message.message_id, urgent=urgent)

    async def on_private(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.reply(update.effective_message, "Write to me in a topic of the configured Telegram group.")

    # Commands

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        topic = self.topic_for(message)
        if topic is None:
            await self.reply(message, "This topic is not linked to a folder.")
        elif topic.holding:
            await self.reply(message, f"Background work still runs here: {'; '.join(topic.background_tasks)}. Send /stop to end it first.")
        elif topic.busy:
            await self.reply(message, "Claude is still working. Send /stop first.")
        elif topic.codex_busy:
            await self.reply(message, "Codex is still working. Send /stop first.")
        else:
            self.state.set_session(topic.folder, None)
            self.state.set_session(topic.folder, None, CODEX_KEY)
            await self.reply(message, f"New conversation in {topic.folder}, for Claude and Codex.")

    async def cmd_codex(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.choose_agent(update.effective_message, "codex")

    async def cmd_claude(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.choose_agent(update.effective_message, "claude")

    async def choose_agent(self, message: Message, agent: str) -> None:
        topic = self.topic_for(message)
        if topic is None:
            await self.reply(message, "This topic is not linked to a folder.")
            return
        to_codex = agent == "codex"
        # The topic's own choice is kept only when it differs from DEFAULT_AGENT.
        self.state.set_session(topic.folder, agent if to_codex != self.cfg.default_codex else None, AGENT_KEY)
        if to_codex:
            model = f"{self.cfg.codex_model or 'the Codex default'}, effort {self.cfg.codex_effort or 'default'}"
            note = f"Messages in this topic now go to Codex ({model}). Start one with claude: to ask Claude once. /claude switches back."
        else:
            model = f"{self.cfg.model or 'the Claude default'}, effort {self.cfg.effort or 'default'}"
            note = f"Messages in this topic now go to Claude ({model}). Start one with codex: to ask Codex once. /codex switches."
        await self.reply(message, note)

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        topic = self.topic_for(message)
        if topic is None:
            await self.reply(message, "Nothing is running.")
            return
        running, dropped = await topic.stop()
        dropped_note = f" {waiting_text(dropped)} that waited will not run." if dropped else ""
        if running:
            await self.reply(message, f"⏹ Stopping.{dropped_note}")
        else:
            await self.reply(message, f"Nothing is running.{dropped_note}")

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        topic = self.topic_for(message)
        if topic is None:
            await self.reply(message, "This topic is not linked to a folder.")
            return
        session = self.state.session(topic.folder) or "none (the next message starts one)"
        state = "idle"
        if topic.holding:
            state = f"waiting for background work: {'; '.join(topic.background_tasks)}"
        elif topic.busy:
            progress = topic.progress
            state = f"working for {elapsed_text(progress.elapsed)}" if progress else "starting"
            if progress and progress.current:
                state += f", now: {progress.current}"
        codex_state = "idle"
        if topic.codex_busy:
            progress = topic.codex_progress
            codex_state = f"working for {elapsed_text(progress.elapsed)}" if progress else "starting"
            if progress and progress.current:
                codex_state += f", now: {progress.current}"
        waiting = len(topic.pending) + len(topic.codex_pending)
        await self.reply(message, "\n".join([
            f"Folder: {topic.path}",
            f"Session: {session}",
            f"Messages go to: {'Codex (/claude switches, claude: for one message)' if uses_codex(self, topic.folder) else 'Claude (/codex switches, codex: for one message)'}",
            f"Model: {self.cfg.model or 'from Claude settings'}, effort {self.cfg.effort or 'default'}",
            f"State: {state}",
            f"Codex: {self.cfg.codex_model or 'from Codex config'}, effort {self.cfg.codex_effort or 'default'}, {codex_state}, thread {self.state.session(topic.folder, CODEX_KEY) or 'none yet'}",
            f"Waiting: {waiting_text(waiting) if waiting else 'nothing'}",
        ]))

    def folder_arg(self, context: ContextTypes.DEFAULT_TYPE) -> tuple[str | None, str | None]:
        folder = " ".join(context.args or []).strip().strip("/")
        if not folder:
            return None, "Give a folder name under the projects root."
        path = (self.cfg.projects_root / folder).resolve()
        if not path.is_dir() or path.parent != self.cfg.projects_root.resolve():
            return None, f"No folder named {folder} in {self.cfg.projects_root}."
        if folder == self.cfg.general_folder:
            return None, f"{folder} always uses the General topic."
        return path.name, None

    async def cmd_add(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        folder, problem = self.folder_arg(context)
        if problem:
            await self.reply(message, problem)
            return
        if self.state.thread_for(folder):
            await self.reply(message, f"{folder} already has a topic.")
            return
        topic = await self.out.send(self.app.bot.create_forum_topic, self.cfg.chat_id, folder)
        self.state.link(folder, topic.message_thread_id)
        self.share_history(folder)
        await self.out.send(self.app.bot.send_message, self.cfg.chat_id, f"This topic works in {self.cfg.projects_root / folder}. Use /status to check the agent.", message_thread_id=topic.message_thread_id)
        await self.reply(message, f"Created the {folder} topic.")

    async def cmd_link(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        thread_id = self.thread_of(message)
        if thread_id is None:
            await self.reply(message, "The General topic always uses the general folder.")
            return
        folder, problem = self.folder_arg(context)
        if problem:
            await self.reply(message, problem)
            return
        old = self.state.folder_for_thread(thread_id)
        if old and old in self.topics and self.topics[old].busy:
            await self.reply(message, "Claude is still working here. Send /stop first.")
            return
        self.state.link(folder, thread_id)
        self.share_history(folder)
        await self.reply(message, f"This topic now runs in {self.cfg.projects_root / folder}.")
