# Hermes / AGY adapter safeguards

Barney patches `hermes-antigravity-provider`, pinned in `docker/Dockerfile`.
This document covers the provider patch; separate Hermes core patches are
documented beside the features they change.

## Headless permissions

The Hermes bridge invokes AGY headlessly with `--dangerously-skip-permissions`
and without AGY's additional `--sandbox`. AGY cannot prompt for MCP approval in
headless mode; without this flag it can return `SUCCESS` with no answer after a
soft-denied tool call. Barney's Docker container remains the execution boundary.
This setting applies only to Hermes's AGY bridge, not to interactive AGY. The
passthrough agent still declares no tools and no inherited MCP
servers; Hermes owns tool calls. This approval bypass does not grant AGY access
outside the container or its mounted paths.

## Token accounting

AGY print mode reports cumulative usage for its remote conversation, including
any internal reader/model steps. Passing those counters directly to OpenAI
clients makes each continuation count earlier requests again. Hermes then also
mistakes accumulated usage for the current context size and compresses too early.

The adapter remembers the last successful counter snapshot only for a validated
continuation. It subtracts each counter separately before returning usage.
AGY's `input_tokens` and `cache_read_tokens` are separate buckets; OpenAI's
`prompt_tokens` is their sum. Output already includes thinking, which is exposed
as a detail rather than added twice. `total_tokens` is recomputed from the
request's prompt and output totals. The AGY aggregate `total_tokens` is ignored.

A new remote conversation starts from zero. Missing, malformed, negative, or
regressing counters fail explicitly and discard continuation state. The next
request starts a new AGY conversation; no guessed usage is returned.

These are model usage counters, not Google's subscription quota formula. Cache
usage and provider quota depletion must not be equated without provider evidence.

## Conversation ownership

Opening user text is not a session identifier. The adapter assigns unpredictable
IDs to its returned tool calls and remembers the expected transcript including
that assistant response. A continuation must acknowledge that response, preserve
the previous transcript, and use the same model, tools, and reasoning effort.
Only the newly appended tool/user messages are sent to AGY; tool schemas are sent
once when a remote conversation starts.

Continuation entries are consumed under a lock before inference. A retry or
concurrent fork can therefore never mutate the same remote conversation twice.
Changed history, compaction, changed tools/model/effort, or a modified assistant
response starts a fresh conversation. Failed inference also discards reuse,
because the remote conversation may already have changed. The state cache is
bounded to 256 outstanding continuations; eviction safely starts a fresh one.

Text replies can continue when Hermes sends `X-Hermes-Session`, configured by
`providers.antigravity.session_affinity_header`. The header is only a lookup
scope. Hermes can share it across delegated and auxiliary calls, so the adapter
also requires the exact acknowledged transcript and unchanged request settings.
Atomic consumption permits only one concurrent branch or retry to resume a
remote conversation. Missing scope, changed history, or compaction starts fresh.
The bridge does not accept a session scope from the JSON request body.
This adapter does not deduplicate Hermes
agent tasks or prevent a retried request from performing another inference;
it prevents the retry from appending to an already-mutated remote conversation.

Valid function argument JSON is compared canonically. Hermes removes JSON
whitespace and sorts keys before replay; these changes must not discard a valid
continuation. Malformed argument text remains exact, and changed argument values
still force a fresh conversation.

## Bounded prompt delivery

Every prompt goes directly to AGY through its native `--input-format stream-json`
stdin protocol as one `event: user` message. Prompt text is absent from argv.
This avoids OS argument limits without delegating prompt loading to a model.

The old file handoff could lose the latest user request and tool results:
AGY's `view_file` truncated a long read at 46,080 bytes, and the reader sometimes
answered without fetching the remainder. Direct stdin delivery removes that
failure path for both fresh conversations and continuations. It also avoids the
reader's extra inference steps. The adapter still sends text only.

AGY itself can silently truncate a very large stdin message from the end before
its internal checkpointing pass. If truncation removes the latest request,
the model can repeat an earlier answer.

