# W5 - Updates, Session Learning And Run Budgets

Status: planned. Depends on W0; D07-D09. Owns A18-A21.

## Desktop Updates

- [ ] W5.1 Verify the updater baseline shipped in v0.2.9 via merged PR #130:
  emitter `action_path`, app fallback to About and availability-only dismissal.
  Reuse released code/tests; implement only reproduced remaining gaps.
- [ ] W5.2 Verify query-driven tab changes while Settings is mounted; the
  initial `useState` value alone is insufficient for subsequent navigation.
  Cover legacy notifications without action paths and fresh emitted rows.
- [ ] W5.3 Exercise dismissed availability -> About download -> navigate away
  -> progress/install -> ready -> explicit restart. Check failure visibility,
  retry, shared updater dedup, web mode and update-check polling protection.
  Retain ready state until restart; no automatic restart. Provide accessible
  status feedback and keyboard-operable actions.
- [ ] W5.4 Reuse/extend regression tests through the real shared updater store with
  mocked Tauri plugin events, plus a browser UI journey and packaged desktop
  update/restart evidence. Type checking alone cannot prove this behavior.

## Session-Close Retry

- [ ] W5.5 Reproduce provider timeout/parse failure/core or summary CAS conflict
  using fake providers and clocks. Audit sweeper and pipeline lazy-close entry
  points; identify which successful stages can be safely reused.
- [ ] W5.6 Persist retry generation/count/deadline/exhaustion and redacted
  failure metadata. Apply one bounded backoff policy in the close module so
  run-start closures cannot bypass sweeper backoff. Distinguish activity
  supersession from retryable and permanent failure.
- [ ] W5.7 Make concurrent closes claim/settle only owned work, avoid duplicate
  extraction writes and repeated successful-stage charges, and recover after
  restart. Keep CAS protections: no closed/success claim on failure, no stale
  summary overwriting new activity, no reflection before close commit.
- [ ] W5.8 Surface failure/next eligible retry/exhaustion in existing session
  details and allow an explicit operator retry. Test one failing session does
  not starve others, policy resets only on defined activity/manual action,
  and exhausted sessions do not trigger endless paid calls.

## Run Budget

- [ ] W5.9 Trace all ledger writers and actual run attribution, especially
  image/edit, compaction, sub-agent, heartbeat and scheduled calls. Exclude
  lifecycle anchor associations from run spend. Reuse one authoritative
  projection rather than summing `Run.cost` into ledger totals.
- [ ] W5.10 Gate further billable dispatch on effective run spend and shared
  known-cost reservations across parallel calls/sub-agents. Settle/release
  reservations on success/error/cancel/restart without hiding actual spend.
  Use the correct schedule/heartbeat ceiling as well as ordinary run limits.
- [ ] W5.11 Implement W0's explicit unknown-price policy and UI disclosure;
  actual costs can exceed an estimate, so report overage and stop subsequent
  billable work rather than claiming an absolute prepaid guarantee. Keep
  unpriced usage unknown, never free.
- [ ] W5.12 Verify chat below limit + image crosses limit, concurrent image
  calls, mixed priced/unpriced work, charged failures, cached/tool retries,
  sub-agent attribution and lifecycle exclusion. Reconcile Traces/Spend/run
  totals without double counts; test zero and exact-boundary budgets.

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
