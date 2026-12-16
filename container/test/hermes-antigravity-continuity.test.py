#!/usr/bin/env python3
"""Offline adapter regressions: no Google calls, standard library only."""
from __future__ import annotations

import copy
import http.client
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hermes_antigravity import agy, bridge, translate

TOOLS = [{"type": "function", "function": {"name": "search", "description": "UNIQUE TOOL DESCRIPTION", "parameters": {"type": "object"}}}]


def usage(input=100, output=10, cached=50, thinking=3):
    return {"input_tokens": input, "output_tokens": output, "cache_read_tokens": cached, "thinking_tokens": thinking}


def result(cid="conv-1", counters=None, tool=True):
    return SimpleNamespace(conversation_id=cid, text="ok", status="SUCCESS",
        structured_output={"tool_calls": [{"name": "search", "arguments": "{}"}]} if tool else None,
        usage=usage() if counters is None else counters)


class BridgeContinuityTest(unittest.TestCase):
    def setUp(self):
        bridge._CONTINUATIONS.clear()
        self.calls = []
        self.responses = []
        def fake_run(prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            return self.responses.pop(0) if self.responses else result(cid=f"conv-{len(self.calls)}")
        self.patcher = patch.object(bridge.agy, "run", fake_run)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.first = [{"role": "system", "content": "system"}, {"role": "user", "content": "first"}]

    def call(self, messages=None, session_scope="", **extra):
        return bridge.run_completion({"model": "m", "messages": self.first if messages is None else messages, "tools": TOOLS, **extra}, session_scope=session_scope)

    def followup(self, response, messages=None):
        message = response["choices"][0]["message"]
        return [*(self.first if messages is None else messages), message,
            {"role": "tool", "tool_call_id": message["tool_calls"][0]["id"], "content": "new result"}]

    def test_exact_tool_acknowledgement_resumes_and_schema_is_sent_once(self):
        self.responses = [result(), result(counters=usage(120, 14, 110, 4))]
        first = self.call()
        self.call(self.followup(first))
        self.assertEqual(self.calls[1][1]["conversation_id"], "conv-1")
        self.assertIn("UNIQUE TOOL DESCRIPTION", self.calls[0][0])
        self.assertNotIn("UNIQUE TOOL DESCRIPTION", self.calls[1][0])
        self.assertNotIn("System: system", self.calls[1][0])
        self.assertIn("new result", self.calls[1][0])

    def test_headless_bridge_uses_container_boundary(self):
        self.call()
        self.assertIs(self.calls[0][1]["sandbox"], False)

    def test_cumulative_usage_becomes_request_delta_with_cache_in_prompt(self):
        self.responses = [result(), result(counters=usage(120, 14, 110, 4))]
        first = self.call()
        self.assertEqual(first["usage"]["prompt_tokens"], 150)
        second = self.call(self.followup(first))["usage"]
        self.assertEqual(second, {"prompt_tokens": 80, "completion_tokens": 4, "total_tokens": 84,
            "prompt_tokens_details": {"cached_tokens": 60}, "completion_tokens_details": {"reasoning_tokens": 1}})

    def test_missing_or_invalid_usage_is_not_reported_as_zero(self):
        for counters in ({}, {"input_tokens": -1, "output_tokens": 2}, {"input_tokens": "bad", "output_tokens": 2}):
            with self.subTest(counters=counters):
                self.responses = [result(counters=counters)]
                with self.assertRaises(agy.AgyError):
                    self.call()

    def test_new_remote_conversation_uses_new_counter_baseline(self):
        self.responses = [result(), result(cid="new", counters=usage(2, 1, 0, 0))]
        self.assertEqual(self.call(self.followup(self.call()))["usage"]["total_tokens"], 3)

    def test_nonmonotonic_counters_fail_and_discard_resume(self):
        self.responses = [result(), result(counters=usage(99, 11, 60, 4)), result()]
        messages = self.followup(self.call())
        with self.assertRaisesRegex(agy.AgyError, "counters decreased"):
            self.call(messages)
        self.call(messages)
        self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def test_identical_independent_openings_do_not_share(self):
        first, second = self.call(), self.call()
        self.assertEqual([kw["conversation_id"] for _, kw in self.calls], ["", ""])
        self.assertNotEqual(first["choices"][0]["message"]["tool_calls"][0]["id"], second["choices"][0]["message"]["tool_calls"][0]["id"])

    def test_text_only_histories_always_start_fresh(self):
        self.responses = [result(tool=False), result(tool=False)]
        self.call(tools=[])
        self.call([*self.first, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}], tools=[])
        self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def text_followup(self, response, question="new topic"):
        return [*self.first, response["choices"][0]["message"], {"role": "user", "content": question}]

    def test_affinity_text_turn_reuses_only_acknowledged_conversation(self):
        self.responses = [result(tool=False), result(tool=False, counters=usage(120, 12, 80, 4))]
        first = self.call(session_scope="group-topic-1")
        messages = self.text_followup(first, "second question")
        messages[-2]["content"] = "  " + messages[-2]["content"] + "\n"
        second = self.call(messages, session_scope="group-topic-1")
        self.assertEqual(self.calls[-1][1]["conversation_id"], "conv-1")
        self.assertNotIn("System: system", self.calls[-1][0])
        self.assertIn("second question", self.calls[-1][0])
        self.assertEqual(second["usage"]["prompt_tokens"], 50)

    def test_identical_independent_scopes_do_not_share_text_state(self):
        self.responses = [result(cid="A", tool=False), result(cid="B", tool=False), result(cid="A", tool=False)]
        a = self.call(session_scope="A")
        self.call(session_scope="B")
        self.call(self.text_followup(a), session_scope="A")
        self.assertEqual([kw["conversation_id"] for _, kw in self.calls], ["", "", "A"])

    def test_scope_does_not_override_divergent_or_compacted_history(self):
        for change in ("content", "system", "scope", "model", "auxiliary"):
            with self.subTest(change=change):
                self.responses = [result(tool=False), result(tool=False)]
                messages = self.text_followup(self.call(session_scope="same-root"))
                if change == "content": messages[-2]["content"] = "different response"
                if change == "system": messages[0] = {"role": "system", "content": "compacted"}
                if change == "auxiliary": messages = [{"role": "user", "content": "summarize history"}]
                self.call(messages, session_scope="different" if change == "scope" else "same-root", model="other" if change == "model" else "m")
                self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def test_text_retry_consumes_state_once(self):
        self.responses = [result(tool=False), result(tool=False), result(tool=False)]
        messages = self.text_followup(self.call(session_scope="same"))
        self.call(messages, session_scope="same")
        self.call(messages, session_scope="same")
        self.assertEqual([kw["conversation_id"] for _, kw in self.calls], ["", "conv-1", ""])

    def test_concurrent_text_branches_only_one_mutates_remote_conversation(self):
        self.responses = [result(tool=False)]
        messages = self.text_followup(self.call(session_scope="same"))
        barrier = threading.Barrier(2)
        observed = []
        def run(prompt, **kwargs):
            observed.append(kwargs["conversation_id"])
            barrier.wait(timeout=3)
            return result(cid=kwargs["conversation_id"] or "new", counters=usage(150, 20, 100, 8), tool=False)
        with patch.object(bridge.agy, "run", run), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.call, copy.deepcopy(messages), session_scope="same") for _ in range(2)]
            for future in futures: future.result(timeout=5)
        self.assertCountEqual(observed, ["conv-1", ""])

    def test_large_cold_replay_and_tool_round_keep_current_request_explicit(self):
        oversized = "BODY HEAD " + ("A" * 120000) + " MIDDLE SENTINEL " + ("B" * 120000) + " RECENT TAIL"
        history = [*self.first, {"role": "assistant", "content": oversized}, {"role": "user", "content": "SELECT THE VARIATIONS YOURSELF 雪"}]
        first = self.call(history)
        prompt = self.calls[-1][0]
        self.assertLessEqual(len(prompt.encode("utf-8")), bridge._MAX_AGY_PROMPT_BYTES)
        self.assertGreaterEqual(prompt.count("SELECT THE VARIATIONS YOURSELF 雪"), 2)
        self.assertIn("# EXECUTION BOUNDARY", prompt)
        self.assertIn("Do not use AGY-native tools or MCP servers", prompt)
        self.assertIn("# OMITTED MIDDLE CONTEXT", prompt)
        self.assertIn("UNIQUE TOOL DESCRIPTION", prompt)
        self.assertIn("BODY HEAD", prompt)
        self.assertIn("RECENT TAIL", prompt)
        self.assertNotIn("MIDDLE SENTINEL", prompt)
        self.call(self.followup(first, history))
        prompt = self.calls[-1][0]
        self.assertIn("SELECT THE VARIATIONS YOURSELF 雪", prompt)
        self.assertIn("new result", prompt)
        self.assertNotIn("MIDDLE SENTINEL", prompt)

    def test_oversized_current_request_is_clipped_in_the_middle_but_anchored_at_end(self):
        request = "REQUEST HEAD " + ("á" * 50000) + " REQUEST MIDDLE " + ("雪" * 50000) + " REQUEST TAIL"
        self.call([{"role": "system", "content": "system"}, {"role": "user", "content": request}])
        prompt = self.calls[-1][0]
        self.assertLessEqual(len(prompt.encode("utf-8")), bridge._MAX_AGY_PROMPT_BYTES)
        self.assertGreaterEqual(prompt.count("REQUEST HEAD"), 2)
        self.assertGreaterEqual(prompt.count("REQUEST TAIL"), 2)
        self.assertNotIn("REQUEST MIDDLE", prompt)
        self.assertEqual(prompt.count("middle of current request omitted"), 2)
        self.assertIn("REQUEST TAIL\n\n# EXECUTION BOUNDARY", prompt)

    def test_compacted_prefix_starts_fresh(self):
        messages = self.followup(self.call())
        messages[0] = {"role": "system", "content": "compacted"}
        self.call(messages)
        self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def test_changed_tool_response_acknowledgement_starts_fresh(self):
        messages = copy.deepcopy(self.followup(self.call()))
        messages[-2]["tool_calls"][0]["function"]["arguments"] = '{"changed":true}'
        self.call(messages)
        self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def test_changed_model_tools_or_effort_starts_fresh(self):
        for extra in ({"model": "other"}, {"tools": []}, {"reasoning_effort": "high"}):
            with self.subTest(extra=extra):
                messages = self.followup(self.call())
                self.call(messages, **extra)
                self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def test_storage_metadata_and_empty_content_normalization_are_safe(self):
        self.responses = [result(), result(counters=usage(110, 12, 60, 4))]
        messages = copy.deepcopy(self.followup(self.call()))
        messages[-2].update(content="", reasoning=None, timestamp=123, finish_reason="tool_calls")
        self.call(messages)
        self.assertEqual(self.calls[-1][1]["conversation_id"], "conv-1")

    def test_hermes_tool_call_metadata_still_resumes(self):
        self.responses = [result(), result(counters=usage(110, 12, 60, 4))]
        messages = copy.deepcopy(self.followup(self.call()))
        call = messages[-2]["tool_calls"][0]
        call["call_id"] = call["id"]
        call["response_item_id"] = call["id"].replace("call_", "fc_", 1)
        self.call(messages)
        self.assertEqual(self.calls[-1][1]["conversation_id"], "conv-1")

    def test_hermes_canonical_json_arguments_resume_without_replaying_history(self):
        first_result = result()
        first_result.structured_output["tool_calls"][0]["arguments"] = '{"query": "current request", "nested": {"z": 1, "a": "é"}}'
        self.responses = [first_result, result(counters=usage(110, 12, 60, 4))]
        messages = copy.deepcopy(self.followup(self.call()))
        fn = messages[-2]["tool_calls"][0]["function"]
        fn["arguments"] = json.dumps(json.loads(fn["arguments"]), separators=(",", ":"), sort_keys=True)
        self.call(messages)
        self.assertEqual(self.calls[-1][1]["conversation_id"], "conv-1")
        self.assertIn("new result", self.calls[-1][0])
        self.assertNotIn("UNIQUE TOOL DESCRIPTION", self.calls[-1][0])
        self.assertNotIn("System: system", self.calls[-1][0])

    def test_invalid_arguments_are_not_normalized_into_another_call(self):
        for changed in ("{invalid ", "{}"):
            with self.subTest(changed=changed):
                first_result = result()
                first_result.structured_output["tool_calls"][0]["arguments"] = "{invalid"
                self.responses = [first_result, result()]
                messages = copy.deepcopy(self.followup(self.call()))
                messages[-2]["tool_calls"][0]["function"]["arguments"] = changed
                self.call(messages)
                self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def test_retry_cannot_resume_an_already_consumed_conversation(self):
        self.responses = [result(), result(counters=usage(110, 12, 60, 4)), result(cid="fresh")]
        messages = self.followup(self.call())
        self.call(messages)
        self.call(messages)
        self.assertEqual(self.calls[1][1]["conversation_id"], "conv-1")
        self.assertEqual(self.calls[2][1]["conversation_id"], "")

    def test_failed_inference_discards_mutable_continuation(self):
        messages = self.followup(self.call())
        with patch.object(bridge.agy, "run", side_effect=agy.AgyError("interrupted")):
            with self.assertRaises(agy.AgyError):
                self.call(messages)
        self.call(messages)
        self.assertEqual(self.calls[-1][1]["conversation_id"], "")

    def test_concurrent_forks_only_one_resumes(self):
        messages = self.followup(self.call())
        barrier = threading.Barrier(2)
        observed = []
        def run(prompt, **kwargs):
            observed.append(kwargs["conversation_id"])
            barrier.wait(timeout=3)
            return result(cid=kwargs["conversation_id"] or "new", counters=usage(150, 20, 100, 8))
        with patch.object(bridge.agy, "run", run), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.call, copy.deepcopy(messages)) for _ in range(2)]
            for future in futures:
                future.result(timeout=5)
        self.assertCountEqual(observed, ["conv-1", ""])

    def test_stream_function_never_yields_a_success_chunk_on_error(self):
        with patch.object(bridge.agy, "run", side_effect=agy.AgyError("RESOURCE_EXHAUSTED")):
            with self.assertRaises(agy.AgyError):
                next(bridge.stream_completion({"model": "m", "messages": self.first}))


