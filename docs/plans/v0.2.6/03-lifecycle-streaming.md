# W3 - Streaming, Controls And Recovery

Status: implemented and verified locally;
[completion evidence](results/2026-11-26-w3-complete-local.md) supplements the
[earlier recovery evidence](results/2026-11-26-w3-recovery-local.md).
This sign-off covers the original lifecycle scope, not the later composer
requests below. W5 release integration remains a separate gate. Dependencies: [W0](00-contracts-fixtures.md),
[W1](01-rooms-vertical-slice.md), [W2](02-context-handoffs.md).
Acceptance: A08-A11, A17; contributes controls/regressions to A18-A19.

## Additional Operator Requests

The expanded UI scope is implemented and verified locally:
[mention/composer evidence](results/2026-11-27-w3-mentions-local.md).
Typing `@` opens an accessible room-member picker; `@Everyone` selects all
current members for independent runs; the composer auto-grows and the
timeline has a Jump-to-latest control matching the conversation view.
Workflow/sequence execution remains excluded.

## Operator Outcome

Watch multiple agents work, answer the right approval/question, stop or retry
one invocation and recover the room after navigation or restart without
duplicated work or lost attribution.

## Source Targets

`run_manager.py`, run status/controls in `api/chat.py`, `event_persistence.py`,
`syscall/mediator.py`, approval/elicitation handlers, startup reconciliation and
W1 room hydration/stream routes. Frontend room state plus reusable conversation
bars/messages, notifications, trace deep links and `lib/api.ts`.

Do not fork the run state machine or build a second complete event ledger.
Use durable existing run/call records and W0's room ordering/replay contract.

## Implementation Slices

1. **Correlated streams.** Route events using room/message/invocation/run/member
   identity, never display name or "currently selected agent". Keep one member's
   thinking/tool block out of another member's answer. Persist final/partial
   output associations so refresh does not depend on an in-memory buffer.
   Reserve one stacked card per accepted recipient in submission order; render
   each stream independently without completion-order sorting or text merging.
2. **Truthful state projection.** Derive status and cost from recorded runs/calls.
   Distinguish awaiting approval/input from running. Preserve unknown cost and
   avoid double-counting a shared timeline projection.
3. **Scoped operator controls.** Present exact agent/run/call on approval and
   elicitation controls. Reuse authorization/mediation; Stop only the selected
   invocation and preserve cancellation/partial-output semantics.
4. **Idempotency and explicit retry.** Honor duplicate submission/event keys.
   An explicit retry is a new linked attempt with a warning about repeated
   side effects. A stopped/failed attempt never silently resumes itself.
5. **Hydrate/reconnect.** Load durable ordered history plus active runs, reconcile
   replay/streamed events and surface unrecoverable gaps. Preserve draft, scroll
   position and recipient/reply selection when navigating or reconnecting.
6. **Restart/failure convergence.** Reconcile abandoned runs to interrupted and
   pending room associations to accurate terminal/pending outcomes under D02.
   Cover restart between admission and launch. Do not replay a model call,
   tool or scheduled-looking assignment automatically.

Membership/archive remains coordinated with admission and active work.
Transport failure is not proof a run stopped; refresh its durable status.
Pending approvals cannot be granted to the wrong invocation after hydration.

## Verification

Use F04, F07 and F08. Suggested suites:
`backend/tests/test_room_lifecycle.py` and frontend room-stream reducer/control
tests, followed by browser integration.

- Run two agents with parallel approval-needing tool calls; use deterministic
  barriers to catch shared AsyncSession commits and misattributed events.
- Deny A, answer B, stop A, then confirm B continues with its own authority.
- Duplicate/reorder stream frames and retry identical HTTP requests; verify
  exactly one admitted run per recipient and one rendered durable result.
- Drop network/navigate during output and approval waits; rehydrate without
  phantom spinners, lost controls or duplicate messages.
- Finish the second recipient before the first; verify card order, scoped
  controls and the reader's scroll anchor remain stable, including after reload.
- Crash/restart a disposable gateway at admission, mid-stream and awaiting
  approval. Assert interrupted state and zero automatic replay of effects.
- Explicitly retry a failed/stopped attempt; preserve lineage and partial output.
- Browser-test keyboard approval/input, multiple simultaneous streams, scroll
  behavior, notification deep links and trace attribution.

## Exit

- [x] Independent streams/controls are correct under failure and concurrency.
- [x] Durable status converges after reconnect/restart without automatic effects.
- [x] Existing per-run DB lock regression and direct-chat lifecycle tests pass.
- [x] Cost/status projections reference existing sources of truth.
- [x] Owned acceptance evidence includes real-browser recovery, not unit tests only.
