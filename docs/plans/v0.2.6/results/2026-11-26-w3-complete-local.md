# W3 Local Completion - 2026-11-26

Result: W3 passes in source mode with SQLite and a deterministic local provider.
This supplements [the recovery evidence](2026-11-26-w3-recovery-local.md);
it is not W4 completion, packaged acceptance, a merged PR or a release sign-off.
Branch: `feat/v0.2.6`; changes are uncommitted.

## Candidate And Environment

- Frontend: `127.0.0.1:15173`; disposable gateway: `127.0.0.1:18081`.
- Database: `/private/tmp/caberos-v026-qa/data/agentos.db`; normal development
  services and database were not replaced.
- Mock provider: `127.0.0.1:18001`; synthetic models `qa-a` and `qa-b`.
- Execution still uses `start_run -> run_agent -> Pipeline -> Harness`.
- Chromium verification used the Playwright MCP browser against the real QA
  frontend/backend, not mocked frontend API responses. Only the lost-response
  test wrapped `window.fetch` to discard one already-accepted POST response.
- Backend: Python 3.12, SQLAlchemy/SQLite. Frontend: React/Vite development mode,
  including StrictMode's overlapping mount requests.

## Checks

Run from `backend/`:

```sh
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run pytest -q
```

Result: Ruff passes; **2045 passed, 4 skipped, 48 warnings**. This includes
direct-chat lifecycle, concurrent tool persistence/approvals, scheduler,
notification, pipeline and room regressions.

Run from `frontend/`:

```sh
npm run test
npm run build
npm run lint
```

Result: **42 files, 342 tests passed**; TypeScript/Vite build and lint pass.
Existing Vite config/chunk-size and repository lint warnings remain.

Regression tests were first observed failing for lost navigation drafts,
changing send keys after uncertain delivery, retry replay, parallel approval
resume status, parallel/nested questions, missing pre-completion checkpoints,
concurrent notification delivery insertion and late acknowledgements erasing
new drafts. Approval resume is also asserted before the approved tool finishes,
not only at its terminal event. The final suites include these fixes and the
StrictMode history race.

## Browser Results

1. **Streams, history and navigation (A08).** Room
   `99861abd-3e41-42ef-b862-af3247a52cfe` held Researcher's stream behind the
   provider barrier while Writer finished. Cards stayed in submitted order.
   Added 55 notes, loaded earlier history, selected Writer, chose a reply and
   typed a draft. Navigation away/back restored draft, recipient and reply,
   reader position and all 55 notes, including with terminal rather than active
   source invocations. A browser-found StrictMode cursor race was fixed and
   locked down in `Rooms.test.tsx`.
2. **Input isolation and keyboard submission (A09).** Room
   `0eae431f-701c-47f2-b45b-694bf77d5b5d` showed two simultaneous independent
   multi-select questions. Selected `dev` and `staging` for Researcher and
   pressed Enter: persisted response was `dev, staging`, Researcher completed
   and Writer's question remained pending. Answered Writer separately with
   Enter. The reducer/control tests also cover parallel questions within one
   invocation, including a nested sub-agent question. Earlier recovery evidence
   covers approval denial and Stop while a sibling waits for input.
3. **Lost response and submission replay (A10).** Room
   `abb2419b-d2f1-4bef-b5a1-85f83242dc08` discarded an accepted message response.
   The draft remained; resending acknowledged the original message
   `dd3974e8-126d-47c5-93e9-cb9281ec0374`, with one invocation, not another
   model start. Draft cleared only after acknowledgement. A separate regression
   verifies an acknowledgement cannot erase a newer draft typed in flight.
4. **Hard gateway crash at three boundaries (A11/A17).** Before `SIGKILL`,
   admission room `ad200243-6a28-4dda-959d-189475732904` had two durable pending
   invocations and no runs; stream room `f885a3a4-0ad1-4344-b49a-39980e0596fc`
   had two live runs with durable partial text; room
   `89c90346-0e00-486e-9b31-39aacd9ea984` showed an approval for Researcher and
   an input question for Writer. Restart against the same DB interrupted all
   six invocations. Pending approvals were empty, pending input was cancelled,
   tool history remained, and no live controls survived. Both streaming runs
   retained their checkpoint text. Reposting admission key `admission-once`
   returned the original message `ba237fa4-fa75-4456-830f-f92c5a36ee6a`.
   Provider counters were **`qa-a=5, qa-b=5` both before and after restart**:
   no automatic model/tool replay.
