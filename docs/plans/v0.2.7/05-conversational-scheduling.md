# W5 - Conversational Scheduling

Status: implemented (commit ce8c797), tool surface reduced post-ship.
Depends on W0 D05, W1 exact confirmation and W3 precedence.
Owns A19-A25. Integrates confirmation/delivery UX with W2.

> **Implementation note:** the shipped surface is 5 tools —
> `schedule_list`, `schedule_get`, `schedule_propose`, `schedule_create`,
> `schedule_update`. The separate preview/pause/resume tools were folded
> in: preview lives in propose/get responses, and pause/resume are
> `schedule_update` with `enabled` false/true (both approval-gated; a
> resume proposal still discloses the missed-work window). The slices
> below describe intent; D05 in `contracts.md` records the final surface.

## Operator Outcome

"I describe future work, confirm exactly what will run and when, and can later
inspect, change or pause it without copying configuration into another screen."

## Implementation Slices

- [ ] W5.1 Extract/reuse a small scheduler management interface shared by
  operator endpoints and mediated tools for normalization, validation,
  revisions and persistence. Do not call the app's HTTP routes with stored
  operator credentials or duplicate its scheduling logic.
- [ ] W5.2 Register scoped tools for list/inspect, preview, create, edit, pause
  and resume. Runtime derives agent/actor identity. Restrict mutation of
  foreign/managed heartbeat schedules and reject unauthorized contact reads.
  Apply W0's explicit opt-in/migration rule even for legacy agents with
  omitted/all-tools grants. Agent creation/management tools remain excluded.
- [ ] W5.3 Preview once/interval/cron triggers using existing time calculations;
  require unambiguous timezone/timing, validate tasks and render the exact
  next occurrence. Missing model/provider/runtime readiness is honest.
- [ ] W5.4 Normalize an immutable proposed mutation and present it in the
  existing approval gate. Include agent, task, timing/zone, supported result
  destination, limits and missed/overlap/retry policy. Activation/edit/resume
  after delay rechecks freshness and expected revision.
- [ ] W5.5 Add durable mutation deduplication with server-correlated intent,
  payload hash and stored result; commit local mutation/receipt together.
  Reusing intent with changed args conflicts; retries after transport loss
  return the original result. Fresh model call IDs are not an intent guarantee.
- [ ] W5.6 Preserve immutable ScheduleRevision and in-flight occurrence pins.
  Reject stale edits. Keep pause distinct from Stop; show potential missed
  work/catch-up before resume can launch it.
- [ ] W5.7 Run occurrences through the existing scheduler/pipeline with normal
  authority and wait policy. Confirmation creates no `auto_approve` scope.
  Recursion via scheduled/reflection/sub-agent contexts cannot create active
  schedules or impersonate a human confirmation.
- [ ] W5.8 Implement the W0-selected result route and notification/deep links;
  correlate schedule, revision, occurrence and run. Show completed, failed,
  skipped, retried and permission-expired outcomes honestly.
- [ ] W5.9 Return a link to the existing Schedules view only after persistence.
  Disclose local-gateway availability and selected missed-run behavior;
  unsupported destinations are errors, not promises of later delivery.

## Scope Limits

No new scheduler/worker queue, workflow graph, agent factory, room-member
fan-out, arbitrary credential selection, deletion tool or generic management
permission. Room-origin requests can schedule one agent's task only under
the same actor authorization; future runs do not inherit room transcripts,
private data or delivery rights merely because the proposal was made there.

## Primary Files

`backend/src/agentos/scheduler.py`, `api/schedules.py`,
`models/schedule.py`, new scoped capability registration/tool implementation
following existing module conventions, `pipeline.py` schedule context,
`syscall/mediator.py`, existing notification helpers and Schedules frontend.
Add migration fields/tables only where durable intent/provenance needs them;
reuse revision/occurrence records rather than invent a proposal framework.

## Verification

- Extend `test_scheduler.py` and capability/approval tests using F03/F05/F07/F08.
  Test the public management/tool interface, not just internal date functions.
- Create after timezone clarification: zero active schedules before approval;
  exact displayed configuration afterward. Rejection/expiry leaves no active
  schedule. Preview cannot issue a grant.
- Duplicate intent, dropped commit response, explicit retry, concurrent edit,
  stale revision, disabled/deleted agent and managed/foreign scope probes.
- Advance fake time to execute a real scripted occurrence through normal
  mediation; assert task, policy, provenance and supported output route.
  Do not use `is_test` auto-resolution as HITL enforcement evidence.
- Preserve DST, missed/overlap/failure policies, restart recovery and revision
  pins; show pause versus Stop and bounded retry history.
- Browser: ask, clarify, confirm, inspect link, edit, pause/resume, inspect
  actual occurrence output. Script external-channel fallback without real
  sends or real recurring jobs.

## Exit

- [ ] Exact confirmation, authorization and retry/revision safety pass.
- [ ] At least one supported result route works end-to-end and is disclosed.
- [ ] Scheduled runs cannot bypass mandatory review or recursively authorize.
- [ ] Existing scheduler behavior/regressions and real-browser journey pass.
- [ ] No agent creation or workflow execution capability has slipped in.
