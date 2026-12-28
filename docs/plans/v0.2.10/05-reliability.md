# W5 - Updates, Session Learning And Run Budgets

Status: planned. Depends on W0; D07-D09. Owns A18-A21.

## Desktop Updates

- [x] W5.1 Verify the updater baseline shipped in v0.2.9 via merged PR #130:
  emitter `action_path`, app fallback to About and availability-only dismissal.
  Reuse released code/tests; implement only reproduced remaining gaps.
  Verified: `UpdateChecker` emits `action_path=/settings?tab=about`,
  `ENTITY_FALLBACK.app` deep-links the same place, and dismissal only
  suppresses the `available` prompt (covered by updater tests).
- [x] W5.2 Verify query-driven tab changes while Settings is mounted; the
  initial `useState` value alone is insufficient for subsequent navigation.
  Covered legacy notifications without action paths and fresh emitted rows.
  Gap reproduced and fixed: `ProvidersSettings` now resyncs `activeTab`
  whenever the `?tab=` param changes; unknown values are ignored. Covered
  by a mounted-navigation test plus live browser check of `?tab=about`.
- [x] W5.3 Exercise dismissed availability -> About download -> navigate away
  -> progress/install -> ready -> explicit restart. Check failure visibility,
  retry, shared updater dedup, web mode and update-check polling protection.
  Retain ready state until restart; no automatic restart. Provide accessible
  status feedback and keyboard-operable actions.
  Fixed gaps found during verification: error state had no retry path and
  its dismiss button was a no-op — it now offers "Try again", dismissal
  covers the error prompt per version, the progress bar exposes
  `role=progressbar`, the message area is `aria-live`, and the dismiss
  button has an accessible name. Covered by updater store/component tests.
- [ ] W5.4 Reuse/extend regression tests through the real shared updater store with
  mocked Tauri plugin events, plus a browser UI journey and packaged desktop
  update/restart evidence. Type checking alone cannot prove this behavior.
  Store/component tests extended (retry, dismissal, ready retention,
  progressbar). Remaining: packaged desktop update/restart evidence —
  requires a real released build with a pending update.

## Session-Close Retry

- [x] W5.5 Reproduce provider timeout/parse failure/core or summary CAS conflict
  using fake providers and clocks. Audit sweeper and pipeline lazy-close entry
  points; identify which successful stages can be safely reused.
  Audited: sweeper (`main.py::_sweep_once`) and lazy run-start closes
  (`pipeline.py::_close_one_idle`) both funnel into `close_session` on
  dedicated DB sessions; per-session asyncio locks + the
  `last_activity_at` CAS already serialize concurrent attempts. Reusable
  stages identified: committed summary (`session.summary` + FTS row) and
  the extract watermark (`learned_coverage` + `extracted-*` dedup keys).
  Covered by fake-adapter tests: provider error, invalid JSON, core
  conflict, persistence failure, CAS supersession.
- [x] W5.6 Persist retry generation/count/deadline/exhaustion and redacted
  failure metadata. Apply one bounded backoff policy in the close module so
  run-start closures cannot bypass sweeper backoff. Distinguish activity
  supersession from retryable and permanent failure.
  Implemented: `sessions.close_retry_state` JSON
  ({attempts, next_retry_at, exhausted, last_error{stage,error},
  activity_token, generation}) patched on both backends. Policy lives in
  `close_session` itself (60s→1h exponential, 6 attempts) so sweeper and
  lazy closes share it; `close_retry_blocked`/`scheduled_close_retry_at`
  let callers skip cheaply and the sweeper wakes at retry deadlines.
  Supersession (CAS miss) records nothing; `SessionClosePermanentError`
  (input-budget refusals) exhausts immediately; new activity or operator
  `force` re-arms.