5. **Explicit linked retry (A10).** Retrying the interrupted stream assignment
   created message `369b6b4c-dc97-4c81-99cb-a53c36639e98`, linked to source
   `ced452d7-81f7-4a3d-8785-0d903b94f728`, with new run
   `b2ee5ef2-c750-4916-9ade-e6cb2489062e`. Reposting retry key
   `explicit-retry-once` returned that same attempt. Stopped only this retry
   through its UI card; the original interrupted cards were unchanged.
6. **Notifications and trace attribution (A17).** Followed the emitted room
   notification URL with a run hash after clearing that room's saved page
   depth. The older source message hydrated outside the latest 50 messages.
   Opened its trace at
   `/traces/5277deb8/62367bd5-d6d8-4425-a0fb-816685199b2a`: correct Researcher,
   `room_mention` trigger and W3-ORDER input appeared in Messages.
7. **Cost provenance (A17).** Room cards show Cost unknown for unpriced mock
   calls, not a free run inferred from a raw zero. Tests cover a reported zero,
   estimated positive cost, explicitly unknown positive cost and a legacy zero.
   Model-call receipts are projected without adding run aggregates a second
   time. Live shared message rendering does not display unproven token-cost
   defaults as priced turns.
8. **Console follow-up.** Authentication 401 before installing the saved QA
   cookie and 502s during intentional gateway downtime were expected. The
   unexpected notification-delivery 500s reproduced a unique-key insertion
   race across tabs. An atomic upsert fixes it; a deterministic separate-session
   barrier test passes, and three simultaneous real-browser reports returned
   `[200, 200, 200]` after restarting the gateway with the fix.
9. **Approval resume and provider failure.** Granted Allow once with Enter in
   room `02519fa2-7b91-4c8b-9fe6-146a3383ce83`. Run
   `9dc3b596-c3e3-48bb-8444-9c0d34f342a0` completed; SSE replay included a
   running transition with the exact same call/approval IDs after approval,
   and no stale approval control remained. The preceding held-stream probe
   in room `23e26812-1840-441b-83db-5f02d3dbe765` reached the existing model
   idle timeout: its status became failed, partial text stayed visible and its
   explicit error was Model stream was idle for 60s. The correlated approval
   resume event was present there too; that probe was a failure-path check,
   not a successful completion.

## Reproduction Fixtures

- `backend/tests/fixtures/room_lifecycle_provider.py`:
  SHA-256 `fc5fddcdff05bdcb3cd1f6fa20b2146871796bb32c32460341f59e68aa01bae1`.
- `backend/tests/fixtures/room_lifecycle_gateway.py`:
  SHA-256 `8423049f414f7e641554349372a233160ee2fd79b386d29e458a3c28282e1188`.

Run these explicitly with `uv run python tests/fixtures/<file>` from `backend/`;
they are not production entrypoints. Use isolated `AGENTOS_DB_PATH`,
`AGENTOS_SECRET_KEY_PATH`, workspace/home/knowledge/skill roots, disabled model
catalog auto-refresh and `AGENTOS_HITL_TIMEOUT=0`. Point two configured synthetic
agents to the fixture's OpenAI-compatible `/v1` endpoint, models `qa-a`/`qa-b`;
allow `agent_ask_user` and require approval for `datetime_now`.
Start Vite on 15173 with `VITE_API_PROXY=http://127.0.0.1:18081`.
Never run the admission-barrier entrypoint against the normal development DB.

Markers select the provider behavior: `W3-ORDER` holds Researcher until
`GET /qa/release?key=qa-a:order`; `W3-MULTI` asks independent multi-select
questions; `W3-RECOVERY` waits on approval/input; `W3-STREAM` checkpoints text
then holds the stream. `GET /qa/state` reports request counts. The QA gateway
holds `W3-ADMISSION` after room admission but before `start_run`; crash this
gateway rather than resolving the barrier.

## Boundaries

- Hard crashes retain the latest committed checkpoint; an uncommitted suffix
  since the one-second checkpoint boundary can be lost. Stop/failure flush the
  complete buffered parent output. Completed/narration output reuses checkpoint
  rows rather than duplicating messages.
- Saved room drafts/selection/scroll live in per-tab session storage; they are
  not cross-device drafts. Unavailable browser storage falls back to memory.
- W4 file/revision delivery, A17's file portion, packaged macOS/Windows,
  Postgres runtime, real-provider and full W5 release acceptance are not signed
  off here. No paid-provider calls, commit, push, tag or publication occurred.
- Existing trace formatting still exposes raw zero aggregate/call amounts even
  when the inspector labels their source unknown, and the trace return action
  still says Open in chat for room runs. These existing trace-page integration
  issues are recorded in W5; W3 room cards and notification destinations do not
  inherit those projections.
