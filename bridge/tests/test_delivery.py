"""Delivery tests with a fake bot. They need python-telegram-bot, so they skip
where it is missing. The image build runs them in the bridge environment.

Run: PYTHONPATH=bridge /opt/barney-bridge/.venv/bin/python -m unittest discover bridge/tests
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from telegram.error import BadRequest, RetryAfter, TimedOut

    from barney_bridge import telegram_io
    from barney_bridge.telegram_io import Delayed, Outbound, Outbox, Skipped, render_parts, telegram_length
except ImportError:  # Allow local standard-library runs.
    telegram_io = None


class FakeBot:
    """Fails the first calls with the given errors, then records sends."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.sent: list[dict] = []

    async def send_message(self, chat_id, text, **kwargs):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append({"text": text, **kwargs})
        return len(self.sent)


def run(coro):
    return asyncio.run(coro)


@unittest.skipIf(telegram_io is None, "python-telegram-bot is not installed")
class DeliveryTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(telegram_io, MIN_GAP=0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_parts_fit_after_html_escaping(self):
        text = "\n".join("<&> " * 300 for _ in range(10))
        parts = render_parts(text)
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(telegram_length(telegram_io.to_html(part)), telegram_io.TELEGRAM_LIMIT)

    def test_empty_reply_never_claims_success(self):
        for text in ("", " \n\t"):
            self.assertEqual(render_parts(text), [telegram_io.EMPTY_REPLY])

    def test_send_waits_out_a_short_flood(self):
        bot = FakeBot(RetryAfter(1))
        out = Outbound(bot, 1)
        self.assertEqual(run(out.send(bot.send_message, 1, "hi")), 1)
        self.assertEqual(len(bot.sent), 1)

    def test_long_flood_is_delayed_and_cools_the_group(self):
        bot = FakeBot(RetryAfter(120))
        out = Outbound(bot, 1)
        with self.assertRaises(Delayed):
            run(out.send(bot.send_message, 1, "hi"))
        with self.assertRaises(Skipped):
            run(out.interim(bot.send_message, 1, "progress"))
        with self.assertRaises(Delayed):
            run(out.send(bot.send_message, 1, "again"))
        self.assertEqual(bot.sent, [])

    def test_plain_timeout_is_not_resent(self):
        bot = FakeBot(TimedOut())
        out = Outbound(bot, 1)
        with self.assertRaises(TimedOut):
            run(out.send(bot.send_message, 1, "hi"))
        self.assertEqual(bot.sent, [])

    def test_interim_is_skipped_near_the_budget(self):
        bot = FakeBot()
        out = Outbound(bot, 1)

        async def burst():
            for i in range(telegram_io.INTERIM_WINDOW_CALLS):
                await out.interim(bot.send_message, 1, str(i))
            with self.assertRaises(Skipped):
                await out.interim(bot.send_message, 1, "over")
            await out.send(bot.send_message, 1, "reply")

        run(burst())
        self.assertEqual(bot.sent[-1]["text"], "reply")

    def test_outbox_resumes_after_the_parts_that_arrived(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "outbox.json"
            # Part one arrives, part two hits a long flood.
            bot = FakeBot()
            out = Outbound(bot, 1)
            box = Outbox(path, out, str)
            text = "\n".join(f"line {i} " + "x" * 80 for i in range(80))
            calls = {"n": 0}
            real = bot.send_message

            async def flaky(chat_id, text, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RetryAfter(500)
                return await real(chat_id, text, **kwargs)

            bot.send_message = flaky
            run(box.reply(7, text, 42))
            self.assertEqual(len(bot.sent), 1)
            self.assertEqual(bot.sent[0]["reply_parameters"].message_id, 42)
            row = Outbox(path, out, str).rows[0]
            self.assertEqual(row["sent"], 1)
            self.assertGreater(row["not_before"], 0)

            # After a restart, the rest goes out with a marker, once.
            bot2 = FakeBot()
            box2 = Outbox(path, Outbound(bot2, 1), str)
            box2.rows[0]["not_before"] = 0
            run(box2._attempt(box2.rows[0]))
            self.assertTrue(bot2.sent[0]["text"].startswith("<i>♻️ The rest of an earlier reply.</i>"))
            self.assertIsNone(bot2.sent[0]["reply_parameters"])
            self.assertEqual(Outbox(path, Outbound(bot2, 1), str).rows, [])

    def test_gone_topic_falls_back_to_general(self):
        with tempfile.TemporaryDirectory() as tmp:
            gone = BadRequest("Message thread not found")
            bot = FakeBot(gone, gone)
            box = Outbox(Path(tmp) / "outbox.json", Outbound(bot, 1), lambda thread: "Store")
            run(box.reply(7, "hello", None))
            self.assertIsNone(bot.sent[0]["message_thread_id"])
            self.assertIn("[Store topic]", bot.sent[0]["text"])

    def test_html_error_resends_plain_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(BadRequest("Can't parse entities: unclosed tag"))
            box = Outbox(Path(tmp) / "outbox.json", Outbound(bot, 1), str)
            run(box.reply(7, "**bold**", None))
            self.assertEqual(bot.sent[0]["text"], "**bold**")
            self.assertNotIn("parse_mode", bot.sent[0])


if __name__ == "__main__":
    unittest.main()
