# v0.2.7 Shared Interaction Contracts

Status: required behavioral constraints; wire names/schema choices remain
proposals until W0 records examples and executable contract tests.
Scope: [release plan](../v0.2.7-release-plan.md).

## D01 - Decision Identity And State

Retain Action Approval and Clarification as separate domain concepts and
existing persisted record families. A common lifecycle module may own shared
transition rules; no new generic proposal entity is required.

Every decision is attributable to agent, session, run, call and optional
sub-agent, plus room origin where applicable. Never join by approximate time.
Read projections include effective state/reason, creator/deciding actor,
creation/decision time, wait policy/deadline and safe navigation destination.

Required semantic states (storage names may preserve compatibility):

| Kind | Nonterminal | Terminal |
| --- | --- | --- |
| Approval | pending | approved, rejected, expired, cancelled, interrupted |
| Clarification | pending | answered, expired, cancelled, interrupted |

Expiry is not rejection by a human; unanswered is not answered with `""`.
An explicitly submitted empty answer, if allowed, has human attribution and
is distinct from no answer. Unknown legacy deadline/provenance remains unknown.
Approval is not execution: executing, completed, failed and not-executed belong
to the action/call outcome, not a fabricated second permission decision.

## D02 - Resolution And Execution

- Pending-to-terminal transition has one durable winner across response,
  deadline, cancellation and reconciliation. Repeated identical resolutions
  are idempotent; a conflicting resolution returns current authoritative state.
- Persist before waking a live waiter. Validate waiter/run eligibility during
  resolution without holding a transaction open across the human wait.
- A crash between acceptance and delivery is represented honestly on recovery.
  A stored approval may remain evidence, but never authorizes automatic replay.
- Recheck cancellation, current effective authority and relevant action inputs
  before starting an approved effect. A winning approval cannot resurrect a
  stopped run or override changed credentials/membership/bindings.
- Do not claim generic exactly-once external effects. For local schedule
  mutation, commit the mutation and its deduplication receipt atomically.
- An expired/stopped/restarted decision cannot resume its old coroutine.
  Explicit continuation creates a new admitted run with selected context.

Operator responses require authenticated authority for that decision.
External channel sender identity is not operator authority.
Clarification answers, memory, model prose and room membership never grant
permissions. Payload redaction applies to reads, previews, events and audits.

## D03 - Wait Policy

Proposed actions: expire safely, keep waiting, remind then expire.
Installation defaults plus an optional per-agent override resolve to one
request-time snapshot. Finite default: 300 seconds; reminder mode has a
validated threshold earlier than finite expiry and at most one reminder.
No allow-on-timeout action. Existing nonpositive global timeout behavior needs
an explicit compatibility mapping; do not silently reinterpret legacy values.

Persist deadline semantics needed for honest hydration; display UTC instants
in the operator's timezone. Policy edits do not silently reset existing waits.
Waiting is process-bound, consumes no model reasoning turns and must not be
mistaken for model-stream idle or tool execution time. Waiting runs prevent
session idle-close. Stop remains available for indefinite waits.

Deadline, response and Stop use the same transition rules. Notifications are
best-effort delivery of persisted state, not state authority; failure to notify
cannot approve, extend or resolve a decision. Bound repeated model re-asking
after expiry so the feature does not produce an approval/notification loop.

## D04 - Effective Authority And Delegated Autonomy

Enforcement order, independent of channel/client:

1. Reject calls outside capability, subject/contact, sandbox, Plan Mode or
   restricted-execution constraints.
2. Bind execution inputs and determine mandatory review requirements.
3. Under Delegated, mandatory review outranks global/per-agent legacy YOLO,
   channel auto-approval, session allowlists and schedule auto-approval.
4. For other calls, apply the operator-configured scoped routine policy.
   Unknown scope is not a safe scope.
5. Agent-requested review can add a gate but cannot remove one.
6. Execute only after effective authority and valid decision are established;
   record the reason and policy provenance.

W0 must supply the concrete supported rule/scoping matrix before W3 enables
Delegated. Existing effect metadata helps classify possibilities, not prove
per-call intent. Arbitrary shell text, browser actions and MCP annotation hints
cannot be downgraded by a guessed safety classifier.

Preserve legacy agents' effective settings until deliberately changed. The
legacy YOLO path must not leak into Delegated through inheritance. Always
confirm security-sensitive configuration mutations introduced in this release.
Restricted reflection/sub-agents cannot gain broader authority from this mode.

## D05 - Conversational Schedule Management

Use existing scheduler definitions, immutable revisions and occurrences.
Proposed tool surface: inspect/list, preview, create, edit, pause and resume.
Final names are W0 output. Do not expose arbitrary agent IDs, `auto_approve`
grants, heartbeat editing or credentials as unrestricted model arguments.

Scheduling is a mediated capability, not direct calls to operator HTTP routes.
W0 must resolve explicit opt-in/migration for existing agents whose omitted
capability list means "all tools"; adding schedule tools must not silently
grant automation-management authority to every agent/contact.
Creation/edits/activation use the existing approval request for the exact
normalized mutation. The card shows timing/timezone, task, executing agent,
destination, next occurrence, limits and missed/overlap/retry policies.
Do not introduce a second proposal/confirmation engine.

- Runtime derives initiating actor and executing agent; authorize both agent
  scope and actor/contact management rights on every read/mutation.
- Preview grants nothing. Changed configurations require fresh confirmation.
  Revalidate next-fire time and action freshness after human delay.
- Creation uses durable intent identity across uncertain delivery/retry; edits
  require expected revision. Same identity with changed payload conflicts.
  Model-chosen fresh keys alone are not adequate duplicate protection.
- Pause does not stop active work; resume exposes missed-run behavior before
  confirmation when catch-up could immediately launch occurrences.
- No new implicit grants; future occurrences re-enter normal mediation.
  Scheduled/reflection/sub-agent contexts cannot recursively activate schedules.
- Result delivery is a W0 inventory/selection gate. Implement and test at
  least one supported route, with safe origins and links, before claiming the
  feature works. Arbitrary external delivery or room orchestration is excluded.

Confirmation is for automation configuration, not pre-approval of everything
the task might later try. Do not imply the gateway runs when the machine is off.

## D06 - Memory Review

Review existing dirty changes before acceptance. Preserve identity/notebook
separation, next-run refresh with immutable active snapshots, bounded relevant
entries, incremental close-time extraction and episodic history as intended
outcomes, not proof of a correct current implementation.

Rooms use ordinary lifecycle; no room-only memory ban. Agent notebook use
across channels must be visible; entry/history contact authorization remains.
Notebook changes are not permission grants. Extraction model output is a
proposal, not a successful saved-change report. Preserve revision evidence,
coverage on failure and explicit limits/redaction.

## D07 - Compatibility And Honest Projections

Prefer additive schema/response fields and existing event types. W0 enumerates
all status consumers before new terminal decision states ship. Do not overload
run `completed` to mean a human answered or a run is merely waiting.

Per-call decisions remain independent during parallel tools and room member
runs. Aggregate "blocked" only when no admitted work can progress.
Legacy clients/rows get honest fallbacks; old receipts gain no invented output.
SQLite and Postgres repeated initialization and restart reconciliation must
support the selected representation. Backend evidence uses real mediation:
`is_test` prompt auto-resolution is not a test of human decision policy.