- [x] W5.7 Make concurrent closes claim/settle only owned work, avoid duplicate
  extraction writes and repeated successful-stage charges, and recover after
  restart. Keep CAS protections: no closed/success claim on failure, no stale
  summary overwriting new activity, no reflection before close commit.
  Summary reuse requires provenance, not just retry state: the persisted
  failure must be for the CURRENT activity token AND at a stage after
  summary ("extract") — a failure during summary/setup means
  `session.summary` may be stale and must regenerate (review fix). The
  failure path rolls back BEFORE persisting `close_retry_state` in a
  fresh transaction, so a persistence failure cannot silently discard
  the schedule and leave retries unbounded. Extraction stays incremental
  via `learned_coverage`/dedup keys. State is persisted, so restart resumes
  the schedule. CAS untouched.
- [x] W5.8 Surface failure/next eligible retry/exhaustion in existing session
  details and allow an explicit operator retry. Test one failing session does
  not starve others, policy resets only on defined activity/manual action,
  and exhausted sessions do not trigger endless paid calls.
  `GET .../learning` returns `close_retry`; `POST .../retry-close` runs a
  forced attempt on its own DB session; the Conversation learning card shows
  attempt/next-retry/exhausted and a Retry now button. Tests cover gating,
  exhaustion, activity reset, sweeper starvation + deadline wake.

## Run Budget

- [x] W5.9 Trace all ledger writers and actual run attribution, especially
  image/edit, compaction, sub-agent, heartbeat and scheduled calls. Exclude
  lifecycle anchor associations from run spend. Reuse one authoritative
  projection rather than summing `Run.cost` into ledger totals.
  Done: `services/run_budget.py::settled_run_spend` is the single
  projection (`run_id = X OR budget_run_id = X`, lifecycle ops excluded);
  `model_calls.budget_run_id` attributes compaction summaries minted on
  their own Run rows back to the parent; `runs_ledger_cost`/`run_spend`
  share the same attribution; `Run.cost` is now written FROM the ledger
  projection at run close.
