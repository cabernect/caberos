# v0.2.7 W0 — Contracts & Deterministic Fixtures: evidence record

Date: 2026-12-03.
Worktree: `agentos-v0.2.7` on `feat/v0.2.7`, based on `origin/main` `ee1fc2d`
(v0.2.6 release merge). Planning commits: `15d72f0` (plans), `14d9606`
(decision-lifecycle probe tests).
Preserved worktree: `foundation-agentos` on `feat/v0.2.6` at `ee895d1` with the
uncommitted memory-layer refactor + post-run trace changes. That tree is the
W4 review candidate, not part of this branch.

## Environment

- macOS (Darwin arm64), backend tests via `cd backend && uv run pytest`.
- SQLite via aiosqlite (default test path); no Postgres run in W0.
- Probes are strict `xfail`: `uv run pytest -q tests/test_decision_lifecycle_probes.py`
  reports `2 xfailed`; with `--runxfail` both fail as expected (below).

## Probe evidence (defects reproduced)

`backend/tests/test_decision_lifecycle_probes.py`:

- `test_timed_out_elicitation_is_not_marked_answered` — mediator timeout path
  (`syscall/mediator.py` ~L1198) unconditionally writes `status="answered"`
  with an empty response and `outcome="ok"`. Wanted: a distinct `expired`
  terminal state, `responded_by="system_timeout"`, `outcome="expired"`.
  With `--runxfail`: **fails** (status stays `answered`, outcome `ok`).
- `test_respond_to_elicitation_with_dead_waiter_is_rejected` —
  `api/elicitation.py` `respond_to_elicitation` (~L71–112) persists the
  answered row before checking that the in-memory waiter still exists, then
  raises HTTP 500 when `elicitation_registry.resolve` finds no pending
  event. Wanted: 409 conflict, row stays `pending`. With `--runxfail`:
  **fails** (row persisted `answered`, then 500).

Both tests stay `xfail(strict=True)` until W1 lands the fixes, then flip to
regular regression tests (remove the markers).

## Decision lifecycle map (writers / readers)

Writers:

- `syscall/mediator.py` — approval gate L248–360, `_await_approval`
  L856–1045 (conditional pending-only DB write ~L1019, session-allowlist
  sweep L1002, schedule `auto_approve` bypass L332, `is_test` bypass L337),
  `_handle_elicitation` L1047–1245 (timeout → unconditional `answered`
  overwrite ~L1198, `is_test` auto-answer ~L1124).
- `api/elicitation.py` `respond_to_elicitation` L71–112 — persists answered
  before registry resolve (dead-waiter bug above).
- `api/approvals.py` — persist-then-resolve via `retry_locked_transaction`.
- `approval_registry.py` — RememberScope exact/same_verb/pattern/capability.
- `main.py` `reconcile_pending_approvals` L231–296 (stale →
  interrupted/system_restart), `reconcile_pending_elicitations` L299+
  (→ cancelled/system_timeout).
- `run_manager.stop_run` L379–391; scheduler `_cancel_occurrence` L458–470
  calls `stop_run`.
- `event_persistence.py` `RunEventPersister` — `pending_approval` event
  ~L288 creates `approval_required` notification with `action_path`.

Readers / projections:

- `services/observability_timeline.py` L524–648 — projects approvals /
  elicitations; pending approval without audit/message becomes
  `status="pending_approval"` tool_call root; decision events only when
  `decided_at`/`responded_at` set.
- `services/tool_status.py` — outcome → tool-event status map
  (ok→complete, denied, error→failed, timeout, interrupted; unknown→failed).
- `services/observability_filters.py` — `tool_status=pending_approval`
  filters on pending `ApprovalRequest` rows.
- `rooms.py` `_context_status` L403–412 — run statuses incl.
  `awaiting_approval`; `ACTIVE_RUN_STATUSES = {pending, running,
  awaiting_approval}`.
- Models: `ApprovalRequest` statuses pending/approved/rejected;
  `ElicitationRequest` pending/answered/cancelled; `AuditRecord.outcome`
  ok/denied/error/timeout/interrupted (`models/audit.py` L35).
  `Run.status` L17–19: pending/running/awaiting_approval/completed/failed/
  stopped/interrupted.

Frontend consumers (~30 files): `Conversation.tsx`, `ToolCallBlock.tsx`,
`approval-card.tsx`, elicitation prompt components, `rooms/stream.ts`,
`lib/types.ts` (`ToolCallEvent.status` L706–714, `Approval` L746–756,
`Schedule`/`SchedulePayload` L804–859), `lib/traceFormat.ts`, `lib/api.ts`
(approvals L1363–1383, elicitation L1385–1390, schedules L1536–1578).
Backend test anchors: `test_elicitation.py`, `test_channel_approval.py`,
`test_approval_registry.py`, `test_parallel_approval_persistence.py`,
`test_observability_timeline.py`, `test_scheduler.py`, `test_home.py`,
`test_correlation.py`, `test_subagent_isolation.py`.

