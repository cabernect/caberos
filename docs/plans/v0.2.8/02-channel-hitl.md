# W2 - Shared Text-Based Channel HITL

Status: planned. Depends on W0 D02/D03. Owns A06-A09.

## Experience

```text
Caber: Approval A7: publish "Morning report" to [exact target].
       [bounded authoritative preview and gate reason]
       Expires at 09:05 Asia/Ho_Chi_Minh.
       Reply "approve A7" or "reject A7".
You:   approve A7
Caber: Approval accepted. Action execution is still pending.

Caber: Question Q3: Which market? Vietnam / US
       Reply "answer Q3 Vietnam" or "answer Q3 US".
You:   answer Q3 Vietnam
Caber: Answer accepted.
```

Text is the baseline on all eligible two-way adapters; buttons are optional.
Do not introduce Slack support implicitly: a future Slack adapter must satisfy
the same sender/auth/transport contract before receiving decision authority.

## Tasks

- [ ] W2.1 Add operator pairing/revocation in existing channel configuration.
  Verify the platform person and private conversation through both authenticated
  dashboard setup and a real adapter event. Pairing references are single-use,
  expire and are never passed to the model.
- [ ] W2.2 Render pending decisions as bounded text using authoritative stored
  args/proposal, not model prose as the action definition. Record correlation
  and request reference; use existing deadline/reminder policy. Route only to
  an explicitly configured authorized decision conversation.
- [ ] W2.3 Implement a shared deterministic command parser before chat-model
  dispatch. Apply D03 grammar, answer-option validation and clear usage errors.
  A command must not accidentally start an unrelated normal agent run.
- [ ] W2.4 Call shared lifecycle resolution with authenticated actor attribution.
  Preserve current scope, policy, finite deadline, waiter liveness and exact
  proposal binding. No copied approval engine, permanent grants or policy bypass.
- [ ] W2.5 Return accepted versus already-resolved/expired/stopped outcomes.
  Best-effort update any posted request status; a stale visible message cannot
  override backend rejection. Do not let delivery of a receipt re-execute work.
- [ ] W2.6 Integrate Telegram first; exercise Discord and both Zalo adapters
  with recorded fixtures. Record supported/unsupported per adapter and mode.
  Where identity or inbound replies cannot be verified, show dashboard fallback
  rather than promising all-channel support.

## Verification

- Valid approval executes only its intended call; a question answer never
  grants permission. Schedule activation still binds the exact proposal.
- Ordinary "yes", a quoted/forwarded/edited command, wrong user/chat/connection,
  revoked pairing, guessed reference and invalid choice cannot resolve it.
- Dashboard versus channel, two channel replies, timeout versus response,
  Stop and restart each have one durable outcome and no duplicate side effect.
- Duplicate platform event IDs are idempotent; stale messages after re-pairing
  do not acquire new authority. Replay checks must not depend only on memory.
- No-reference/unknown-reference command gets bounded deterministic help;
  normal non-command conversation still behaves normally.
- Existing `deny`/`operator`/`auto_approve` policies retain their documented
  meaning; enabling HITL transport changes no grants or auto-approval settings.

Automated tests use adapter payload fixtures and fake senders. Real channel
messages/pairing tests require explicit operator consent.