- [x] W5.10 Gate further billable dispatch on effective run spend and shared
  known-cost reservations across parallel calls/sub-agents. Settle/release
  reservations on success/error/cancel/restart without hiding actual spend.
  Use the correct schedule/heartbeat cadence as well as ordinary run limits.
  Done: `_cost_limit_error` gates every dispatch on settled ledger spend +
  in-flight reservations (fresh-session reads, B31 pattern); per-dispatch
  worst-case estimates reserve before `_call_model` and settle only after
  the ledger write is durable; check+reserve runs under a per-envelope
  `asyncio.Lock` so sibling dispatches cannot both pass the same stale
  read; sub-agents check both their scoped ceiling and the shared parent
  envelope (which now carries the parent's effective ceiling — a
  heartbeat parent's `max_cost_per_heartbeat`, propagated via the spawn
  context's `trigger` field, not the regular run limit); billable
  capability calls (`cost_bearing` defs — currently
  `image_generate`/`image_edit` with a conservative $0.25 per-dispatch
  reservation) are gated and reserved BEFORE the tool body executes —
  a denied call is marked `budget_denial` on the ToolCall and still
  crosses the mediator, so the approval barrier settles and the denial
  is audited rather than deadlocking admitted siblings. Reservation
  release is serialized under the same envelope lock as check+reserve,
  so a gate never observes stale settled spend with zero reservations.
  Reservations are in-process only — a restart drops them safely because
  settled spend is always re-read from the durable ledger.
- [x] W5.11 Implement W0's explicit unknown-price policy and UI disclosure;
  actual costs can exceed an estimate, so report overage and stop subsequent
  billable work rather than claiming an absolute prepaid guarantee. Keep
  unpriced usage unknown, never free.
  Done (pending W0.7 ratification of the policy choice): calls assessed
  `cost_source="unknown"` contribute nothing to known spend — never treated
  as free — and cannot be bounded, so they do not block dispatch; the run
  is marked via `budget_unpriced_calls` in `context_breakdown` and
  disclosed in Traces. Overage stops subsequent dispatch via the same gate.
- [x] W5.12 Verify chat below limit + image crosses limit, concurrent image
  calls, mixed priced/unpriced work, charged failures, cached/tool retries,
  sub-agent attribution and lifecycle exclusion. Reconcile Traces/Spend/run
  totals without double counts; test zero and exact-boundary budgets.
  Done: `tests/test_run_budget.py` (18 tests) covers projection attribution,
  lifecycle exclusion, sub-agent scoping, unpriced marking, single +
  parallel-owner reservations sharing one envelope, sibling-envelope
  denial, ledger-blocked dispatch, mid-run image spend crossing the limit,
  billable-tool denial before execution, parallel billable calls sharing
  one reservation, reservation-held-until-ledger-write, heartbeat-ceiling
  propagation to sub-agents, charged-failure accounting, and exact/zero
  boundaries. Live-verified on
  dev: real provider call assessed $0.0021 → `limit_exceeded`, `run.cost`
  written from the ledger. Remaining caveat: literal concurrent-provider
  dispatch is covered at the reservation layer, not with live parallel
  providers.

## Live-Use Follow-Up Fixes (2026-12-23)

Found by operator inspection of real session traces; all fixed with
regression tests, full backend suite green (2574 passed).

### Session-close learning (extends W5.5-W5.8)

- [x] Retry state persisted only the exception class name (`"RuntimeError"`)
  — undiagnosable. Now persists a bounded, redacted message.
- [x] Structural dead end: a session could end `closed=1` despite learning
  failure, and `close_session` refused already-closed sessions — so the
  W5.6/W5.8 retry machinery (sweeper scan, operator force-retry) was dead
  code for exactly its target failure class. `close_session` now re-enters
  closed-but-learning-failed sessions and runs only the learning phase;
  verified live on stuck session `ee00f4e6` (receipt `completed`, retry
  state cleared) plus a regression test.
- [x] Extraction JSON parsing was bare `json.loads` on raw model content —
  markdown-fenced output (```json) died as a parse failure. Now
  fence-tolerant; strict shape validation unchanged.

### Compaction reliability and trace honesty (extends W5.9/W5.12)

- [x] Reasoning-model budget starvation: `deepseek-v4.1-flash` consumed the
  entire 1000-token `max_tokens` on thinking (out 1000 / think 1000, zero
  content) — deterministic empty summaries with "ok" status, retry-proof.
  Both compaction paths now use 32768; evidence comment embedded.
- [x] Compaction Run rows finalized with `tokens_in/out/cost = 0` — the
  ledger rows underneath had real values, but no surface showed them.
  `run_budget.compaction_run_rollup` now writes honest totals (priced cost
  only, lifecycle ops excluded) on complete AND failed compaction runs, in
  both the manual `/compact` and mid-run paths. Existing rows backfilled.
- [x] Compaction summary output was never inspectable: `post_run_output`
  storage and the trace post-run projection both excluded
  `compaction_summary`, and the summary text never reached the ledger.
  All three layers fixed; output renders as a "Compaction summary" post-run
  trace message.

### Trace ordering honesty

- [x] Syscall tab listed audit rows ordered by `AuditRecord.id` — random
  uuids, so the list was a shuffle (proven on dev data: a 06:59 write_file
  between two 06:58 rows). Now wall-clock `created_at`; legacy NULL rows
  sort last (cannot be honestly positioned). Same fix in the platform audit
  log endpoint. Regression test orders ids deliberately reverse-sorted
  against timestamps.

## Database Lock Contention

Observed on the desktop gateway: recurring `database is locked` failures
(`SQLITE_BUSY` past `busy_timeout`, incl. run admission). WAL already
serializes writers file-wide across processes; `busy_timeout` cannot cover
holders that exceed it. An in-process write queue only serializes within one
process and cannot arbitrate cross-process contention — evaluate it only if
watchdog evidence shows many medium writers rather than one long holder.

- [x] Wrap `handle_inbound`'s resolve-workspace → run/message/title persist →
  commit span in `retry_locked_transaction`; emit `run_started`/
  `guardrail_warning` only after commit so retries cannot phantom-emit.
- [x] Add a SQLite backend watchdog logging write transactions held ≥5s to
  identify the actual lock holder before designing a queue.
- [ ] W5.13 Audit remaining unwrapped write paths (delivery-drain settle, API
  mutations, scheduler, channel receipts) for the same read-then-write lock
  exposure; extend `retry_locked_transaction` coverage where the unit is
  idempotent.
  Audit (2026-12-21): ~40 files write to the DB; ~11 already wrap units in
  `retry_locked_transaction`. Highest-risk unwrapped sites by commit count:
  `scheduler.py` (~20 commit/flush sites — occurrence claim/settle, delivery
  drain, reschedule), `api/chat.py` (6), `channel_outbound.py` (3 —
  outbound receipt settle), `rooms.py`, `auth.py`, `mcp/oauth.py`,
  `knowledge/ingest.py`, `memory/episodic.py` (close paths — partially
  wrapped), `harness/loop.py` (compaction-run bookkeeping), `pipeline.py`
  (remaining mutations outside the admission span). Recommended order:
  scheduler occurrence settle → channel_outbound receipts → api/chat
  mutations → sweep the rest. Each site needs its writes isolated into a
  rollback-safe retryable unit — not a mechanical wrap.
  Wrap pass 1 (2026-12-21): top-3 hot paths done. `scheduler.py` — tick
  drain+fire, heartbeat migration, stale-occurrence reconcile, missed-run
  sweep, occurrence outcome persist, delivery claim/fail-marks/settle,
  run_now/fire_now/clear_alert all run inside `retry_locked_transaction`;
  retried ops re-SELECT (`populate_existing`) or rebuild launch lists so a
  rollback can't double-fire or read expired attrs. The `_deliver_result`
  final commit stays unwrapped deliberately — it shares a transaction with
  the `channel.deliver` network call, and its failure path already settles
  `uncertain` honestly. `api/chat.py` — compact pin-core/run-row/fail/
  complete commits, session create (contact+session atomic), session delete
  wrapped. `channel_outbound.py` — all three `deliver_run_reply` commits
  wrapped; receipt ops re-apply row mutations inside the retry.
  Wrap pass 2 (2026-12-21): long tail swept — ~60+ commit sites across
  ~30 more files (rooms, auth, mcp/oauth+registry, knowledge ingest/
  indexing safe parts, memory core/episodic/auto_extract residual,
  pipeline residual, harness loop/conversation, reflection, run_manager,
  event_persistence, terminal/registry, seed, services, all API CRUD).
  Every remaining bare commit is either inside a retried op or a
  documented deliberate skip: transactions interleaving paid embedding
  calls or channel/network side effects (non-replayable), read-txn
  release commits, and helper/migration internals. Full suite green.
  W5.13 coverage is now effectively complete — residual risk lives in
  the deliberate skips, which W5.14 watchdog evidence can re-triage.
- [ ] W5.14 Use watchdog logs to name the long-holder(s); fix at the source
  (shorten the transaction, move work off the critical path, or batch writes)
  rather than masking with retries. Consider raising `db_lock_retries` if
  evidence supports it.
- [ ] W5.15 If contention persists after W5.13/W5.14, evaluate a bounded
  serialized-write queue per process: measure queue wait added to writes,
  re-entrancy/deadlock safety for nested write paths, and cross-process limits
  (queue cannot help against other gateway/dev processes). Adopt only with
  metrics showing net improvement over retry coverage.

## Exit

A18-A21 evidence and focused EN/VI docs. These fixes do not add audio/video
analysis, change autonomy modes or redefine every historical run's cost.
