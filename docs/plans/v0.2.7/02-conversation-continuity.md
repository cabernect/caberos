# W2 - Conversation Continuity And Decision UX

Status: planned. Depends on W1 contracts; integrates W3 policy and W5 previews.
Owns A08/A10-A12 and user-facing portions of A03-A09.

## Operator Outcome

"I know what is happening, why I am needed and what I can do next, even after
I navigate away, reconnect or return after the decision expired."

## Implementation Slices

- [ ] W2.1 Map working, working-with-pending-decisions, blocked, completed,
  failed, stopped and interrupted into honest display states. Derive them
  from existing durable run/call state, not an independent frontend timer.
- [ ] W2.2 Extend existing decision presentation: approval shows exact action,
  target/consequence, gate reason, scope, deadline/policy and approve/deny;
  clarification shows missing information/options/free text. Label model
  explanations and redact sensitive arguments through existing mechanisms.
- [ ] W2.3 Support expired/cancelled/interrupted terminal cards, with decision
  receipt separate from action outcome. Clear controls on resolution from
  another tab; a transport error must not undo an accepted server decision.
- [ ] W2.4 Preserve drafts on recoverable submit errors and isolate optimistic
  updates by stable IDs. Remove `slice(0, -2)` rollback assumptions so arriving
  messages are not lost. Stale-state errors show history and continuation,
  not an endlessly reopened question.
- [ ] W2.5 Hydrate all pending/resolved decisions after navigation/reconnect
  from authoritative projections; reconcile replayed/out-of-order events.
  Do not let one question replace another concurrent call's question.
- [ ] W2.6 Implement explicit continuation using the normal send/retry path:
  selected prior context, fresh admission and visible linkage to the prior
  run. In Rooms retain recipient/file selection and idempotent sends.
- [ ] W2.7 Show bounded reminders and route inbox/toast actions to exact
  room/session/run/call origin. Scripted external channels provide an authorized
  dashboard route or an honest unsupported response, never an authority upgrade.
- [ ] W2.8 Integrate Standard/YOLO approval explanations and schedule configuration
  previews into existing settings/cards. No new global attention dashboard.
- [ ] W2.9 Verify keyboard focus after resolving a card, screen-reader status,
  mobile wrapping, IME, stream scrolling and Jump-to-latest. Preserve current
  theme and existing agent/room layout patterns.

## Primary Files

`frontend/src/pages/Conversation.tsx`, `pages/conversation/`,
`pages/Rooms.tsx`, `pages/rooms/stream.ts`,
`components/ui/approval-card.tsx`, notification views/store,
`components/SettingsOverlay.tsx`, `lib/{api,types}.ts`.
Backend projection changes remain owned jointly with W1, not reimplemented
from optimistic client-only inference.

## Verification

- Extend `Rooms.test.tsx`, `rooms/stream.test.ts`, settings/notification tests
  and focused conversation decision tests using F02/F04/F08.
- Real-browser sequence: ask, navigate away/back, answer in another tab,
  disconnect/reconnect, expire, then continue. No phantom pending prompt.
- Hold one tool while a sibling progresses; deny one member's action without
  affecting another. Verify precise attribution, action outcome and draft state.
- Fail submission before acceptance and drop transport after acceptance.
  Typed text remains recoverable; committed outcomes survive hydration.
- Exercise narrow width, tab/Enter/Escape, IME and accessible status labels.

## Exit

- [ ] Direct chat and Rooms implement the same decision semantics.
- [ ] Reconnect and terminal decisions are usable without reading raw traces.
- [ ] Continuation is visibly a new run, never a claim of old-call replay.
- [ ] Browser evidence and focused UI tests cover the full return journey.
- [ ] English/Vietnamese wording and public documentation changes are recorded
  for W6; no invented progress or unsupported channel promises.