## Contract examples settled in W0

These are the concrete examples D01–D07 are tested against; wire names and
schema details stay additive-only until W1 contract tests land.

### D01 — one lifecycle per decision kind

- `ApprovalRequest.status`: `pending` → `approved` | `rejected` | `expired` |
  `cancelled` | `interrupted`. Timeout writes `expired` (not `rejected`);
  stop/restart writes `cancelled`/`interrupted` with `decided_by` =
  `system_timeout` / `system_restart` / `operator:<id>` as today.
- `ElicitationRequest.status`: `pending` → `answered` | `expired` |
  `cancelled` | `interrupted`. Timeout writes `expired` with empty
  `response` preserved as NULL/empty **and** `outcome="expired"` on the
  audit row — never `answered` + `outcome="ok"`.
- Answered requires a human/test responder (`responded_by` set); expired /
  cancelled / interrupted have no answer content.
- `AuditRecord.outcome` gains `expired` (additive vocabulary; existing
  ok/denied/error/timeout/interrupted unchanged). `tool_status.py` maps it
  to a new tool-event status `expired` — additive, unknown statuses already
  fail closed to `failed` for old rows.

### D02 — single resolution, race honesty

- Resolution order: validate row is `pending` → validate a live waiter
  exists in `elicitation_registry`/`approval_registry` **or** the owning run
  is still active → persist terminal transition in one transaction → resolve
  the in-memory waiter → emit event. Dead waiter + pending row → 409, row
  stays `pending` for reconciliation (probe 2).
- Timeout and operator answer race on the same conditional update
  (`WHERE status='pending'`); loser gets 409 with the winner's status.
- Duplicate resolution of an already-terminal decision → 409 (or idempotent
  200 returning current state — pick one in W1; contract requires the API to
  return the authoritative status either way, never re-execute).
- After approve, mediator re-checks run liveness and authority before
  executing the gated call; a decision never authorizes replay after
  expiry/stop/restart — continuation is an explicit new run.

### D03 — wait policy is explicit, bounded, honest

- Wait policy is resolved once when the decision is created and stored on
  the row (additive column or JSON field): `{"action": "expire"|"keep_waiting"|"remind_then_expire",
  "timeout_seconds": int|null, "deadline_at": iso|null,
  "source": "agent"|"channel"|"global"}`.
- Defaults: global `hitl_timeout` (300s) → `expire`. Per-agent/channel
  overrides may pick `keep_waiting` (explicit opt-out, must be visible in
  UI) or `remind_then_expire` (one reminder, then expire).
- `hitl_timeout=0` legacy semantics = `keep_waiting` — mapped explicitly,
  not silently reinterpreted.
- Deadline is computed server-side at creation; UI countdown is a
  projection, never the authority.
- Waiting runs are never idle-closed and never counted as model-stream
  activity; reminders are notifications, not decisions.

### D04 — mandatory vs routine gate matrix

Grounded in `capabilities/effects.py` (trusted server-side classification,
model cannot downgrade) plus the dumped registry:

| Class | Examples (declared effects) | Delegated-mode behavior |
|---|---|---|
| Read-only, no egress | `read_file`, `search_files`, `doc_*`, `memory_recall`, `skills_*`, `capabilities_*`, `browser_observe/extract/close` (read), `read_terminal`, `read_subagent`, `artifact_inspect/history`, `datetime_now` | routine — no prompt |
| Workspace-write, no egress, non-destructive | `write_file`, `edit_file`, `artifact_create/revise/adopt/restore`, `memory_store/update/remember_fact` | routine inside workspace; memory writes never expand permissions |
| Local execute | `close_terminal` (local_execute) — bounded | routine |
| External write / destructive declared | `terminal` (destructive+external_write+local_execute+workspace_write, egress), `browser_act` (external_write, egress), `run_subagent` (all four mutating effects — but mediates through parent, is_sub_agent) | **mandatory** — always prompts under Delegated; cannot be bypassed by yolo/channel/session/schedule/test shortcuts |
| Egress read-only | `web_search`, `web_fetch`, `browser_open`, `image_generate/edit` (egress=True, require_approval=True today) | mandatory unless operator grants a scoped routine waiver; egress is the risk, not the read |
| MCP tools | egress=True always; effects from annotations; `require_approval` server-level; unannotated → `DEFAULT_MUTATING` (external_write) | server `require_approval` honored; mutating/unknown effects mandatory |
| `agent_ask_user` | read effect but is the elicitation path itself | always allowed — it *is* the HITL channel, not a gated action |

