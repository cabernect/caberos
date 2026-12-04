# W1 - Trustworthy Decision Lifecycle

Status: planned. Depends on W0 D01-D03/D07.
Owns A04-A07/A09 and lifecycle compatibility in A17.
Contract: [decision identity, resolution and waiting](contracts.md).

## Operator Outcome

"I answered, or I was away. The history says which. Returning later never
pretends my response resumed a run that is no longer alive."

## Implementation Slices

- [ ] W1.1 Add only necessary additive decision metadata for effective state,
  reason, deadline/policy snapshot and response attribution; preserve existing
  call/sub-agent correlation and old record reads.
- [ ] W1.2 Put terminal transition rules behind one small shared lifecycle
  interface used by both endpoint families, mediator timeout/Stop and restart.
  Keep question/approval payload semantics distinct. DB updates determine the
  winner; process-local events deliver an accepted result, not authority.
- [ ] W1.3 Make repeated identical submissions return the stored resolution;
  return an explicit current-state conflict for different/late submissions.
  Reconcile absent waiters without committing an answer and then falsely
  returning "resumed", or reopening the same resolved form.
- [ ] W1.4 Implement request-snapshotted expire/wait/remind policy with validation,
  finite default and legacy mapping. Use short transactions and cancellable
  waits; no DB session lock held across operator waiting.
- [ ] W1.5 Expire questions as unanswered; emit a model-visible structured
  outcome/reason and matching durable audit/event state. Stop writing a final
  successful empty response over the timeout result.
- [ ] W1.6 Bound reminders and repeated unanswered requests; route notifications
  to the original room or agent session and make expired actions non-actionable.
  Notification delivery failures do not change decision outcomes.
- [ ] W1.7 Integrate Stop and startup reconciliation. Check run cancellation
  immediately before execution after approval; accepted-but-not-executed work
  is not replayed automatically. Do not promise durable suspension.
- [ ] W1.8 Prove wait time is separate from model-stream idle/tool runtime,
  no reasoning call runs just to poll a pending answer, and active waits block
  idle session close. Preserve independent concurrent calls and room members.
- [ ] W1.9 Add the basic endpoint/UI compatibility needed for honest terminal
  states. W2 owns richer presentation, not correctness of expired decisions.

## Primary Files

`backend/src/agentos/syscall/{mediator,approval_registry,
elicitation_registry}.py`, `api/{approvals,elicitation}.py`,
`models/{approval,elicitation}.py`, `config.py`, `config_schema.py`,
`db_backends/`, `event_persistence.py`, `main.py`, `run_manager.py`,
and Stop/finalization callers discovered in W0.

Avoid a second run state machine, generic queue, out-of-process resume engine
or endpoint-specific copies of the transition logic.

## Verification

- Extend `test_syscall.py`, `test_elicitation.py`,
  `test_approval_registry.py`, `test_parallel_approval_persistence.py` and
  `test_channel_approval.py` using F02-F04/F08.
- Red-green the empty-answer and missing-waiter regressions first.
- Barrier-test response before/at/after deadline, approve versus Stop,
  two-tab responses, failed commit and failed event delivery after acceptance.
- Restart while pending and after acceptance but before effect: terminal
  projection remains honest and execution is not replayed.
- Check denied/expired/answered/cancelled audit results and trace projections,
  null legacy deadlines, notification links, active-call aggregation and
  memory idle-close exclusion.

## Exit

- [ ] One durable terminal resolution, explicit response receipt, no silent
  answer/consent and no falsely resumed dead waiter.
- [ ] Wait policies are configurable, hydrated and bounded as documented.
- [ ] Stop/restart and concurrent execution satisfy D02 without replay claims.
- [ ] Focused tests pass on SQLite and selected Postgres race/init coverage.
- [ ] W2/W3/W5 have stable typed projections and example payloads.