class ToolEnvelopeParsingTest(unittest.TestCase):
    def complete(self, text):
        response = result(tool=False)
        response.text = text
        with patch.object(bridge.agy, "run", return_value=response):
            return bridge.run_completion({"model": "m", "messages": [{"role": "system", "content": "system"}, {"role": "user", "content": "current task"}], "tools": TOOLS})

    def test_embedded_markdown_fences_and_empty_dict_do_not_hide_tool_call(self):
        # Regression case: a regex for Markdown JSON
        # fences occurs BEFORE an empty Python dict inside execute_code args.
        code = "import json, re\nraw_result = 'example'\njson_str = re.search(r'```json\\n(.*)\\n```', raw_result, re.DOTALL).group(1)\nitems = json.loads(json_str)\nunique_items = {}\nfor item in items:\n    sig = f\"{item['orderId']}_{item['title'][:50]}\"\n    unique_items[sig] = int(item['qty'])\nprint(sum(unique_items.values()))\n"
        args = json.dumps({"code": code}, ensure_ascii=False)
        envelope = {"tool_calls": [{"name": "execute_code", "arguments": args}], "content": ""}
        text = "```json\n" + json.dumps(envelope, indent=2) + "\n```"
        self.assertEqual(translate.extract_json_object(text), envelope)
        response = self.complete(text)
        self.assertEqual(response["choices"][0]["finish_reason"], "tool_calls")
        message = response["choices"][0]["message"]
        self.assertIsNone(message["content"])
        self.assertEqual(len(message["tool_calls"]), 1)
        self.assertEqual(message["tool_calls"][0]["function"], {"name": "execute_code", "arguments": args})

    def test_braces_quotes_backticks_unicode_and_newlines_survive_exactly(self):
        for code in ("print('}')", "print('{')", 'nested = {"content": "not the answer"}', "print('```json\n{}\n```')", "print('café 雪')\nprint(\"quoted\")"):
            with self.subTest(code=code):
                args = json.dumps({"code": code}, ensure_ascii=False)
                envelope = {"content": "", "tool_calls": [{"name": "execute_code", "arguments": args}]}
                text = "Here is the call:\n```json\n" + json.dumps(envelope, ensure_ascii=False) + "\n```"
                self.assertEqual(translate.extract_json_object(text), envelope)
                message = self.complete(text)["choices"][0]["message"]
                self.assertEqual(message["tool_calls"][0]["function"]["arguments"], args)

    def test_multiple_calls_are_extracted_once_with_distinct_acknowledgements(self):
        envelope = {"tool_calls": [{"name": "search", "arguments": json.dumps({"query": q})} for q in ("first", "second")], "content": ""}
        text = json.dumps(envelope)
        message = self.complete(text + "\n" + text)["choices"][0]["message"]
        self.assertEqual(len(message["tool_calls"]), 2)
        self.assertNotEqual(message["tool_calls"][0]["id"], message["tool_calls"][1]["id"])
        self.assertEqual([call["function"]["arguments"] for call in message["tool_calls"]], [call["arguments"] for call in envelope["tool_calls"]])

    def test_malformed_or_non_tool_prose_is_not_reinterpreted_as_a_call(self):
        for text in ("plain answer", "An example dict is {}.", 'Malformed {not_json {"content":"hidden"}}', '```json\n{"tool_calls": [broken], "content": ""}\n```'):
            with self.subTest(text=text):
                response = self.complete(text)
                self.assertEqual(response["choices"][0]["finish_reason"], "stop")
                self.assertEqual(response["choices"][0]["message"]["content"], text)

    def test_valid_top_level_preamble_does_not_override_response(self):
        envelope = {"content": "actual answer", "tool_calls": []}
        self.assertEqual(translate.extract_json_object('{}\n```json\n' + json.dumps(envelope) + '\n```'), envelope)


