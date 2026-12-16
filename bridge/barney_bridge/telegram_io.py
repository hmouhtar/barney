"""Outbound Telegram traffic for the group, modeled on Hermes's Telegram adapter.

All topics share one rate allowance: Telegram allows about 20 messages a
minute in a group, and edits, deletes, and reactions count. So every call goes
through one `Outbound` per group:

- Calls are at least MIN_GAP apart, and at most WINDOW_CALLS go out in any
  60 seconds.
- Interim calls (progress edits, reactions) never wait. They are skipped when
  the group is busy, flooded, or near its budget, or when a reply is waiting.
- After a flood error the whole group cools down for the time Telegram asks.
  Nothing is sent to Telegram during the cooldown, because calls made during
  the penalty make it longer.
- A plain timeout is not retried: the message may have arrived, and a retry
  would post it twice.

Final replies go through `Outbox`. A reply is saved before it is sent, and
each part is removed once Telegram accepts it. A reply that cannot be sent now
is tried again later, also after a restart, and continues from the first part
that did not arrive.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from telegram import ReplyParameters
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from .telegram_format import split_markdown, to_html

log = logging.getLogger(__name__)

MIN_GAP = 1.0
WINDOW_SECONDS = 60.0
WINDOW_CALLS = 18
# Interim calls stop at this share of the window so that replies always fit.
INTERIM_WINDOW_CALLS = 10
FLOOD_MIN, FLOOD_MAX = 1.0, 300.0
# A send sleeps through a flood wait up to this long. A longer wait goes to the
# outbox, as Hermes does after a 97-minute wait once froze its gateway.
INLINE_WAIT_CAP = 60.0
NETWORK_RETRIES = 3
TEXT_DEADLINE, MEDIA_DEADLINE = 30.0, 300.0
TELEGRAM_LIMIT = 4096
EMPTY_REPLY = "⚠️ Claude ended this turn without a final reply. Completion is unconfirmed."

OUTBOX_ATTEMPTS = 3
OUTBOX_BACKOFF = (30.0, 120.0)
OUTBOX_FLOOD_CAP = 900.0


class Skipped(Exception):
    """An interim call was not made, to save the group's allowance."""


class Delayed(TelegramError):
    """The group is flooded for longer than a send may wait."""

    def __init__(self, wait: float):
        super().__init__(f"flood control for {wait:.0f}s")
        self.wait = wait


def wait_seconds(exc: RetryAfter) -> float:
    value = exc.retry_after
    return value.total_seconds() if hasattr(value, "total_seconds") else float(value)


def is_retryable_timeout(exc: TimedOut) -> bool:
    """Only a connect or pool timeout proves that nothing was sent."""
    cause = exc.__cause__ or exc.__context__
    return isinstance(cause, (httpx.ConnectTimeout, httpx.PoolTimeout))


