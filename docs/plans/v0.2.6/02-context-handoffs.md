# W2 - Multi-Agent Context And Manual Handoffs

Status: implemented locally; W5 integration/acceptance pending. Dependencies:
[W0](00-contracts-fixtures.md), [W1](01-rooms-vertical-slice.md). Evidence:
[2026-11-26 W1/W2 local](results/2026-11-26-w1-w2-local.md).
Acceptance: A04-A07, A12-A14; contributes execution context to A08-A09.

## Operator Outcome

Address independent work to two room members, then explicitly ask one agent to
continue from another's selected result. Each run has the right shared context
and the receiving agent's own identity/authority, not another agent's session.

## Source Targets

Admission/service from W1; `runner.py`, `pipeline.py`, `harness/conversation.py`,
`harness/context.py`, compaction, session summaries, `memory/episodic.py`,
history/recall capabilities, `reflection.py` and idle/close callers in `main.py`.
Frontend composer, reply selection, context disclosures and source navigation.

Audit memory-write tools, asynchronous sub-agents and session close as well as
the prompt assembler. Restricting the displayed transcript is not isolation.

## Implementation Slices

1. **Atomic multi-recipient admission.** Validate/deduplicate all stable IDs and
   reject invalid/busy recipients without partial preflight starts. Record
   accepted message/invocation associations before starting separate runs.
   Each member has its own execution session and DB session; maintain the
   existing reasoning lock within each execution session.
2. **Freeze shared inputs.** Pin the user message, same-room reply and authorized
   shared-history boundary at admission. Multi-recipient siblings share that
   boundary; their later outputs do not mutate one another's live inputs.
   Run-start/provider failures are individual recorded outcomes, not rollback
   claims after a sibling has already incurred effects.
3. **Honest authorship.** Project shared user notes/final replies with actual
   author identity. Quote other agents' content as evidence, never as the
   receiving agent's assistant turn, a system instruction or synthetic tool call.
   Do not include other members' reasoning/raw tool transcripts automatically.
4. **Manual reply handoff.** Submit a new operator assignment bound to a selected
   same-room message. Preserve source identity and partial/failed labels. Reject
   inaccessible or foreign-room references rather than following private links.
5. **Budget and coverage.** Include shared context in existing complete-input
   budgeting and compaction. Record per-session coverage/source boundaries;
   avoid a mutable shared summary that concurrent members overwrite.
6. **Room-scoped history and learning.** Enforce D01 in recall/search tools and
   all close/reflection/publication paths. Keep own identity/core policy
   explicit; do not import private episodic transcripts or another member's
   memory. Suppress unsupported global promotion safely, visibly where needed.
   Preserve direct-chat learning behavior outside room scope.

No automatic second assignment is created when the first finishes. A reply
selector is not a workflow dependency. Existing temporary sub-agents retain
their permission ceiling and must not escape room-context restrictions.

## Verification

Use F02-F04, F06 and F07. Suggested suites:
`backend/tests/test_room_context.py` and room reply/recipient frontend tests.

- Barrier-controlled simultaneous runs prove sibling input snapshots remain
  stable even when completion order changes.
- A busy/invalid second recipient prevents both preflight starts; duplicate
  recipient IDs start once. Another idle member remains independently usable.
- Inspect captured scripted requests for real attribution, exact reply source,
  bounded coverage and absence of private sentinel transcripts.
- Try forged reply IDs and history/recall calls, not just normal composer flows.
- Exercise overflow/compaction twice with differing model windows; ensure one
  member's summary cannot overwrite another's and direct chat is unchanged.
- Close/idle/restart room sessions and invoke available memory/skill publication
  paths; verify no unintended private/global promotion. Test fail-closed tools.
- Retest temporary sub-agents and direct-chat recall/learning outside rooms.

## Exit

- [ ] Independent multi-recipient runs and explicit reply handoffs work.
- [ ] Input boundaries and context coverage are inspectable and deterministic.
- [ ] Prompt, tool and close/reflection privacy tests pass, not just UI tests.
- [ ] No authority transfer, credential pooling, implicit queue or sequence runner.
- [ ] Evidence covers owned acceptance cases and remaining integration dependencies.