class AgyFailureTest(unittest.TestCase):
    def run_cli(self, event, stderr="", returncode=0):
        completed = SimpleNamespace(stdout=json.dumps(event), stderr=stderr, returncode=returncode)
        with patch.object(agy, "resolve_command", return_value="agy"), patch.object(agy.subprocess, "run", return_value=completed):
            return agy.run("tiny", model="m")

    def test_error_result_exposes_quota_detail(self):
        with self.assertRaises(agy.AgyError) as caught:
            self.run_cli({"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED: Individual quota reached"}})
        self.assertEqual(bridge._agy_error_status(caught.exception), 429)

    def test_missing_result_and_nonzero_exit_are_errors(self):
        for event, rc in (({"event": "init"}, 0), ({"event": "result", "result": {"status": "SUCCESS"}}, 1)):
            with self.subTest(event=event, rc=rc), self.assertRaises(agy.AgyError):
                self.run_cli(event, returncode=rc)

    def test_success_without_text_or_tool_output_fails_nonretryably(self):
        with self.assertRaises(agy.AgyNoUsableResponse) as caught:
            self.run_cli(
                {"event": "result", "result": {"status": "SUCCESS", "usage": usage()}},
                stderr='Print mode: soft-denying tool confirmation "CallMcpTool"',
            )
        self.assertIn("CallMcpTool", str(caught.exception))
        self.assertEqual(bridge._agy_error_status(caught.exception), 422)

    def test_passthrough_agent_excludes_default_and_inherited_mcp_tools(self):
        provider_root = Path(bridge.__file__).resolve().parents[1]
        definition = (provider_root / "agy-plugin/agents/hermes-passthrough.md").read_text()
        for setting in (
            "tools: []",
            "inheritMcp: false",
            "mcpServers: []",
            "excludeDefaultComponents: true",
            "subagent: false",
            "commandExecutionPolicy: off",
        ):
            self.assertIn(setting, definition)