The adapter now limits the complete rendered message to 160,000 UTF-8 bytes. On
an oversized cold replay it retains the opening instructions and tool schemas,
the recent tail and tool results, and both copies of the current request. It
replaces older middle context with an explicit omission marker. An unusually
large current request is itself capped at 32,000 bytes by retaining its opening
and tail, so the final anchor cannot be displaced. This bound is separate from
Hermes token compression.

Every request explicitly identifies the latest user request before and after
the conversation context. A final execution boundary tells Gemini to answer
presence/status checks directly, not resume an older task, and to return Hermes
function calls as JSON instead of invoking AGY-native tools. Tool continuations
retain that current target beside the new results. Compaction can otherwise
make a completed task appear active again. Preserving
text-turn continuity reduces those full-history replays. Explicit framing also
covers cold starts, eviction, and Hermes compaction. These are transport and
prompt safeguards, not a guarantee of correct model reasoning.

Tool responses are decoded as intact JSON objects. Code arguments can contain
Markdown fences, braces, nested JSON, and escaped newlines. Splitting on fences
or counting braces can select an embedded Python dictionary and silently turn
an intended tool call into a visible text reply. The decoder preserves argument
strings and extracts each call once; it does not salvage nested objects from a
malformed outer envelope.

## Tool boundary

The AGY passthrough agent is only an inference transport. Its agent definition
sets `excludeDefaultComponents: true`, `inheritMcp: false`, an empty MCP server
list, and an empty tool list. The prompt also explicitly confines tool calls to
Hermes's JSON envelope. During a long replay, AGY can still attempt a
native tool call for a stale request. Headless mode normally denies such a
call. The [headless permissions](#headless-permissions) patch
removes that denial. The empty agent tool and MCP lists and the execution
boundary prompt are now the only guards against AGY-native tool use. Treat an
AGY-native tool call in logs as a regression.

This is necessary even with `tools: []`: AGY 1.2.x can still inject default or
inherited MCP components unless they are explicitly excluded. In headless mode,
an inherited MCP request that requires approval is soft-denied and AGY may exit
successfully without assistant text.

## Errors and streaming

All HTTP inference is buffered before response headers, including requests with
`stream=true`. Successful requests still return OpenAI SSE when requested, but
text arrives after inference completes. This allows quota exhaustion to return
HTTP 429 with `rate_limit_error`, rather than HTTP 200 followed by a false success.
Other provider failures return HTTP 502 with `server_error`. An AGY ERROR result,
missing terminal result, or nonzero process exit cannot become a successful reply.
An AGY `SUCCESS` result with neither assistant text nor a valid tool envelope is
also rejected. It returns HTTP 422 so Hermes treats the deterministic adapter
failure as non-retryable instead of replaying the same large prompt and consuming
quota three more times.

## Verification

The standard-library suite is `container/test/hermes-antigravity-continuity.test.py`.
The same suite is included in the provider patch as `tests/test_barney_continuity.py`.
It covers usage deltas/reset/errors, acknowledgement, compaction, model/tool/effort
changes, identical requests, retries, concurrent forks, and HTTP quota status on
buffered and SSE paths. It also checks Hermes argument canonicalization and exact
stdin delivery of oversized Unicode prompts. The cold-replay regression verifies
the 160 KB UTF-8 ceiling, tool-schema and recent-tail retention, explicit middle
omission, final current-request anchor and execution boundary, and safe clipping of oversized Unicode
requests. All tests stub inference; they use no Google quota.
The suite also verifies that the passthrough agent excludes default and inherited
MCP tools, and that a successful but empty AGY result fails once with HTTP 422.

Run against the installed provider:

```sh
docker exec barney /opt/hermes/.venv/bin/python /workspace/src/container/test/hermes-antigravity-continuity.test.py
```

Automatic background review is disabled in `config/hermes-config.yaml`. The
SOUL delegation rules are behavioral instructions, not an enforced task lock.