Precedence (enforced in `mediate`, order matters): capability grant →
restrictions/sub-agent narrowing → mandatory-effects gate → channel policy →
session allowlist → schedule auto_approve → is_test auto-resolve → prompt.
`yolo_mode` skips prompts but **never** the mandatory-effects gate under
Delegated (yolo stays "bypass everything" as its own explicit mode).
`is_test` auto-resolution stays but is recorded `responded_by="test"` /
`decided_by="test"` and never counts as human-decision evidence.

Plan Mode: **not implemented** — only referenced in comments
(`capabilities/registry.py` L23, `effects.py` L5). D04 contract notes it as a
future consumer of `effects`; W0 does not assume it exists.

### D05 — conversational scheduling surface

- Reuse `api/schedules.py` + `scheduler.py`; no new engine.
- Agent-facing mediated tools (new capabilities, opt-in via `capabilities` —
  see open question below): `schedule_list`, `schedule_get`,
  `schedule_preview` (read-only), `schedule_propose` (returns normalized
  proposal for confirmation, does not persist), `schedule_create`,
  `schedule_update`, `schedule_pause`, `schedule_resume`.
- Activation boundary: create/update/resume persist only after an approval
  bound to the **normalized** config (trigger+timezone+task_prompt+agent_id+
  auto_approve+max_cost). Preview/propose are read-only and never activate.
- `auto_approve` inside a schedule config is itself part of the approved
  proposal — the operator sees exactly which capabilities future runs may
  skip prompts for. It can only name capabilities inside the agent ceiling.
- Delivery: current scheduler only emits dashboard notifications
  (`event_persistence`/notification path; `_execute` → run → notification).
  **W0 finding: no external-channel delivery route exists.** Contract
  therefore scopes v0.2.7 delivery to "dashboard notification + run link";
  channel delivery is deferred unless W5 adds it explicitly.
- Retry identity: schedule tools carry a client-supplied
  `idempotency_key`/`expected_revision`; retries return the existing row,
  stale edits get 409.

### D06 — memory review posture

The dirty `foundation-agentos` tree is the W4 candidate (see inventory
below). W0 records only interface questions, not approvals:

- `CONTEXT.md` (dirty) adds glossary terms (Operator Decision, etc.) —
  clean worktree `CONTEXT.md` lacks them; reconcile at W4, not now.
- Dirty `AGENTS.md`/`TECHNICAL.md`/website memory docs rewrite memory
  semantics to "close-time learning" — must be re-verified against the
  committed text before adopting.
- Open questions for W4.1–W4.9: identity vs notebook separation, migration
  of existing `MEMORY.md` rows, per-run snapshot pinning, bounded recall
  at run start (`harness/loop.py` dirty hunk), incremental coverage,
  episodic summaries, trace receipts.

### D07 — compatibility inventory (enumerated before new states ship)

Status consumers that must be updated or proven unaffected when
`expired`/`awaiting_input`-style states land:

- Backend: `models/run.py` status comment, `models/elicitation.py` /
  `models/approval.py` status comments, `run_manager.py` L87/111/193–197
  (awaiting_approval tracking), `rooms.py` L24–25/135/407–411,
  `skills/service.py` `ACTIVE_RUN_STATUSES`, `memory/episodic.py` +
  `memory/auto_extract.py` + `memory/history_queries.py` terminal-status
  sets, `main.py` reconcilers, `event_persistence.py` pending-event →
  run-status mapping, `observability_timeline.py`/`observability_filters.py`/
  `tool_status.py`, `api/elicitation.py`, `api/approvals.py`,
  `api/chat.py`/`api/rooms.py` status projections.
- Frontend: `lib/types.ts` `ToolCallEvent.status` union + `Approval`/
  elicitation types, `lib/api.ts` approval/elicitation/schedule clients,
  `ToolCallBlock.tsx`, `approval-card.tsx`, elicitation prompt component,
  `Conversation.tsx`, `rooms/stream.ts`, `lib/traceFormat.ts`, run-status
  badges/filters anywhere `awaiting_approval`/`completed` are matched.
- Rule: additive statuses only; every consumer gets an explicit
  unknown-status fallback (fail closed, never treated as success).

## Worktree inventory (W0.1 — keep / review / exclude)

Clean candidate: `agentos-v0.2.7` @ `14d9606` — contains only planning docs
+ probe tests. Dirty review candidate: `foundation-agentos` @ `ee895d1`,
29 modified files (~1037 insertions) + untracked planning/room-test files.