class AgyStdinTest(unittest.TestCase):
    def test_headless_cli_autoapproves_tools_without_nested_sandbox(self):
        with patch.object(agy, "resolve_command", return_value="agy"):
            argv = agy.build_args(model="m", sandbox=False)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--sandbox", argv)

    def test_short_and_oversized_unicode_prompts_arrive_complete_over_stdin(self):
        for text in ("tiny", "old history\n" * 20000 + "User: latest é request\nTool result: current result"):
            with self.subTest(size=len(text)):
                completed = SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
                    "event": "result", "result": {"status": "SUCCESS", "response": "current answer", "usage": usage()}}))
                with patch.object(agy, "resolve_command", return_value="agy"), patch.object(agy.subprocess, "run", return_value=completed) as run:
                    response = agy.run(text, model="m", conversation_id="existing", effort="high")
                argv = run.call_args.args[0]
                wire = run.call_args.kwargs["input"]
                self.assertEqual(len(wire.splitlines()), 1)
                self.assertEqual(json.loads(wire), {"event": "user", "message": {"content": text}})
                self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")
                self.assertEqual(argv[argv.index("--conversation") + 1], "existing")
                self.assertEqual(argv[argv.index("--agent") + 1], agy.PASSTHROUGH_AGENT)
                self.assertNotIn("-p", argv)
                self.assertNotIn("--add-dir", argv)
                self.assertNotIn(text, argv)
                self.assertEqual(response.text, "current answer")

    def test_low_level_stream_uses_same_validated_stdin_path(self):
        event = {"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": usage()}}
        completed = SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(event))
        with patch.object(agy, "resolve_command", return_value="agy"), patch.object(agy.subprocess, "run", return_value=completed) as run:
            self.assertEqual(list(agy.stream("tail" * 50000, model="m")), [event])
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["message"]["content"], "tail" * 50000)


