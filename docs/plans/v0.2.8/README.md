# v0.2.8 Work Details

Status: implemented on `feat/v0.2.8` (uncommitted at time of writing).
W1 result delivery, W2 channel decision replies, W3 memory/session-learning
views and the W4.9 hourly updater are coded with unit coverage; integrated
acceptance (A01-A19), browser verification and release hardening fixtures
remain open. No release is claimed.
Required scope addition: W6 channel images/files is planned, not implemented;
the release is not complete until its A16-A19 gates are resolved.
Baseline: released v0.2.7 (`66c2fb0`).
Scope: [release plan](../v0.2.8-release-plan.md).
Shared language: [CONTEXT](../../../CONTEXT.md).
Binding requirements: [contracts](contracts.md).
Verification ledger: [acceptance matrix](acceptance-matrix.md).

## Operator Outcomes

1. No destination selected: a scheduled result stays in CaberOS with existing
   notifications. A destination selected and confirmed: runtime sends the result
   through that channel, without relying on a new agent tool.
2. Reply to permission/questions in channel text. Shared decision semantics,
   adapter-specific transport; no model interpretation of permission.
3. Review current memories in Agent Settings > Memory, and recorded session
   learning in existing session details. No separate top-level memory app.
4. Send Telegram photos/documents to the agent and receive selected images/files
   back, including explicitly configured scheduled deliverables.

## Workstreams

| ID | Spec | Dependencies | Acceptance |
|---|---|---|---|
| W0 | [Source audit, contracts and fixtures](00-contracts-fixtures.md) | Tagged baseline | Prerequisite for A01-A19 |
| W1 | [Scheduled result delivery](01-result-delivery.md) | W0 D01/D02/D04 | A01-A05 |
| W2 | [Text-based channel HITL](02-channel-hitl.md) | W0 D02/D03 | A06-A09 |
| W3 | [Agent memory and session learning UI](03-memory-views.md) | W0 D05 | A10-A12 |
| W4 | [Release and upgrade hardening](04-release-hardening.md) | W0 fixture isolation | A13-A14 |
| W5 | [Integrated verification and docs](05-integration-release.md) | W1-W4, W6 exits | All; primary A15 |
| W6 | [Channel images and files](06-channel-media.md) | W0/D06, W1/D04 | A16-A19 |

## Build Order

1. W0 traces actual code and settles contracts; record unresolved decisions,
   not guessed API names or passing results.
2. W1 delivers one complete path: schedule confirmation, execution, text send,
   durable receipt and existing occurrence UI. W2 shares destination/identity
   plumbing but resolves decisions through the existing lifecycle.
3. W2 proves Telegram end-to-end first, then assesses every existing adapter.
   A future adapter uses the same protocol; unsupported transport is explicit.
4. W3 adds current-state and per-session views, preserving scope and provenance.
   W4 can proceed independently after isolation/fixture requirements settle.
5. W6 audits adapter support, then implements Telegram media ingress/egress and
   scheduled file delivery with explicit selection and durable part receipts.
6. W5 validates the exact integrated candidate including W6, and updates both
   user-doc locales.

W3 is secondary scope, not silently optional work: if it grows beyond focused
views, record an explicit deferral in the release plan and matrix.

## Working Discipline

- Preserve the existing uncommitted planning edits. Before code implementation,
  use a feature branch from latest main without losing those edits.
- No commits, pushes, tags, releases, paid calls or real external sends are
  authorized merely by these specs. Ask when those actions are needed.
- Prefer shared existing services over separate channel approval or delivery
  engines. New persistence/API shapes must follow the audited contracts.
- Add `results/` records only when checks actually run. Record candidate commit
  plus patch/tree identity if dirty, commands, environment and limitations.
- Run backend lint/format/tests and frontend checks as applicable; real UI
  changes also need browser verification. Unit coverage alone does not prove
  the integrated operator journeys.
