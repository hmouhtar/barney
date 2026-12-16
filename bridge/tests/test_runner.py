"""SDK stream regressions. No model calls or Telegram traffic."""

import asyncio
import unittest
from pathlib import Path
from unittest import mock

try:
    from claude_agent_sdk import (
        AssistantMessage, ResultMessage, TaskNotificationMessage, TaskStartedMessage,
        TaskUpdatedMessage, TextBlock, ToolUseBlock,
    )
    from barney_bridge import runner
except ImportError:
    runner = None


def assistant(text="", *, stop="end_turn", parent=None, error=None, message_id=None, tool=False):
    content = [TextBlock(text)] if text else []
    if tool:
        content.append(ToolUseBlock(id="tool-1", name="Bash", input={"command": "example"}))
    return AssistantMessage(content=content, model="test", parent_tool_use_id=parent,
                            error=error, stop_reason=stop, message_id=message_id)


def result(text=None, **kwargs):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                         num_turns=1, session_id="session", result=text,
                         is_error=kwargs.pop("is_error", False), **kwargs)


def started(task_id="t1", description="Build: assets", background=True):
    return TaskStartedMessage(subtype="task_started", data={"is_backgrounded": background}, task_id=task_id,
                              description=description, uuid="u", session_id="session")


def notified(task_id="t1", status="completed"):
    return TaskNotificationMessage(subtype="task_notification", data={}, task_id=task_id, status=status,
                                   output_file="", summary="", uuid="u", session_id="session")


def updated(task_id="t1", **patch):
    return TaskUpdatedMessage(subtype="task_updated", data={}, task_id=task_id, patch=patch)


NOTIFICATION = {"kind": "task-notification"}
# In a script, the stream waits here until the bridge sends the next prompt.
WAIT_QUERY = object()
# In a script, the stream goes quiet here.
STALL = object()


class Hold:
    def __init__(self, follow_ups=()):
        self.replies, self.notes, self.running = [], [], []
        self.follow_ups = list(follow_ups)

    async def reply(self, result):
        self.replies.append(result)

    async def note(self, result):
        self.notes.append(result)

    async def follow_up(self):
        if self.follow_ups:
            return self.follow_ups.pop(0)
        await asyncio.Event().wait()

    def tasks(self, running):
        self.running.append(running)


class LateHold(Hold):
    """The user's message arrives when the script calls release()."""

    def __init__(self, follow_up):
        super().__init__()
        self.events, self.gate, self.message = [], asyncio.Event(), follow_up

    def release(self):
        self.gate.set()

    async def follow_up(self):
        if self.message is None:
            await asyncio.Event().wait()
        await self.gate.wait()
        message, self.message = self.message, None
        return message


