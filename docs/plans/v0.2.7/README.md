# v0.2.7 Implementation Workstreams

Status: planning only; no workstream is implemented or accepted by these files.
Baseline: released `v0.2.6` at `ee1fc2d`.
Scope authority: [release plan](../v0.2.7-release-plan.md).
Current-behavior evidence: [source audit](../v0.2.7-interaction-audit.md).
Shared constraints: [contracts](contracts.md).
Delivery evidence index: [acceptance matrix](acceptance-matrix.md).

## Release Boundary

Deliver interaction/continuity, Standard/YOLO approval controls,
reviewed memory changes and conversational access to the existing scheduler.
AgentBuilder creating persistent agents, agent management tools, workflow
definitions/execution and automatic multi-agent orchestration are deferred to
a separate release. Better approval previews belong here; a separate proposal
engine does not.

## Workstreams

| ID | Spec | Depends on | Primary acceptance |
| --- | --- | --- | --- |
| W0 | [Contracts and fixtures](00-contracts-fixtures.md) | Released baseline + source audit | Shared prerequisites; no product pass |
| W1 | [Decision lifecycle](01-decision-lifecycle.md) | W0 D01-D03, D07 | A04-A07, A09; lifecycle part of A17 |
| W2 | [Conversation continuity](02-conversation-continuity.md) | W1 contracts; integrate W3/W5 projections | A08, A10-A12; UX portions of A03-A09 |
| W3 | [Approval controls (Delegated withdrawn)](03-delegated-autonomy.md) | W0 D02/D04; W1 resolution | A01-A03; policy part of A17/A20/A23 |
| W4 | [Memory review](04-memory-review.md) | W0 baseline inventory + D06 | A13-A16 |
| W5 | [Conversational scheduling](05-conversational-scheduling.md) | W0 D05; W1 confirmation; W3 precedence | A19-A25 |
| W6 | [Integration and release](06-integration-release.md) | W1-W5 exits | All scenarios; primary A17-A18 |
| W7 | [Bug fixes](07-bug-fixes.md) | W6 candidate state | W7 regression tests; matrix additions |

## Execution Order

1. W0 inventories dirty changes and establishes executable failure cases and
   concrete contracts before changing shared lifecycle/policy behavior.
2. W1 delivers a thin vertical slice: real decision, persisted resolution,
   model-visible outcome and basic UI terminal state.
3. W2 and W3 build on W1's interface; do not independently redesign resolution
   or copy policy checks into clients.
4. W4 can proceed independently after its baseline review. Preserve current
   changes until each hunk has a keep/revise/exclude decision.
5. W5 uses existing mediation, then W2 integrates schedule confirmation cards.
6. W6 validates the combined candidate and corrects public documentation.

Every workstream owns its end-to-end behavior and focused regression tests.
W6 is not a bucket for unfinished policy, authorization or UI work.

## Working Tree Discipline

- The current tree contains uncommitted memory/trace changes and additional
  room fixtures/tests/settings/file changes; not all are v0.2.7 scope.
- Before implementation, establish a v0.2.7 branch/candidate rooted in the
  released baseline without losing existing edits. Do not stash, reset or
  move user work as an unannounced side effect.
- Record candidate commit plus an exact patch/tree identifier for dirty
  validation; tests of the whole dirty tree cannot establish a scoped pass.
- Commit/push only with operator approval. No version bump, tag, publication,
  paid provider calls or real schedule side effects are authorized by a spec.

## Evidence Convention

Create `results/` records when running checks, not as pre-filled success files.
Use the [matrix evidence template](acceptance-matrix.md#evidence-format).
Status is planned, in progress, pass, fail or blocked; never infer pass from
source inspection, an earlier release's checks or a skipped scenario.