| Area | Files (foundation worktree) | W0 disposition |
|---|---|---|
| Memory core | `memory/core.py`, `memory/recall.py`, `memory/auto_extract.py`, `api/agent_files.py`, `api/chat.py` | **Review at W4** — identity/notebook separation, migration, per-run snapshot, bounded recall |
| Harness | `harness/loop.py`, `harness/base_prompt.py`, `harness/context.py`, `harness/memory_prompts.py` | **Review at W4** — bounded durable recall at run start |
| Models | `models/session.py`, `models/execution_manifest.py` (`identity_version` etc.) | **Review at W4** — manifest fields |
| Pipeline | `pipeline.py` | **Review at W4** — memory wiring |
| Capabilities | `capabilities/builtin/` memory module, `capabilities/tools/memory.py` | **Review at W4** |
| Tracing/observability | post-run trace output + related service/API hunks | **Review at W4/W6** — trace receipts; may split into separate commit |
| Skills/rooms leftovers | untracked `backend/tests/fixtures/rooms_f01.*`, `test_room_traces.py`, `test_room_upgrade.py`, `frontend/.../RunMessages.test.tsx` | **Exclude from v0.2.7** unless W6 finds a gap; preserve locally |
| Docs | dirty `AGENTS.md`, `CONTEXT.md`, `TECHNICAL.md`, website memory docs (EN+VI), `docs/run-flow.html` (untracked) | **Review at W4/W6** — adopt only verified hunks; planning-doc hunks already committed on this branch |
| Plans | `docs/plans/v0.2.7*` in foundation worktree | **Exclude** — already committed here (`15d72f0`) |

## Fixture catalogue status (F01–F08)

| Fixture | Location / anchor | Status |
|---|---|---|
| F01 approval pending → approve | `test_approval_registry.py`, `test_parallel_approval_persistence.py`, `test_channel_approval.py` | anchors exist; extend for expired/cancelled |
| F02 approval timeout | probe 1 pattern + mediator `_await_approval` | probe covers elicitation; approval timeout probe to add in W1 |
| F03 elicitation timeout | `test_decision_lifecycle_probes.py::test_timed_out_elicitation_is_not_marked_answered` | **fails as desired** (--runxfail) |
| F04 dead-waiter respond | `test_decision_lifecycle_probes.py::test_respond_to_elicitation_with_dead_waiter_is_rejected` | **fails as desired** (--runxfail) |
| F05 duplicate/conflicting resolution | same probe file pattern; `api/approvals.py` retry path | to extend in W1 |
| F06 stop/restart reconciliation | `main.py` reconciler tests + `run_manager.stop_run` | anchors exist |
| F07 schedule occurrence | `test_scheduler.py` | anchor exists; W5 extends |
| F08 channel approval policy | `test_channel_approval.py` | anchor exists |

`is_test` bypass noted: `_is_test_run` auto-approves/auto-answers in
mediator (L337, L1124) and `pipeline.py` sets `run.is_test`; scheduler test
runs pass `is_test=True`. Contract tests for mandatory gates must use
non-test mediation or assert the `test` responder label explicitly.

## Exit criteria check (W0)

- [x] W0.1 inventory: two worktrees identified; keep/review/exclude table above.
- [x] W0.2 decision map: writers/readers enumerated with file:line anchors.
- [x] W0.3 probes: two strict-xfail probes reproduce real defects
      (`--runxfail` → 2 failed).
- [x] W0.4 D01/D02: terminal states, resolution order, race rules exemplified.
- [x] W0.5 D03: wait-policy shape, defaults, legacy `hitl_timeout=0` mapping.
- [x] W0.6 D04: mandatory/routine matrix grounded in `effects.py` dump.
- [x] W0.7 D05: schedule surface sketched; delivery-route finding recorded
      (dashboard notification only — needs explicit W5 decision).
- [x] W0.8 D06: memory candidate inventoried; interface questions listed for W4.
- [x] W0.9 D07: status consumers enumerated backend + frontend.

## Open questions carried forward

1. **D05 delivery route** — only dashboard notification exists today. W5 must
   either ship dashboard-only delivery explicitly or add one supported
   channel route before claiming the feature.
2. **Schedule-tool opt-in** — `AgentConfig.capabilities=None` grants all
   non-MCP tools (`catalog.py::_grant_for`). New schedule capabilities must
   NOT silently join that legacy "all" set; decide explicit opt-in list vs.
   capability flag in W5.0.
3. **`hitl_timeout=0`** — mapped to `keep_waiting`; confirm no existing
   deployment relies on 0 meaning "use default".
4. **Approval duplicate-resolution semantics** — 409 vs idempotent-200;
   pick in W1 and apply symmetrically to elicitations.