@unittest.skipIf(runner is None, "claude-agent-sdk is not installed")
class RunnerTest(unittest.TestCase):
    def run_stream(self, messages):
        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def query(self, prompt):
                pass

            async def receive_messages(self):
                for message in messages:
                    yield message

        with mock.patch.object(runner, "build_options"), mock.patch.object(runner, "ClaudeSDKClient", return_value=Client()) as client:
            answer = asyncio.run(runner.run_turn(
                topic="test", folder=Path("/tmp"), prompt="Do the task",
                session_id=None, model=None, send_file=mock.AsyncMock(), schedule=None,
                on_session=mock.Mock(), on_text=mock.Mock(), on_tool=mock.Mock(), on_client=mock.Mock(),
            ))
        self.assertEqual(client.call_count, 1, "Missing text must not replay the task")
        return answer

    def test_result_text_takes_precedence(self):
        answer = self.run_stream([assistant("Earlier answer"), result("Final result")])
        self.assertEqual(answer.text, "Final result")
        self.assertFalse(answer.is_error)

    def test_empty_result_recovers_explicit_final_answer(self):
        answer = self.run_stream([assistant("The file was updated."), result(" \n ")])
        self.assertEqual(answer.text, "The file was updated.")
        self.assertFalse(answer.is_error)

    def test_split_final_blocks_and_empty_thinking_block(self):
        answer = self.run_stream([
            assistant("First paragraph", message_id="answer"),
            assistant("Second paragraph", message_id="answer"),
            assistant(message_id="answer"), result(),
        ])
        self.assertEqual(answer.text, "First paragraph\nSecond paragraph")

    def test_progress_before_tool_is_not_a_final_answer(self):
        answer = self.run_stream([
            assistant("I will update it.", stop="tool_use"),
            assistant(stop="tool_use", tool=True), result(),
        ])
        self.assertTrue(answer.is_error)
        self.assertEqual(answer.text, "")
        self.assertIn("Completion is unconfirmed", answer.errors[-1])

    def test_later_tool_call_invalidates_prior_final(self):
        answer = self.run_stream([assistant("Earlier answer"), assistant(tool=True), result()])
        self.assertTrue(answer.is_error)
        self.assertEqual(answer.text, "")

    def test_subagent_text_is_not_the_parent_answer(self):
        answer = self.run_stream([assistant("Worker finished", parent="tool-1"), result()])
        self.assertTrue(answer.is_error)
        self.assertEqual(answer.text, "")

    def test_error_result_does_not_promote_an_earlier_answer(self):
        answer = self.run_stream([assistant("Earlier answer"), result(is_error=True, errors=["API unavailable"])])
        self.assertTrue(answer.is_error)
        self.assertEqual(answer.text, "")
        self.assertEqual(answer.errors, ["API unavailable"])

    def test_assistant_error_is_not_success(self):
        answer = self.run_stream([assistant("Rate limited", error="rate_limit"), result()])
        self.assertTrue(answer.is_error)
        self.assertIn("rate_limit", answer.errors[-1])

    def test_empty_success_is_an_explicit_failure(self):
        self.assertTrue(self.run_stream([result()]).is_error)

    def test_eof_without_result_is_interrupted(self):
        answer = self.run_stream([assistant("Partial answer", stop=None)])
        self.assertTrue(answer.interrupted)
        self.assertEqual(answer.text, "")

    def test_cancelled_result_is_interrupted(self):
        answer = self.run_stream([assistant("Earlier answer"), result(terminal_reason="aborted_tools")])
        self.assertTrue(answer.interrupted)
        self.assertEqual(answer.text, "")

    def test_injected_result_does_not_end_the_human_turn(self):
        answer = self.run_stream([
            assistant("Background task finished"), result(origin={"kind": "task-notification"}),
            assistant("The requested answer"), result(origin={"kind": "human"}),
        ])
        self.assertEqual(answer.text, "The requested answer")

    def test_injected_text_cannot_supply_a_missing_human_answer(self):
        answer = self.run_stream([
            assistant("Background task finished"), result(origin={"kind": "task-notification"}), result(),
        ])
        self.assertTrue(answer.is_error)
        self.assertEqual(answer.text, "")

    def test_real_done_answer_is_preserved(self):
        self.assertEqual(self.run_stream([result("Done.")]).text, "Done.")


@unittest.skipIf(runner is None, "claude-agent-sdk is not installed")
class OptionsTest(unittest.TestCase):
    def test_model_and_effort_are_passed(self):
        options = runner.build_options("test", Path("/tmp"), "claude-opus-5-5", "sid", mock.AsyncMock(), None, lambda line: None, "high")
        self.assertEqual((options.model, options.effort, options.resume), ("claude-opus-5-5", "high", "sid"))

    def test_turn_passes_effort_to_the_options(self):
        with mock.patch.object(runner, "build_options", side_effect=RuntimeError("stop")) as build:
            with self.assertRaises(RuntimeError):
                asyncio.run(runner.run_turn(
                    topic="test", folder=Path("/tmp"), prompt="Do the task",
                    session_id=None, model="claude-opus-5-5", effort="high", send_file=mock.AsyncMock(), schedule=None,
                    on_session=mock.Mock(), on_text=mock.Mock(), on_tool=mock.Mock(), on_client=mock.Mock(),
                ))
        self.assertEqual(build.call_args.args[2], "claude-opus-5-5")
        self.assertEqual(build.call_args.args[-1], "high")


