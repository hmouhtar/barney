# Development and validation

Read the [Hermes operating instructions](hermes.md) and the shared
[workspace rules](../workspace/AGENTS.md) before you change the runtime.

## Documentation standard

Use ASD-STE100 Simplified Technical English for all project documentation.
Use short sentences and active voice. Give one instruction per sentence.
Use the same term for each component throughout the documentation.
Name each section after the component, operation or procedure it describes.
Preserve command syntax, file names and configuration keys.
Do not use em dashes or en dashes.

## Change preparation

1. Run `git status --short` and inspect existing changes in the affected files.
2. Confirm the active runtime and distinguish source defaults from live settings.
3. Give concurrent workers separate file ownership or isolated worktrees.
4. Keep credentials and private project data out of source and test output.
5. Do not restart an active task to apply an unrelated change.

Root `CLAUDE.md` points to the shared rules in `workspace/AGENTS.md`.

## Local checks

```sh
python3 container/test/chrome-tab-cleanup.test.py
bash -n barney
for script in container/*.sh host/*.sh mac/*.sh sketchup/*.sh; do
  bash -n "$script" || exit
done
```

Check Python syntax without executing startup code:

```sh
python3 - <<'PY'
import ast
from pathlib import Path
for path in [*Path('container').glob('*.py'), *Path('container/test').glob('*.py')]:
    ast.parse(path.read_text(), filename=str(path))
PY
```

Validate Compose without printing interpolated credentials:

```sh
docker compose config --quiet
git diff --check
```

Check relative links after moving or deleting Markdown files. Use `rg` to trace
removed paths through Dockerfile, Compose, startup scripts, CI, tests, and docs.
The GitHub workflow checks Compose, shell and Python syntax, browser cleanup,
the Mac channel and the SketchUp transport. It also installs the locked
bridge dependencies and checks that both runners import before discovery.
Image builds run additional Hermes and provider tests.

## Telegram bridge tests

Run the full suite with Python 3.11 or later and uv from the repository root.

```sh
(cd bridge && uv sync --locked && .venv/bin/python -m unittest discover tests)
```

The tests use fake agents and a fake Telegram bot. They cover routing, delivery,
background tasks, cancellation, recovery, formatting and session history.
A bare Python installation skips suites that need the agent SDK or Telegram.
To use the image's dependencies instead, run the following command.

```sh
docker exec barney sh -c 'cd /workspace/src && PYTHONPATH=bridge /opt/barney-bridge/.venv/bin/python -B -m unittest discover bridge/tests'
```

## SketchUp transport tests

Run `python3 -B -m unittest sketchup/test_mcp_server.py`. The test server
listens on a temporary loopback port. SketchUp can stay closed.

## Mac bridge tests

Run `python3 -B -m unittest discover -s mac/tests -v`. The transport tests use
local fixtures. They do not grant desktop permissions or prove native app
control. Keep transport checks separate from live Claude Code checks.

See the [Mac bridge guide](mac-helper.md#tests) for the native session setup
and a small live round-trip test. The host runs as an interactive Claude Code
project in a supervised tmux session on the Mac. Closing Terminal detaches
from that session. Test stale readiness and stalled task diagnostics separately
from a successful round trip. Do not replace the native host with a headless
model loop. Native computer use requires the interactive session.

## Hermes and AGY provider tests

Run the standard-library adapter regressions against the installed provider:

```sh
docker exec barney /opt/hermes/.venv/bin/python /workspace/src/container/test/hermes-antigravity-continuity.test.py
```

The suite uses mocked inference and an ephemeral local HTTP server. It covers
cumulative usage deltas, context rewrites, unique acknowledgements, retries,
concurrent forks, and quota responses for normal and SSE requests. It uses no
Google quota. The Dockerfile also runs it after applying the provider patch.

For the provider's full upstream suite, run `python -m pytest tests` in an
isolated copy of the pinned provider with Barney's patch applied and its dev
dependencies installed. Do not add test dependencies to Hermes's live environment.
See [adapter safeguards](hermes-agy-adapter.md) for semantics and limitations.

A provider patch or image change needs a rebuild. The pinned Hermes release
includes the Codex catalog and account-scoped cache fixes. The image applies
the continuity and headless-permission patches to
`/opt/hermes-antigravity-provider`. Verify each checkout has only its expected
diff. The model build step runs upstream tests in
`tests/hermes_cli/test_codex_models.py`, `tests/hermes_cli/test_models.py`,
`tests/hermes_cli/test_model_cache_swr.py`, and
`tests/agent/test_codex_cloudflare_headers.py`. Its temporary pytest dependencies
are removed after the check; pytest is not installed in the runtime environment.
A dashboard production build is included in the image and served at startup
with `--skip-build`.

## Runtime verification

After an authorized deployment, verify the installed adapter suite, fresh
Telegram polling health, and the dashboard login. A process check alone is not
an end-to-end delivery test. Use a user-initiated Telegram task for final delivery
verification. Do not send unsolicited test messages or replay uncertain actions.

Record the tests that ran and their results. Identify any integration tests
that you skipped. Record any service restart.