def telegram_length(text: str) -> int:
    """Telegram counts UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def is_dead_chat(exc: TelegramError) -> bool:
    text = str(exc).lower()
    return isinstance(exc, Forbidden) or "chat not found" in text


def is_topic_gone(exc: TelegramError) -> bool:
    text = str(exc).lower()
    return "thread not found" in text or "topic_closed" in text or "topic_deleted" in text


def is_parse_error(exc: TelegramError) -> bool:
    text = str(exc).lower()
    return "parse entities" in text or "can't parse" in text or "unsupported start tag" in text


def render_parts(text: str) -> list[str]:
    """Split Markdown into parts whose HTML fits in one Telegram message."""
    parts: list[str] = []
    pending = split_markdown(text) or [EMPTY_REPLY]
    while pending:
        part = pending.pop(0)
        if telegram_length(to_html(part)) <= TELEGRAM_LIMIT or len(part) < 200:
            parts.append(part)
        else:
            pending[:0] = split_markdown(part, limit=max(len(part) // 2, 200))
    return parts


class Outbound:
    def __init__(self, bot, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id
        self.lock = asyncio.Lock()
        self.last_call = 0.0
        self.recent: deque[float] = deque()
        self.flood_until = 0.0
        self.waiting = 0

    def _prune(self, now: float) -> None:
        while self.recent and now - self.recent[0] >= WINDOW_SECONDS:
            self.recent.popleft()

    def _flooded(self, exc: RetryAfter) -> float:
        wait = min(max(wait_seconds(exc), FLOOD_MIN), FLOOD_MAX)
        self.flood_until = max(self.flood_until, time.monotonic() + wait)
        log.warning("Telegram flood control: the group cools down for %.0fs", wait)
        return wait

    def busy(self) -> bool:
        now = time.monotonic()
        self._prune(now)
        return (
            self.waiting > 0
            or self.lock.locked()
            or now < self.flood_until
            or now - self.last_call < MIN_GAP
            or len(self.recent) >= INTERIM_WINDOW_CALLS
        )

    async def _slot(self) -> None:
        """Wait, holding the lock, until a call may go out."""
        while True:
            now = time.monotonic()
            self._prune(now)
            wait = max(self.flood_until - now, self.last_call + MIN_GAP - now, 0.0)
            if len(self.recent) >= WINDOW_CALLS:
                wait = max(wait, self.recent[0] + WINDOW_SECONDS - now)
            if wait <= 0:
                break
            await asyncio.sleep(wait)
        now = time.monotonic()
        self.last_call = now
        self.recent.append(now)

    async def interim(self, call: Callable[..., Awaitable[Any]], *args, **kwargs) -> Any:
        """Make a call that may be dropped: never waits, never retries."""
        if self.busy():
            raise Skipped()
        async with self.lock:
            await self._slot()
            try:
                return await asyncio.wait_for(call(*args, **kwargs), TEXT_DEADLINE)
            except RetryAfter as exc:
                self._flooded(exc)
                raise Skipped() from exc
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return None
                raise

    async def send(self, call: Callable[..., Awaitable[Any]], *args, deadline: float = TEXT_DEADLINE, **kwargs) -> Any:
        """Make a call that must arrive. Waits for its turn and for short
        flood waits. Raises Delayed for long ones."""
        self.waiting += 1
        try:
            network_failures = 0
            while True:
                remaining = self.flood_until - time.monotonic()
                if remaining > INLINE_WAIT_CAP:
                    raise Delayed(remaining)
                async with self.lock:
                    await self._slot()
                    try:
                        return await asyncio.wait_for(call(*args, **kwargs), deadline)
                    except RetryAfter as exc:
                        wait = self._flooded(exc)
                        if wait > INLINE_WAIT_CAP:
                            raise Delayed(wait) from exc
                        continue
                    except TimedOut as exc:
                        if not is_retryable_timeout(exc):
                            raise
                        failure = exc
                    except asyncio.TimeoutError:
                        # The request may have reached Telegram. Do not resend.
                        raise TimedOut("Telegram did not answer in time") from None
                    except BadRequest:
                        raise
                    except NetworkError as exc:
                        failure = exc
                network_failures += 1
                if network_failures > NETWORK_RETRIES:
                    raise failure
                log.warning("Telegram send failed (%s), retrying", failure)
                await asyncio.sleep(2 ** (network_failures - 1))
        finally:
            self.waiting -= 1


class Outbox:
    """Final replies that must reach their topic, saved in <home>/outbox.json."""

    def __init__(self, path: Path, out: Outbound, general_label: Callable[[int | None], str]):
        self.path = path
        self.out = out
        self.label = general_label
        self.rows: list[dict] = []
        if path.exists():
            self.rows = json.loads(path.read_text(encoding="utf-8")).get("rows", [])
        self.wake = asyncio.Event()
        self.active: set[str] = set()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rows": self.rows}, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    async def reply(self, thread_id: int | None, text: str, reply_to: int | None) -> None:
        row = {
            "id": secrets.token_hex(4),
            "thread_id": thread_id,
            "reply_to": reply_to or None,
            "parts": render_parts(text),
            "sent": 0,
            "attempts": 0,
            "not_before": 0.0,
        }
        self.rows.append(row)
        self.save()
        await self._attempt(row)

    async def _attempt(self, row: dict) -> None:
        self.active.add(row["id"])
        try:
            await self._deliver(row)
        finally:
            self.active.discard(row["id"])

    async def _deliver(self, row: dict) -> None:
        row["attempts"] += 1
        try:
            while row["parts"]:
                part = row["parts"][0]
                if row["attempts"] > 1:
                    note = "♻️ Recovered reply. Telegram delayed it." if row["sent"] == 0 else "♻️ The rest of an earlier reply."
                    part = f"_{note}_\n\n{part}"
                await self._send_part(row, part)
                row["parts"].pop(0)
                row["sent"] += 1
                self.save()
        except TelegramError as exc:
            self._defer(row, exc)
            return
        self.rows.remove(row)
        self.save()

    def _defer(self, row: dict, exc: Exception) -> None:
        if isinstance(exc, TelegramError) and is_dead_chat(exc):
            log.error("Reply %s dropped: %s", row["id"], exc)
        elif isinstance(exc, TimedOut):
            # It may have arrived. A resend could post it twice.
            log.error("Reply %s timed out and may be lost: %s", row["id"], exc)
        elif row["attempts"] >= OUTBOX_ATTEMPTS:
            log.error("Reply %s dropped after %d attempts: %s. It is in the session transcript", row["id"], row["attempts"], exc)
        else:
            if isinstance(exc, Delayed):
                wait = min(exc.wait + 2, OUTBOX_FLOOD_CAP)
            else:
                wait = OUTBOX_BACKOFF[min(row["attempts"] - 1, len(OUTBOX_BACKOFF) - 1)]
            row["not_before"] = time.time() + wait
            self.save()
            log.warning("Reply %s deferred %.0fs: %s", row["id"], wait, exc)
            self.wake.set()
            return
        self.rows.remove(row)
        self.save()

    async def _send_part(self, row: dict, part: str) -> None:
        thread_id = row["thread_id"]
        reply = ReplyParameters(row["reply_to"], allow_sending_without_reply=True) if row["reply_to"] and row["sent"] == 0 else None
        prefix = ""
        for attempt in range(3):
            try:
                await self._send_html(thread_id, prefix + part, reply)
                return
            except BadRequest as exc:
                if not is_topic_gone(exc) or thread_id is None:
                    raise
                if attempt == 0:
                    # Hermes saw this error flake. Try the same topic once more.
                    continue
                log.warning("Topic %s is gone (%s). Posting to General", thread_id, exc)
                prefix = f"[{self.label(thread_id)} topic]\n"
                thread_id, reply = None, None
                row["thread_id"] = None
                self.save()

    async def _send_html(self, thread_id: int | None, part: str, reply: ReplyParameters | None) -> None:
        common = dict(message_thread_id=thread_id, reply_parameters=reply, disable_web_page_preview=True)
        try:
            await self.out.send(self.out.bot.send_message, self.out.chat_id, to_html(part), parse_mode=ParseMode.HTML, **common)
        except BadRequest as exc:
            if is_topic_gone(exc):
                raise
            log.info("HTML rejected (%s); sending plain text", exc)
            for piece in [part[i : i + 4000] for i in range(0, len(part), 4000)]:
                await self.out.send(self.out.bot.send_message, self.out.chat_id, piece, **common)

    async def run(self) -> None:
        """Retry deferred replies. Rows left from a previous run go first."""
        while True:
            self.wake.clear()
            now = time.time()
            due = [row for row in self.rows if row["not_before"] <= now and row["id"] not in self.active]
            for row in due:
                await self._attempt(row)
            upcoming = [row["not_before"] for row in self.rows if row["id"] not in self.active]
            timeout = max(min(upcoming) - time.time(), 1.0) if upcoming else None
            try:
                await asyncio.wait_for(self.wake.wait(), timeout)
            except asyncio.TimeoutError:
                pass
