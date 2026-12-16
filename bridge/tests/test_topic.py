"""Busy-topic tests: the queued notice, the "!" interrupt, and progress, with a
fake bot and a fake Claude turn. They need python-telegram-bot, so they skip
where it is missing.

Run: PYTHONPATH=bridge /opt/barney-bridge/.venv/bin/python -m unittest discover bridge/tests
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from barney_bridge import bot, codex, runner, telegram_io
    from barney_bridge.bot import Progress, Topic, split_interrupt
    from barney_bridge.telegram_io import Outbound
except ImportError:  # Allow local standard-library runs.
    bot = None


class FakeMessage:
    def __init__(self, sink, text, **kwargs):
        self.sink, self.text, self.kwargs = sink, text, kwargs
        self.deleted = False

    async def edit_text(self, text):
        self.text = text
        return self

    async def delete(self):
        self.deleted = True
        return True


class FakeBot:
    def __init__(self):
        self.messages: list[FakeMessage] = []
        self.actions: list[dict] = []

    async def send_message(self, chat_id, text, **kwargs):
        message = FakeMessage(self, text, **kwargs)
        self.messages.append(message)
        return message

    async def send_chat_action(self, chat_id, action, **kwargs):
        self.actions.append({"action": action, **kwargs})

    def live(self):
        return [m.text for m in self.messages if not m.deleted]


class FakeOutbox:
    def __init__(self):
        self.replies: list[tuple[str, int]] = []

    async def reply(self, thread_id, text, reply_to):
        self.replies.append((text, reply_to))


class FakeClient:
    def __init__(self):
        self.interrupted = asyncio.Event()

    async def interrupt(self):
        self.interrupted.set()


class FakeBridge:
    def __init__(self, root: Path):
        self.fake_bot = FakeBot()
        self.out = Outbound(self.fake_bot, 1)
        self.outbox = FakeOutbox()
        self.cfg = SimpleNamespace(chat_id=1, projects_root=root, model=None, effort=None, codex_model=None, codex_effort=None, default_codex=False)
        self.sessions: dict = {}
        self.state = SimpleNamespace(
            thread_for=lambda folder: 7,
            session=lambda folder, key="session_id": self.sessions.get((folder, key)),
            set_session=lambda folder, sid, key="session_id": self.sessions.__setitem__((folder, key), sid),
        )
        self.schedule = None
        self.topics: dict = {}
        self.tasks: set = set()
        self.prompts: list[str] = []

    def background(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)


def fake_run_turn(bridge, gate: asyncio.Event):
    """A Claude turn that runs one tool, then waits for the gate or an interrupt."""

    async def run_turn(*, prompt, on_client, on_tool, **kwargs):
        bridge.prompts.append(prompt)
        client = FakeClient()
        on_client(client)
        on_tool("mcp__sketchup__render", {})
        gate_wait = asyncio.create_task(gate.wait())
        stop_wait = asyncio.create_task(client.interrupted.wait())
        await asyncio.wait({gate_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        gate_wait.cancel()
        stop_wait.cancel()
        on_client(None)
        return runner.Result(text=f"answer to: {prompt.splitlines()[-1]}")

    return run_turn


async def settle(seconds=0.05):
    await asyncio.sleep(seconds)


@unittest.skipIf(bot is None, "python-telegram-bot is not installed")
class SplitTest(unittest.TestCase):
    def test_progress_omits_private_tool_inputs(self):
        for tool, field in (("Bash", "command"), ("WebFetch", "url"), ("Grep", "pattern"),
                            ("Glob", "pattern"), ("WebSearch", "query"), ("Agent", "description")):
            with self.subTest(tool=tool):
                self.assertEqual(bot.describe_tool(tool, {field: "private input"}, Path("/tmp")), tool)

    def test_prefix(self):
        self.assertEqual(split_interrupt("! use these images"), ("use these images", True))
        self.assertEqual(split_interrupt("  !now"), ("now", True))
        self.assertEqual(split_interrupt("plain ! text"), ("plain ! text", False))
        self.assertEqual(split_interrupt(""), ("", False))


@unittest.skipIf(bot is None, "python-telegram-bot is not installed")
class TopicTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.multiple(telegram_io, MIN_GAP=0.0),
            mock.patch.multiple(bot, QUIET_SECONDS=0.01, TYPING_SECONDS=0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_case(self, case):
        async def main():
            bridge = FakeBridge(Path(self.tmp.name))
            gate = asyncio.Event()
            with mock.patch.object(runner, "run_turn", fake_run_turn(bridge, gate)):
                topic = Topic(bridge, "DemoStudio")
                await case(bridge, topic, gate)
                gate.set()
                if topic.worker:
                    await asyncio.wait_for(topic.worker, 5)
                await settle()
            return bridge

        return asyncio.run(main())

    def test_message_while_busy_gets_one_notice_and_runs_next(self):
        async def case(bridge, topic, gate):
            topic.submit("draw the bed", 10)
            await settle(1.2)
            topic.submit("photo 1", 11)
            topic.submit("photo 2", 12)
            await settle()
            notices = [t for t in bridge.fake_bot.live() if t.startswith("⏳ Queued")]
            self.assertEqual(len(notices), 1, bridge.fake_bot.live())
            self.assertIn("2 messages", notices[0])
            self.assertIn("now: sketchup.render", notices[0])
            gate.set()
            await settle(0.3)
            gate.clear()

        bridge = self.run_case(case)
        self.assertEqual(bridge.prompts, ["draw the bed", "photo 1\n\nphoto 2"])
        self.assertEqual([r[0] for r in bridge.outbox.replies], ["answer to: draw the bed", "answer to: photo 2"])
        # The notice and the status messages are gone after the turns.
        self.assertEqual(bridge.fake_bot.live(), [])
        self.assertTrue(any(a["action"] == "typing" and a["message_thread_id"] == 7 for a in bridge.fake_bot.actions))

    def test_bang_interrupts_and_runs_next(self):
        async def case(bridge, topic, gate):
            topic.submit("render everything", 10)
            await settle()
            topic.submit("use these images", 11, urgent=True)
            await settle(0.3)

        bridge = self.run_case(case)
        first, second = bridge.outbox.replies
        self.assertIn("⏭ Interrupted for your newer message.", first[0])
        self.assertEqual(bridge.prompts[1], "[The user interrupted your previous turn to send this.]\n\nuse these images")
        self.assertNotIn("Interrupted", second[0])

    def test_stop_reports_dropped_messages(self):
        async def case(bridge, topic, gate):
            topic.submit("render everything", 10)
            await settle()
            topic.submit("later", 11)
            await settle()
            self.assertEqual(await topic.stop(), (True, 1))

        bridge = self.run_case(case)
        self.assertEqual(bridge.prompts, ["render everything"])
        self.assertIn("⏹ Stopped.", bridge.outbox.replies[0][0])

    def test_empty_turn_is_silent_and_problems_report(self):
        # A clean turn with no final message says nothing (no "Done.", no
        # filler). A cut-off or failed turn still reports.
        async def main():
            for result, expected in (
                (runner.Result(), None),
                (runner.Result(interrupted=True), "before Claude confirmed completion"),
                (runner.Result(is_error=True, errors=["API unavailable"]), "Claude failed: API unavailable"),
            ):
                bridge = FakeBridge(Path(self.tmp.name))
                topic = Topic(bridge, "DemoStudio")
                with mock.patch.object(runner, "run_turn", mock.AsyncMock(return_value=result)):
                    await topic._turn("test", 10)
                if expected is None:
                    self.assertEqual(bridge.outbox.replies, [])
                else:
                    self.assertEqual(len(bridge.outbox.replies), 1)
                    self.assertIn(expected, bridge.outbox.replies[0][0])
                    self.assertNotEqual(bridge.outbox.replies[0][0], "Done.")
                await settle()
        asyncio.run(main())


@unittest.skipIf(bot is None, "python-telegram-bot is not installed")
class HoldTest(unittest.TestCase):
    """A session that background work keeps open after the reply."""

    def setUp(self):
        for patcher in (
            mock.patch.multiple(telegram_io, MIN_GAP=0.0),
            mock.patch.multiple(bot, QUIET_SECONDS=0.01, TYPING_SECONDS=0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_message_goes_to_the_live_session_and_stop_ends_it(self):
        async def run_turn(*, prompt, on_client, hold, **kwargs):
            bridge.prompts.append(prompt)
            on_client(FakeClient())
            hold.tasks(["Build: assets"])
            await hold.reply(runner.Result(text="The worker runs in the background."))
            follow = await hold.follow_up()
            bridge.prompts.append(follow)
            await hold.reply(runner.Result(text=f"answer to: {follow}"))
            await hold.note(runner.Result(text="Example renders are done."))
            ended = await hold.follow_up()
            on_client(None)
            return ended

        async def main():
            with mock.patch.object(runner, "run_turn", run_turn):
                topic = Topic(bridge, "DemoStudio")
                topic.submit("fix the sample material", 10)
                await settle(0.2)
                self.assertTrue(topic.holding)
                topic.submit("how is it going?", 11)
                await settle(0.2)
                self.assertEqual(await topic.stop(), (True, 0))
                await asyncio.wait_for(topic.worker, 5)
                await settle()

        bridge = FakeBridge(Path(self.tmp.name))
        asyncio.run(main())
        self.assertEqual(bridge.prompts, ["fix the sample material", "how is it going?"])
        self.assertEqual(bridge.outbox.replies, [
            ("The worker runs in the background.", 10),
            ("answer to: how is it going?", 11),
            ("Example renders are done.", 0),
            ("⏹ Stopped the background work: Build: assets", 0),
        ])
        self.assertFalse(any(t.startswith("⏳ Queued") for t in bridge.fake_bot.live()))
        self.assertEqual(bridge.fake_bot.live(), [])


@unittest.skipIf(bot is None, "python-telegram-bot is not installed")
class StickerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_sticker_arrives_as_an_image(self):
        async def download(target):
            Path(target).write_bytes(b"webp")

        async def get_file():
            return SimpleNamespace(download_to_drive=download)

        message = SimpleNamespace(
            reply_to_message=None, text=None, caption=None, document=None, video=None, audio=None, voice=None,
            photo=(), message_id=6253,
            sticker=SimpleNamespace(is_video=False, is_animated=False, file_size=10, get_file=get_file),
        )
        inbox = Path(self.tmp.name)
        fake = SimpleNamespace(cfg=SimpleNamespace(inbox=inbox, default_codex=False), state=SimpleNamespace(session=lambda folder, key: None))
        text, urgent = asyncio.run(bot.Bridge.collect(fake, message, SimpleNamespace(folder="StudioDemo")))
        target = inbox / "StudioDemo" / "6253-sticker-6253.webp"
        self.assertEqual(text, f"claude: [Attached file: {target}]")
        self.assertFalse(urgent)
        self.assertTrue(target.exists())


@unittest.skipIf(bot is None, "python-telegram-bot is not installed")
class CodexTopicTest(unittest.TestCase):
    """Messages that start with "codex:" run in Codex, next to Claude."""

    def setUp(self):
        for patcher in (
            mock.patch.multiple(telegram_io, MIN_GAP=0.0),
            mock.patch.multiple(bot, QUIET_SECONDS=0.01, TYPING_SECONDS=0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_codex_runs_while_claude_works_and_keeps_its_thread(self):
        codex_prompts = []

        async def codex_turn(*, prompt, thread_id, on_thread, on_tool, **kwargs):
            codex_prompts.append((prompt, thread_id))
            on_tool("Bash", {"command": "ls"})
            on_thread("th-1")
            return runner.Result(text=f"codex says: {prompt}")

        async def main():
            bridge = FakeBridge(Path(self.tmp.name))
            gate = asyncio.Event()
            with mock.patch.object(runner, "run_turn", fake_run_turn(bridge, gate)), \
                    mock.patch.object(codex, "run_turn", codex_turn):
                topic = Topic(bridge, "ExampleShop")
                topic.submit("render everything", 10)
                await settle()
                topic.submit("codex: check the 401", 11, urgent=True)
                await settle(0.3)
                # Claude still works, and Codex has answered.
                self.assertTrue(topic.busy)
                topic.submit("codex: and now?", 12)
                await settle(0.3)
                gate.set()
                await asyncio.wait_for(topic.worker, 5)
                await settle()
            return bridge

        bridge = asyncio.run(main())
        self.assertEqual(bridge.prompts, ["render everything"])
        self.assertEqual(codex_prompts, [("check the 401", None), ("and now?", "th-1")])
        self.assertEqual(bridge.outbox.replies, [
            ("**Codex**\n\ncodex says: check the 401", 11),
            ("**Codex**\n\ncodex says: and now?", 12),
            ("answer to: render everything", 10),
        ])
        self.assertEqual(bridge.fake_bot.live(), [])

    def test_codex_default_sends_plain_messages_to_codex(self):
        codex_prompts = []

        async def codex_turn(*, prompt, **kwargs):
            codex_prompts.append(prompt)
            return runner.Result(text="done")

        async def main():
            bridge = FakeBridge(Path(self.tmp.name))
            bridge.cfg.default_codex = True
            gate = asyncio.Event()
            gate.set()
            with mock.patch.object(runner, "run_turn", fake_run_turn(bridge, gate)), \
                    mock.patch.object(codex, "run_turn", codex_turn):
                topic = Topic(bridge, "CabinDemo")
                topic.submit("plan the block", 10)
                await settle(0.3)
                topic.submit("claude: review it", 11)
                await settle(0.3)
            return bridge

        bridge = asyncio.run(main())
        self.assertEqual(codex_prompts, ["plan the block"])
        self.assertEqual(bridge.prompts, ["review it"])

    def test_topic_choice_overrides_the_default(self):
        codex_prompts = []

        async def codex_turn(*, prompt, **kwargs):
            codex_prompts.append(prompt)
            return runner.Result(text="done")

        async def main():
            bridge = FakeBridge(Path(self.tmp.name))
            # Claude is the default; CabinDemo chose Codex with /codex.
            bridge.sessions[("CabinDemo", bot.AGENT_KEY)] = "codex"
            gate = asyncio.Event()
            gate.set()
            with mock.patch.object(runner, "run_turn", fake_run_turn(bridge, gate)), \
                    mock.patch.object(codex, "run_turn", codex_turn):
                Topic(bridge, "CabinDemo").submit("plan the block", 10)
                Topic(bridge, "GardenDemo").submit("draw the bench", 11)
                await settle(0.3)
            return bridge

        bridge = asyncio.run(main())
        self.assertEqual(codex_prompts, ["plan the block"])
        self.assertEqual(bridge.prompts, ["draw the bench"])

    def test_codex_sends_the_files_it_names(self):
        image = Path(self.tmp.name) / "render.png"
        image.write_bytes(b"png")
        replies = [
            f"Here it is.\nMEDIA:{image}\nMEDIA:{image}.missing",
            f"MEDIA:{image}",
        ]

        async def codex_turn(**kwargs):
            return runner.Result(text=replies.pop(0))

        async def main():
            bridge = FakeBridge(Path(self.tmp.name))
            bridge.send_file = mock.AsyncMock(return_value="Sent")
            with mock.patch.object(codex, "run_turn", codex_turn):
                topic = Topic(bridge, "ExampleShop")
                topic.submit("codex: show me", 11)
                await settle(0.3)
                topic.submit("codex: again", 12)
                await settle(0.3)
                await asyncio.wait_for(topic.codex_worker, 5)
            return bridge

        bridge = asyncio.run(main())
        self.assertEqual(bridge.send_file.await_count, 2)
        self.assertEqual(bridge.send_file.await_args.args[1], image)
        self.assertEqual(bridge.outbox.replies, [
            (f"**Codex**\n\nHere it is.\n\n⚠️ Could not send {image}.missing: No file at {image}.missing.", 11),
            ("**Codex**\n\nSent.", 12),
        ])

    def test_stop_ends_codex(self):
        async def codex_turn(*, on_process, **kwargs):
            proc = mock.Mock()
            on_process(proc)
            await asyncio.sleep(0.2)
            on_process(None)
            return runner.Result(interrupted=True)

        async def main():
            bridge = FakeBridge(Path(self.tmp.name))
            stop = mock.AsyncMock()
            with mock.patch.object(codex, "run_turn", codex_turn), mock.patch.object(codex, "stop", stop):
                topic = Topic(bridge, "ExampleShop")
                topic.submit("codex: long job", 11)
                await settle(0.1)
                self.assertEqual(await topic.stop(), (True, 0))
                await asyncio.wait_for(topic.codex_worker, 5)
                await settle()
            stop.assert_awaited_once()
            return bridge

        bridge = asyncio.run(main())
        self.assertEqual(bridge.outbox.replies, [("**Codex**\n\n⏹ Stopped.", 11)])


@unittest.skipIf(bot is None, "python-telegram-bot is not installed")
class ProgressTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(telegram_io, MIN_GAP=0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_bump_reposts_below_files_and_cleans_up(self):
        async def main():
            bridge = FakeBridge(Path("/tmp"))
            waiting = [0]
            progress = Progress(bridge, 7, 10, Path("/tmp"), waiting=lambda: waiting[0])
            await progress._update()
            first = progress.message
            self.assertEqual(first.kwargs["reply_parameters"].message_id, 10)
            waiting[0] = 2
            progress.bump()
            await progress._update()
            self.assertIsNot(progress.message, first)
            self.assertIsNone(progress.message.kwargs["reply_parameters"])
            self.assertIn("📥 2 messages waiting", progress.message.text)
            await progress.delete()
            return bridge

        bridge = asyncio.run(main())
        self.assertEqual(bridge.fake_bot.live(), [])


if __name__ == "__main__":
    unittest.main()