class HttpErrorTest(unittest.TestCase):
    def test_http_affinity_header_reaches_completion_for_json_and_sse(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for stream in (False, True):
                with self.subTest(stream=stream), patch.object(bridge.agy, "run", return_value=result(tool=False)), patch.object(bridge, "run_completion", wraps=bridge.run_completion) as completion:
                    connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                    try:
                        connection.request("POST", "/v1/chat/completions", json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": stream, "session_scope": "untrusted-body"}), {"Content-Type": "application/json", "X-Hermes-Session": "group-topic-1"})
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200)
                        response.read()
                        self.assertEqual(completion.call_args.kwargs, {"session_scope": "group-topic-1"})
                    finally: connection.close()
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=3)

    def test_buffered_and_streaming_quota_errors_are_http429_before_headers(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for stream in (False, True):
                for tools in ([], TOOLS):
                    with self.subTest(stream=stream, tools=bool(tools)), patch.object(bridge.agy, "run", side_effect=agy.AgyError("RESOURCE_EXHAUSTED: Individual quota reached")):
                        connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                        try:
                            connection.request("POST", "/v1/chat/completions", json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": stream, "tools": tools}), {"Content-Type": "application/json"})
                            response = connection.getresponse()
                            self.assertEqual(response.status, 429)
                            self.assertEqual(response.getheader("Content-Type"), "application/json")
                            self.assertEqual(json.loads(response.read())["error"]["type"], "rate_limit_error")
                        finally:
                            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
