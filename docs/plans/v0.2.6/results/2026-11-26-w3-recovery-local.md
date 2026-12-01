# Local Evidence - W3 Streaming And Recovery

Date: 2026-11-26
Scenario IDs / workstream: partial A08-A11 and A17; W3 remains in progress.
Candidate: `bd92744` plus uncommitted `feat/v0.2.6` worktree changes.
Environment: macOS, local Chrome, source-mode FastAPI/Vite, isolated SQLite
`/private/tmp/caberos-v026-qa/data/agentos.db`. No normal development database
replacement, paid provider requests, commits or pushes.

## Implementation Under Test

- Room dispatch continues to call the existing
  `start_run -> run_agent -> Pipeline.handle_inbound -> Harness` path.
- The room stream reducer preserves narration before tools, deduplicates SSE
  IDs, separates sub-agent output and clears answered questions during replay.
- Room detail hydrates messages owning active invocations outside the latest
  timeline page. A same-room message read refreshes those invocations when they
  finish. The pagination cursor follows the contiguous history page, not an
  older active message inserted into the timeline.
- Terminal room cards reuse `MessageRow` for existing durable run messages.
  A sub-agent's latest answer is not substituted for the parent answer.
- The shared pipeline flushes unfinished parent output on Stop/exception and
  failed outcomes. This is not a room-specific execution implementation.
- Startup cancels process-orphaned elicitations and records interrupted tool
  history, without answering or resuming them.

## Automated Checks

Commands from `backend/`:

```sh
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run pytest -q
```

Final candidate run: **2036 passed, 4 skipped, 48 warnings**. Ruff check and
format check passed. This includes the shared-pipeline partial-output fix and
room/dashboard cancellation and exception regressions.

Targeted regression commands:

```sh
uv run pytest -q tests/test_room_lifecycle.py tests/test_rooms.py tests/test_room_context.py tests/test_notifications.py
uv run pytest -q tests/test_pipeline.py tests/test_room_lifecycle.py tests/test_parallel_approval_persistence.py
```

The first targeted set passed **47 tests**. The second passed **17 tests**
before expanding the partial-output cases to both room and dashboard channels.
Regression tests first failed on stale replayed input, sub-agent answer
substitution and missing partial text; they passed after their respective fixes.

Commands from `frontend/`:

```sh
npm run test
npm run build
npm run lint
```

Full frontend suite: **334 passed**; build and lint passed. After a conservative
unknown-zero-cost label adjustment, the focused room suite passed **17 tests**
and build/lint passed again. Existing Vite configuration/chunk-size and lint
warnings remain visible.

Local logs are under `/private/tmp/caberos-v026-qa/logs/w3-*`.
Backend warnings include existing dependency deprecations, Office preview
limitations and aiosqlite worker teardown warnings. The four skips are not
evidence of live sandbox enforcement.

## Browser Procedures And Actual Results

FastAPI ran on `127.0.0.1:18081`; Vite on `127.0.0.1:15173`. A local
OpenAI-compatible fixture ran on `127.0.0.1:18001`. Its fixture source is
`/private/tmp/caberos-v026-qa/w3_provider.py`, SHA-256
`926511d470254225c9bb94e12737f85f2a2480dcc9fc5609c53d46dd2b7587d4`.
This is a disposable local fixture, not the completed W0 fixture catalogue.
The fixture uses explicit release events for held completions.

1. Created a two-member controls room. Each member emitted its own approval
   request. Reload retained two separately attributed approval cards.
2. Denied Researcher's clock request. Writer remained awaiting approval.
   Browser CLI automation stalled; Researcher's held completion consequently
   hit the configured 60-second idle timeout. This was an observed failure,
   not a successful Stop test. Switched from agent-browser to Playwright MCP.
3. Allowed Writer's clock request. Writer asked "Which QA environment?".
   Reload retained the question and input control. Explicitly retried the
   failed Researcher, stopped that new attempt, then answered Writer's `dev`
   option. Writer completed independently; the retry remained stopped.
   The retry message retained `retry_of_message_id` pointing to the original.
4. Created a fresh completion-order room. Held Researcher after partial output
   while Writer completed. Added 55 notes and reloaded. The original assignment
   remained visible outside the latest 50-message page; Researcher still
   preceded Writer. "Load earlier messages" retrieved every intervening note.
   Releasing Researcher completed the first card without reordering siblings.
5. Created a fresh restart room and verified two awaiting-approval runs and
   two Allow controls. Killed only the disposable gateway process on `18081`
   and restarted it against the same QA database. Both invocations converged
   to interrupted; pending approval list became empty; no live approval
   buttons remained. No explicit retry was issued.
6. After the shared partial-output fix, created a fresh one-member room,
   denied the clock request, waited for visible partial text and clicked Stop.
   The invocation became stopped. Its durable history contained the tool
   record and the exact partial assistant text. Reload preserved both.

Fixture model-request counts were `qa-a=5, qa-b=6` before gateway restart,
then `qa-a=7, qa-b=6` after the final one-member Stop test (two expected new
Researcher requests). Restart itself did not start another model request.

## Remaining W3 Gates

This is partial local evidence, not W3 sign-off or W5 acceptance.
These were the outstanding checks at this record's completion; subsequent W3
results are in [the completion evidence](2026-11-26-w3-complete-local.md).

- Restore draft, selected recipients/reply and reader scroll position across
  room navigation; verify scroll anchors during concurrent output.
- Finish room-aware notification/deep-link and trace attribution checks.
- Review resumed approval status, multiple simultaneous input questions,
  keyboard/multiselect input and interrupted pending-tool controls.
- Finish transport-failure submission/retry idempotency and pricing-provenance
  checks. A raw zero run aggregate is not evidence that a model call was free.
- Cover gateway crash mid-stream and admission-before-launch in browser
  integration, beyond the automated orphaned-invocation test.
- No real-provider, packaged macOS/Windows or Postgres runtime acceptance was
  performed. W4 files and W5 integrated release gates remain open.
