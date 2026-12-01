# W1 - Rooms And The First Invocation

Status: implemented locally; W5 integration/acceptance pending. Dependencies:
[W0](00-contracts-fixtures.md), D01-D05. Evidence:
[2026-11-26 W1/W2 local](results/2026-11-26-w1-w2-local.md).
Acceptance: A01-A03, A05-A06, A14 and the persistence portion of A18.

## Operator Outcome

Create a room, add an existing agent, post a note, explicitly mention the
agent and receive a durable attributed answer. Reopen the room and see the
same history while existing direct chats continue to work.

## Scope And Source Targets

Backend targets: `models/`, `db.py`, `db_backends/`, API router registration,
`api/chat.py`, `runner.py`, `pipeline.py` and execution/session admission.
New room model/service/router modules are proposed; follow W0 naming.

Frontend targets: routing/navigation, `lib/api.ts`, `lib/types.ts`, chat input
and existing conversation components. Add focused room components rather than
copying the entire `Conversation.tsx` state machine.

This slice includes the minimum real one-agent stream and terminal-state
hydration. W3 hardens concurrent controls/recovery; it does not excuse W1 from
producing an inspectable real run. No file sharing until W4.

## Implementation Slices

1. **Additive persistence.** Implement the W0 room, membership, note and invocation
   associations. Preserve existing session/run ownership. A room note has no
   synthetic Run. Keep historical agent IDs/labels after removal/unavailability.
2. **Authenticated lifecycle.** Implement room list/detail/create, idle-only
   rename/membership/archive and paginated history. Archive is read-only;
   removed/re-added participation follows W0, not silent session reuse.
3. **Safe execution scope.** Introduce room-specific member sessions, admitted
   through the normal runner/pipeline. Enforce W0's minimal room privacy/close
   restrictions from the first invocation; never temporarily reuse a direct
   chat session while waiting for W2.
4. **Operator dispatch.** Persist structured recipient IDs and reply identity.
   Validate live membership and availability server-side. Admit one addressed
   agent atomically with the user message/run association and idempotency key.
   Later multi-recipient support must use the same public submission contract.
5. **Room surface.** Add room list, empty state, create/member controls and
   archive state in the existing warm/olive design language. Show disclosure
   of shared history/provider egress before adding a member.
6. **Composer and timeline.** Insert stable-ID mention chips with disambiguation.
   A plain note never starts a model. Unresolved mentions get an actionable
   validation message. Display actual author/run association and final outcome;
   generated/quoted/code mentions do not invoke anyone.
   Place the agent's response in its own vertically stacked card under the
   triggering message, with the identity/status and reply source visible.

Do not expose a multi-recipient UI that silently runs only the first target.
Until W2 is integrated, keep that unfinished path explicitly unavailable in the
development slice; final release scope still requires multi-agent dispatch.

## Verification

Use F01-F03 and F07. Suggested new suites: `backend/tests/test_rooms.py` and
focused frontend room/composer tests; exact filenames are implementation choices.

- Test lifecycle and permissions through public APIs, not ORM getters alone.
- Count model calls and Run rows: zero for notes and unaddressed replies,
  exactly one for an accepted explicit single-agent assignment.
- Test duplicate names, removed/unavailable agents, malformed recipients,
  forged room IDs and membership/archive admission races.
- Verify opening/listing/managing a room does not call a model or grant tools.
- Upgrade/reinitialize F01 twice; compare legacy histories and provenance.
- Verify private sentinel content is absent from the first room request and
  room close cannot silently learn shared content into global/private memory.
- Browser smoke: create, add, note, mention, stream, navigate away/back and
  archive when idle. Use a scripted provider and isolated QA environment.

## Exit

- [ ] Full operator journey above works, with durable real run attribution.
- [ ] Lifecycle, note/mention and isolated-session tests pass.
- [ ] Legacy sessions are not relabelled, moved or automatically made into rooms.
- [ ] Context/admission contracts remain usable by W2 without a second harness.
- [ ] Record evidence for owned acceptance cases; carry unresolved cases honestly.