class BackgroundTest(unittest.TestCase):
    """Background tasks keep the session open after the reply."""

    def run_session(self, script, hold, **patches):
        queries = []
        events = getattr(hold, "events", [])

        class Client:
            def __init__(self):
                self.asked = asyncio.Event()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def query(self, prompt):
                queries.append(prompt)
                events.append(prompt)
                if len(queries) > 1:
                    self.asked.set()

            async def interrupt(self):
                pass

            async def receive_messages(self):
                for item in script:
                    if item is WAIT_QUERY:
                        await self.asked.wait()
                        self.asked.clear()
                    elif item is STALL:
                        await asyncio.Event().wait()
                    elif callable(item):
                        item()
                        await asyncio.sleep(0.01)
                    else:
                        if isinstance(item, ResultMessage) and item.origin:
                            events.append("notification turn ended")
                        yield item

        async def main():
            return await asyncio.wait_for(runner.run_turn(
                topic="test", folder=Path("/tmp"), prompt="Do the task",
                session_id=None, model=None, send_file=mock.AsyncMock(), schedule=None,
                on_session=mock.Mock(), on_text=mock.Mock(), on_tool=mock.Mock(), on_client=mock.Mock(),
                hold=hold,
            ), 5)

        with mock.patch.object(runner, "build_options"), mock.patch.object(runner, "ClaudeSDKClient", return_value=Client()), \
                mock.patch.multiple(runner, INACTIVITY_SECONDS=5, **patches):
            return asyncio.run(main()), queries

    def test_without_background_work_the_answer_returns(self):
        hold = Hold()
        answer, _ = self.run_session([started(background=False), notified(), result("Done.")], hold)
        self.assertEqual(answer.text, "Done.")
        self.assertEqual(hold.replies, [])

    def test_background_agent_outlives_the_reply_and_reports(self):
        hold = Hold()
        answer, _ = self.run_session([
            started(), assistant("The worker runs in the background."), result(),
            notified(), assistant("The leather renders are done."), result(origin=NOTIFICATION),
            STALL,
        ], hold)
        self.assertIsNone(answer)
        self.assertEqual([r.text for r in hold.replies], ["The worker runs in the background."])
        self.assertEqual([r.text for r in hold.notes], ["The leather renders are done."])
        self.assertIn(["Build: assets"], hold.running)

    def test_user_message_runs_in_the_live_session(self):
        hold = Hold(follow_ups=["How is it going?"])
        answer, queries = self.run_session([
            started(), result("Started."),
            WAIT_QUERY, assistant("Still rendering."), result(),
            notified(), result("Renders done.", origin=NOTIFICATION),
            STALL,
        ], hold)
        self.assertIsNone(answer)
        self.assertEqual(queries, ["Do the task", "How is it going?"])
        self.assertEqual([r.text for r in hold.replies], ["Started.", "Still rendering."])
        self.assertEqual([r.text for r in hold.notes], ["Renders done."])

    def test_message_during_a_notification_turn_waits_for_it(self):
        hold = LateHold("How is it going?")
        answer, queries = self.run_session([
            started(), result("Started."),
            notified(), assistant("Checking the renders.", stop="tool_use", tool=True), hold.release,
            assistant("Renders done."), result(origin=NOTIFICATION),
            WAIT_QUERY, assistant("All done."), result(),
            STALL,
        ], hold)
        self.assertIsNone(answer)
        self.assertEqual(hold.events, ["Do the task", "notification turn ended", "How is it going?"])
        self.assertEqual([r.text for r in hold.replies], ["Started.", "All done."])
        self.assertEqual([r.text for r in hold.notes], ["Renders done."])

    def test_message_answered_inside_a_notification_turn(self):
        # Claude Code can fold a queued message into the notification turn.
        # Then no result for the user's turn comes.
        hold = Hold(follow_ups=["News?"])
        answer, _ = self.run_session([
            started(), result("Started."),
            WAIT_QUERY, notified(), assistant("Renders done, which answers your question."), result(origin=NOTIFICATION),
            STALL,
        ], hold, NOTIFICATION_GRACE_SECONDS=0.05)
        self.assertIsNone(answer)
        self.assertEqual([r.text for r in hold.notes], ["Renders done, which answers your question."])
        self.assertEqual([r.text for r in hold.replies], ["Started.", ""])

    def test_task_moved_to_the_background_counts(self):
        hold = Hold()
        self.run_session([
            started(background=False), updated(is_backgrounded=True), result("Moved it."),
            updated(status="killed"), STALL,
        ], hold, NOTIFICATION_GRACE_SECONDS=0.05)
        self.assertEqual([r.text for r in hold.replies], ["Moved it."])
        self.assertEqual([r.text for r in hold.notes], ["Background task finished (killed): Build: assets"])

    def test_missing_notification_turn_still_reports(self):
        hold = Hold()
        self.run_session([started(), result("Started."), notified(), STALL], hold, NOTIFICATION_GRACE_SECONDS=0.05)
        self.assertEqual([r.text for r in hold.notes], ["Background task finished (completed): Build: assets"])

    def test_stop_ends_the_session(self):
        hold = Hold(follow_ups=[None])
        answer, queries = self.run_session([started(), result("Started."), STALL], hold)
        self.assertIsNone(answer)
        self.assertEqual(queries, ["Do the task"])
        self.assertEqual(hold.notes, [])

    def test_silent_background_work_is_given_up(self):
        hold = Hold()
        self.run_session([started(), result("Started."), STALL], hold, BACKGROUND_SILENCE_SECONDS=0.05)
        self.assertTrue(hold.notes[0].is_error)
        self.assertIn("Build: assets", hold.notes[0].errors[0])
