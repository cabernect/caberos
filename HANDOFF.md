# HANDOFF - v0.2.10 W2/W3/W4 channel work

Branch: `feat/channels-w4` (off latest main). W2.1/W2.3-W2.9 merged through
PR #134 (`366934a`); W3 Discord Gateway merged through PR #136 (`6965c5b`)
including review hardening, the Discord-required User-Agent fix, the
channel-lifecycle SSE stream and multi-channel connect. A partial live
round-trip (guild-channel text in → agent run → REST reply) was verified on
2026-12-18; remaining W3.7 legs (DM, native thread, attachment, file-out,
decision, reconnect) stay open.
W4.1-W4.8 Slack Socket Mode are implemented in the working tree on
`feat/channels-w4` — real adapter in `channels/slack.py` (was a stub),
31-test `tests/test_slack_socket.py` suite, docs updated EN+VI. W4.9 live
operator-authorized workspace validation remains open.
Plan specs: `docs/plans/v0.2.10/02-channel-foundation.md`,
`docs/plans/v0.2.10/03-discord-gateway.md` and
`docs/plans/v0.2.10/04-slack-socket-mode.md`.
Progress evidence: `docs/plans/v0.2.10/test_result/2026-12-16-w2.1-w2.4-progress.md`,
`docs/plans/v0.2.10/test_result/2026-12-16-w2.5-progress.md`,
`docs/plans/v0.2.10/test_result/2026-12-16-w2.6-progress.md`,
`docs/plans/v0.2.10/test_result/2026-12-16-w2.7-progress.md`,
`docs/plans/v0.2.10/test_result/2026-12-16-w2.8-progress.md`,
`docs/plans/v0.2.10/test_result/2026-12-17-w2.9-progress.md`,
`docs/plans/v0.2.10/test_result/2026-12-17-w2-pr-review-hardening.md`,
`docs/plans/v0.2.10/test_result/2026-12-17-w3-progress.md` and
`docs/plans/v0.2.10/test_result/2026-12-18-w4-progress.md`.
Start a session with: "Continue v0.2.10 on branch feat/channels-w4 -
read HANDOFF.md first, use ponytail."
Repo rule: **ask before committing or pushing**. Do not commit merely because
the tree is green.

## Done and committed before this pass

- W0.3/W0.5 audits in `docs/plans/v0.2.10/00-contracts-fixtures.md` — concrete
  baseline symbols and the fixed admission schema.
- `channel_admissions` table plus `channels/admission.py` engine: durable
  bounded admission, dedup, owner/lease claims, terminal settling, per-conversation
  FIFO drain, recovery and tombstone pruning.
- Ingress rewired: Telegram polling, Zalo Bot polling and webhook receiver now
  admit before heavy work; webhook ACK is after admission commit.
- PR #132 / commit `8a8667c` is the durable-admission base. The present dirty
  tree builds on it.

## Done in commit `1bf5807`

### W2.1 — normalized identity/reply metadata

- `InboundMessage`, `Run`, `Session` and `channel_outbound_files` now carry
  additive D03 metadata: `channel_config_id`, `actor_id`, `event_id`,
  `conversation_key`, and bounded reply-address JSON where applicable.
- SQLite/Postgres additive patches are in both DB backends and were smoke-checked
  against the dev SQLite schema.
- `runner.py`/`run_manager.py` thread a `provenance` dict into the pipeline.
  The admission drain reconstructs it from the admission row plus payload.
- Telegram extracts actor/update/message-thread/reply ids. Zalo Bot, Zalo OA
  and Discord populate the normalized metadata they currently have. Legacy
  Telegram/Zalo conversation keys intentionally remain
  `platform:connection:chat_id`; thread data rides in reply-address metadata.
- Pipeline session resolution first tries normalized `conversation_key`, then
  preserves legacy Telegram/Zalo channel+chat reuse and backfills the new columns.
  A keyed thread-native non-legacy conversation does not fall through to the
  contact-wide session bucket.
- Chat message history exposes the run provenance fields. Frontend types map
  them but do not yet render them as user-facing labels.
- Decision notifications prefer the run reply address, falling back to session
  provenance. Telegram text/file delivery uses `message_thread_id` from
  `OutboundMessage.reply_address`.
- `channel_send_file` records the session reply address onto selected-file rows;
  final run delivery sends files with the run's reply address.

### W2.3 — ordering and decision bypass proof

- `list_sessions` prefers live `running`/`awaiting_approval` rows over newer
  `pending` rows, so queued work does not hide the active reconnect target.
- New ordering tests prove a blocked first final delivery cannot be overtaken
  by the second, while a blocked lane does not block an unrelated conversation.
- New decision-bypass test proves a waiting run can be approved while ordinary
  admissions are queued; no decision admission and no new run are created.

### W2.4 — lifecycle foundation

- `Channel` now owns explicit lifecycle state: disabled/connecting/ready/
  reconnecting/error, redacted error, transition time, last-ready time and
  public identity.
- Ready requires adapter handshake before listener startup. Telegram, Zalo Bot,
  Zalo OA and Discord implement handshakes. Polling loops mark transient poll
  failures reconnecting and restore ready after a successful poll.
- Registry startup creates lifecycle ownership asynchronously; reload/remove/
  shutdown cancel and await the old owner before replacement.
- `list_active_channels`, home projection and channel API no longer treat mere
  instance presence as connected.
- Channels UI renders Live/Connecting/Reconnecting/Connection error/Paused and
  Connected counts based on `lifecycle.ready`.
- `_redact_lifecycle_error` now walks a bounded exception cause chain because
  real httpx transport wrappers can stringify to `""`; never leave a blank
  operator-facing error.

## Done in commit `7d1980d` — W2.5

### Modes, tokens and read boundaries

- `channels/modes.py` is the canonical platform-mode vocabulary: Telegram
  polling/webhook, Zalo Bot polling/webhook, Zalo OA webhook, Discord
  webhook/gateway and Slack socket. API writes reject unsupported modes; the UI
  renders legacy values honestly instead of silently converting them.
- `ChannelConfig.encrypted_app_token` is additive in the model and SQLite /
  Postgres patch lists. API output exposes `has_app_token` only.
- Create/update request models use `SecretStr` for bot token, app token and
  webhook secret. Blank/absent update values keep existing material; explicit
  remove flags clear it; simultaneous replace-and-remove is a 422.
- Enabled Slack socket configuration requires an app-level token at creation
  and after relevant updates.
- Secret-looking keys/values in generic `extra_config` are rejected on write.
  Existing rows are fail-closed scrubbed with `redact_json_with_secrets` and
  bounded before API projection.
- `serialize_inbound_payload(..., secrets=...)` redacts configured secret
  material before admission persistence; webhook, Telegram and Zalo Bot call
  sites pass channel secret values.
- `redact_with_secrets` avoids destructive short exact-string replacement;
  `redact_json_with_secrets` handles exact JSON scalar matches while using
  substring replacement only for sufficiently long secrets.

### Identity, readiness and duplicate ownership

- Verified handshake identity is redacted before projection and claimed as
  listener ownership before listener startup. A second live config with the
  same public identity fails as `duplicate listener identity — already
  connected for agent …` and its listener never starts.
- Failed/cancelled startup and token rotation release listener ownership.
- Slack has a W2 foundation adapter. `auth.test` verifies bot/workspace
  identity, composite team+bot identity is used for ownership, and ingress /
  delivery honestly remain unimplemented until W4.
- Webhook ingress returns 503 before verified ready instead of accepting
  events merely because an instance exists.
- Channel lifecycle errors, adapter exception receipts/logs, outbound delivery
  errors and test-channel errors now route through channel-aware redaction
  rather than raw exception strings.
- Channels UI includes Slack, separate app-token fields, token keep/replace/
  remove controls, platform-specific mode radios and honest W3/W4 transport
  guidance.

## Done in commit `a291a77` — W2.6

### Thread-scoped deterministic decisions

- `try_channel_decision` now accepts normalized `conversation_key`,
  `reply_address` and `actor_id`; production `maybe_handle_decision` wiring
  passes them from adapter/admission-rehydrated inbound messages.
- Scoped approvals/questions resolve only rows belonging to the same exact
  conversation key. If either side carries a thread ID, it must match exactly:
  root messages cannot resolve thread prompts and cross-thread commands miss.
- A run's own reply address remains authoritative. Session reply provenance is
  only a legacy fallback when the run has no address, so a newer thread cannot
  steal or block a root conversation's pending decision.
- Direct legacy service callers that omit all scope metadata keep the old
  agent-wide reference behavior. Scoped calls can use only the legacy
  same-platform/same-chat fallback for pre-D03 rows (including
  reply-address-only partial metadata); keyed rows cannot escape
  into another workspace/channel/thread or dashboard/unscoped run.
- Candidate lookup and pending-only/first-valid-response/usage-error semantics
  remain the existing deterministic service; decisions still bypass admission
  and never enter FIFO lanes.
- Decision audit actors prefer verified platform `actor_id` where available,
  preserving chat identity as the legacy fallback. This records group actors
  without adding per-person authority roles.
- The resolver reloads the current channel row at execution time. Disabled
  channels and chats removed from the current allow-list cannot resolve stale
  pending decisions.

### Explicit Discord/Slack access selection and disclosure

- Creating a new Discord or Slack channel now requires the
  `allowed_chat_ids` field to be explicitly present: `null` selects open
  access, a list selects restricted access. Omitting the field is a 422;
  Telegram/Zalo create semantics are unchanged.
- The Add Channel UI requires an explicit open/restricted choice for Discord
  and Slack, lets the operator seed restricted chat/channel IDs, warns that an
  empty list blocks all chats, and discloses that group participants in an
  allowed conversation can approve/reject/answer actions there.
- Channel cards and English/Vietnamese channel docs now describe same-conversation
  or same-thread decision scope, group participant authority and actor audit
  limits. `docs/TECHNICAL.md` records the resolver contract.

## Done in the W2.7 HEAD slice

- Scheduler `result_destination` accepts bounded optional `reply_address`
  metadata (`chat_id`, `thread_id`, `reply_to_message_id`). The native
  destination `chat_id` remains authoritative; composite conversation keys are
  rejected instead of being treated as adapter chat IDs.
- Scheduled text delivery passes the pinned reply address to adapters.
  Existing destinations without reply metadata remain channel-level; nothing
  infers or migrates them into threads.
- Slack scheduled delivery requires an explicitly allow-listed target at write
  time and dispatch time even when inbound Slack access is open.
- Interactive `channel_send_file` rows prefer the owning run's reply address
  over newer session provenance. Schedule file rows use the pinned explicit
  reply address.
- `GET /api/channels/{id}/chats` returns recent native chat/thread candidates
  with separate `reply_address` metadata. It no longer collapses all thread
  provenance into only chat IDs.
- The Scheduler form fetches recent chat/thread candidates, keeps chat ID and
  thread/topic ID in separate fields, and persists explicit thread routing
  through the normal revision validation path.
- Conversational schedule schema, operator API comments, `docs/TECHNICAL.md`
  and English/Vietnamese scheduler docs now describe these rules.

## Done in the W2.8 tree

- Admission cap check/insert is serialized per daemon loop; oversized payloads
  and cap refusals are operator-visible before ACK/work.
- Tombstones prune at startup and at most hourly while traffic continues.
- Terminal failed/uncertain admissions create redacted operator notifications,
  normally in the same commit as the terminal state.
- The state machine now has a `delivering` crash-line: `run_linked` proves
  dispatch had not begun; `delivering` means platform acceptance is uncertain.
- Startup recovery resumes unlinked/accepted work, adopts exact pre-link runs,
  clears dead leases on not-yet-delivering linked rows, resumes those existing
  runs without starting another run, and marks only interrupted `delivering`
  rows uncertain. Per-admission and aggregate recovery notifications are written.
- A minute lease-maintenance pass renews live owners and recovers dead-owner
  expired pre-link work without waiting for another message in that chat.
- Drain cancellation is shielded from the linked run task. Definitive delivery
  rejection is `failed`; transport/receipt ambiguity is `uncertain`; neither is
  automatically retried or resent.
- English/Vietnamese channel docs and `docs/TECHNICAL.md` document overload,
  recovery, tombstones, visible outcomes and event loss outside platform replay
  guarantees. No exactly-once external delivery is claimed.

## Done in W2.9 (committed in `a4c15be`)

- Telegram and Zalo Bot polling regression tests now prove ordinary updates
  enter the shared durable admission seam with stable connection/event keys.
- Telegram webhook regression coverage proves secret rejection, positive
  admission before ACK, replay dedup, cross-agent config-scoped isolation,
  overload 503 before admission, and payload secret redaction.
- Zalo OA webhook verification now implements the platform's documented
  raw-body SHA-256 `X-ZEvent-Signature` construction. Invalid signatures are
  rejected; the legacy static-secret path remains accepted. A validly signed
  event for an enabled channel whose listener is not running gets retryable
  503 instead of a permanent-looking routing failure.
- Shutdown regression coverage proves `stop_all_channels()` stops distinct
  listeners and releases ownership. Token-rotation coverage now uses a real
  credential replacement and proves the old listener stops before the rotated
  replacement claims ownership.
- Existing revoked-access, duplicate-listener, cross-agent and thread-scope
  suites were audited as the W2.9 matrix; no additional behavior gaps were
  found there.
- English/Vietnamese channel docs and `docs/TECHNICAL.md` now describe Zalo
  OA raw-body signature verification and static-secret compatibility.

## Done in PR-review hardening committed in `481bc4a`

- Admission dedup is checked before backlog/global capacity so platform
  replays remain ACKable duplicates even when new work would be refused.
- The global cap counts all nonterminal admissions, including linked and
  delivering workers, instead of freeing capacity merely because a run linked.
- Drain execution revalidates exact `channel_config_id` ownership, current
  enabled state, registry ownership and current chat access before execution
  and again immediately before reply/notice dispatch. Deleted or replaced
  connections cannot inherit queued work, and disabled/delisted channels do
  not deliver completed runs through cached adapters.
- Selected-file snapshot failures and failed/uncertain file parts now make
  the admission failed/uncertain instead of completed merely because text
  delivery succeeded.
- Regression evidence lives in
  `docs/plans/v0.2.10/test_result/2026-12-17-w2-pr-review-hardening.md`:
  focused matrix **252 passed**, backend full suite **2385 passed, 4 skipped**,
  backend lint/format pass (**411 files**).

## File-only snapshot delivery follow-up

- `deliver_run_reply()` now commits failed snapshot statuses and returns
  `file_errors` even when every selected snapshot is unavailable and no
  deliverable text/file payload remains. The drain therefore settles the
  admission failed with operator visibility instead of completed/"nothing to
  deliver".
- Regression coverage uses the real delivery helper and an actually missing
  snapshot file, not a mocked helper result.

## Done in the W3 Discord Gateway commit

- Discord normal-message ingress is Gateway-only. The adapter discovers
  `/gateway/bot`, honors session-start limits, connects over the v10 JSON
  websocket, handles HELLO/heartbeat ACK health/IDENTIFY/READY/RESUME,
  sequence/session tracking, server reconnects, invalid sessions and fatal
  close codes with bounded jittered reconnect backoff. `websockets==16.1.1`
  is an explicit backend dependency.
- Real `op=0/t=MESSAGE_CREATE` dispatch payloads normalize through W2. Own,
  bot, webhook, system, edit/delete and malformed events drop before access
  checks, CDN downloads, decision resolution or admission. Native Discord
  conversation keys are `discord:<config>:<guild-or-dm-scope>:<actual channel
  or thread id>`; dedup uses the real Discord message id.
- Restricted thread access is fail-closed and verifies immutable parent
  channel metadata through `GET /channels/{thread_id}`. Event-claimed parent
  data is not authority. The verifier is shared by ingress, decision
  resolution/notification and admission execution/dispatch revalidation.
- Attachments remain deferred remote refs until access passes; existing
  media count/size/total bounds and Discord CDN host restrictions apply before
  materialization. Failures become visible notices.
- Outbound Discord delivery posts to the actual channel/thread, preserves the
  first-part message reference, suppresses all mention parsing, splits text at
  2,000 chars and sends one multipart message per file under the 25 MiB cap.
  HTTP 4xx is definitive failure; ambiguous transport outcomes are uncertain.
  429 receives at most one explicit short `Retry-After` retry.
- Legacy Discord webhook/polling configs fail visibly with migration guidance
  rather than claiming connectivity. New Discord setup exposes Gateway only,
  hides webhook URL/secret setup, and explains Message Content Intent plus
  read/send/attach permissions. EN/VI docs and `docs/TECHNICAL.md` match.
- PR #136 review hardening rejects Discord public webhook ingress before body
  parsing/admission, revalidates channel ownership/enabled/access after any
  awaited platform thread-parent lookup for admission, decision resolution and
  pending-decision prompts, and closes client-initiated Gateway reconnects with
  Discord's resumable `4000` code instead of `1000`.


## Verification already green for this slice

W3 synthetic gates are recorded in `2026-12-17-w3-progress.md`: backend
lint/format passed (**412 files**), the focused channel/gateway matrix passed
(**285 tests**), the full backend suite passed (**2418 passed, 4 skipped**),
frontend lint/build passed, website locale/check/build passed, and isolated
browser QA passed with zero console errors. The PR #136 review-hardening
slices are committed on this branch. These gates do not include a real
Discord round-trip.

W2.9 gates are recorded in `2026-12-17-w2.9-progress.md`: backend lint/format
passed (**411 files**), the focused channel operations matrix passed
(**245 tests**), the full backend suite passed (**2378 passed, 4 skipped**),
and website locale/check/build passed. No frontend gate or browser QA is
claimed because no frontend source or browser-visible UI changed.

W2.8 gates are recorded in `2026-12-16-w2.8-progress.md`: backend lint/format
passed, the focused channel suite passed (**199 tests**), the admission suite
passed (**45 tests**), the full backend suite passed (**2371 passed,
4 skipped**), frontend lint/build passed, and website locale/check/build
passed. No browser QA is claimed because this slice has no frontend UI change.

W2.7 gates are recorded in `2026-12-16-w2.7-progress.md`: backend lint/format
passed, the full backend suite passed (**2346 passed, 4 skipped**), focused
delivery/media suites passed (**98 tests**), frontend lint/build and website
build passed, and isolated browser QA verified the thread picker end to end.

W2.6 gates:

- `cd backend && uv run ruff check src/ tests/` — pass.
- `cd backend && uv run ruff format --check src/ tests/` — pass, 410 files.
- `cd backend && uv run pytest -q` — **2338 passed, 4 skipped**.
- Focused decision suite (`tests/test_delivery_decisions.py`) — **45 passed**.
- Browser/scheduler flake regression slice — **47 passed**.
- `cd frontend && npm run lint` — pass, warnings only.
- `cd frontend && npm run build` — pass.
- `cd website && npm run build` — pass with the already-installed Node
  v22.23.5 binary on PATH; the default v22.22.3 is below the website engine
  floor. Locale coverage, Astro check and static build all passed.

Earlier W2.5 gates:

- Full backend suite at that point — **2326 passed, 4 skipped**.
- Focused W2.5 suites (`tests/test_channels.py` + `tests/test_channel_lifecycle.py`)
  — **132 passed**; admission suite — **91 passed**.
- Earlier W2.1/W2.3/W2.4 focused channel/chat selection — **125 passed**.
- Migration columns were smoke-checked on the dev SQLite DB: sessions, runs and
  channel_outbound_files all have the additive columns.

W2.6/W2.7 also hardened pre-existing asynchronous tests that repeatedly blocked
full-suite verification: the browser download fixture uses a threading HTTP
server for Chromium's parallel connections and now polls for asynchronous
download completion, while the scheduler notification assertion polls instead
of assuming a fixed 200 ms landing time. Product behavior is unchanged.

## Browser/manual QA already performed

Isolated synthetic QA only, never replacing the normal dev DB: backend
`127.0.0.1:8091`, frontend `127.0.0.1:5174`, temp roots under
`/tmp/caberos-w2qa`, local mock OpenAI-compatible server on `127.0.0.1:8092`.

- Fake polling channel appeared as `Live · polling as @qabot · replies with QA
  Agent`.
- Disable toggle changed it to `Paused · polling · messages are not being read`;
  re-enable returned Live.
- Invalid-token Telegram appeared as `Connection error · polling — [Errno 54]
  Connection reset by peer` after the blank-error fix.
- Consecutive dashboard messages through the local mock model: first started
  run was the active reconnect target, Stop was exposed in-flight, ordered
  user/assistant messages persisted, and switching sessions preserved separate
  histories.
- Screenshots were temporary under `/tmp/caberos-w2qa/shots/`, not repo fixtures.

W2.5 browser QA used `/tmp/caberos-w25qa` on the same isolated ports. The
Channels overview showed one fake listener live and the second same-identity
config in `duplicate listener identity` error. The Slack tile rendered as
Socket Mode; the Add Channel modal exposed the separate app-level token field
and submitting without it produced `Slack socket mode requires the app-level
token` without creating a channel. Browser console had zero errors. Live
screenshots are temporary under `/tmp/caberos-w25qa/shots/`, not repo fixtures.

W2.6 browser QA reused the same isolated environment after restarting the QA
backend. Discord Add Channel showed the explicit access radio choices and
submitting without one produced `Choose who may message this agent`; no
channel was created. Slack Socket Mode setup showed the same disclosure, and
selecting `Allowed chat IDs only` exposed the final ID-field copy
`Comma-separated IDs — empty blocks all chats`. Browser console had zero
errors. Temporary screenshots: `w26-discord-access-validation.png` and
`w26-slack-restricted-access.png` under `/tmp/caberos-w25qa/shots/`.

W2.7 browser QA restarted the isolated backend again, seeded synthetic
`qa_fake` thread provenance, and used the Scheduler form end to end. The
recent-destination picker listed `qa-chat-1 · thread topic-alpha` and
`qa-chat-1 · thread topic-beta`; selecting beta populated native chat
`qa-chat-1` and thread `topic-beta` separately. The created schedule revision
persisted that reply address without composite chat IDs, Edit round-tripped it,
and a final clean navigation had zero console errors. Temporary screenshot:
`w27-scheduler-thread-picker.png` under `/tmp/caberos-w25qa/shots/`.

W3 browser QA used the same isolated environment and a synthetic legacy
Discord row. Add Channel showed the explicit access choice, Gateway-only mode
and corrected `Enable Message Content Intent` copy. The legacy row showed the
visible migration error, Edit honestly offered `Webhook (legacy)` plus
`Gateway`, no misleading Discord webhook URL/callback copy appeared, and the
browser console/error capture was clean. Temporary screenshots include
`w3-discord-gateway-add.png`, `w3-discord-legacy-error.png` and
`w3-discord-legacy-edit.png` under `/tmp/caberos-w25qa/shots/`.

## Key decisions to not relitigate

- Run linkage crash window: serialized per-conversation execution makes
  adoption unambiguous; crash between run start and link commit remains the
  accepted tiny window. Recovery never re-runs linked rows.
- Decisions never enter admission — adapters resolve them pre-admission, which
  is the D05 bypass.
- Webhook ACK happens after admission commit. `admit_and_drain` awaits only the
  commit, not the FIFO lane.
- Admission payload cap is 8000 chars and must remain valid JSON. Text is the
  compressible part; metadata/remote refs are structurally bounded. Media bytes
  never persist in payload JSON.
- Telegram/Zalo legacy conversation keys must not move in W2. Thread-native
  Slack/Discord semantics land in W3/W4 on top of the normalized key/address.
- One backend process is assumed by D06 for now.
- Do not treat every `run_linked` admission as uncertain: `delivering` is the
  crash-line. Linked-but-not-delivering rows may finish only the existing run;
  interrupted delivery is never auto-resent.

## Next in order

1. W3.1-W3.6 are implemented, synthetically verified and committed on
   `feat/channels-w3`; review/merge the open W3 PR. W3.7 still needs live
   operator-authorized Discord credentials for DM + guild-channel + thread +
   attachment + decision + reconnect validation. Until then A11-A13 remain
   unproven on the real platform.
2. Next implementation work after W3 is W4 Slack Socket Mode. Check unfinished
   W0.6/W0.9 fixture/planning gates before relying on Slack transport details.

## Gotchas

- Do not mistake `Channel` instance presence for readiness; use
  `lifecycle_status()["ready"]`.
- Do not put secrets in lifecycle errors, generic `extra_config`, diagnostics
  or audit payloads. Use `redact_json_with_secrets` for JSON-shaped data and
  channel `_secret_values()`/redaction helpers; exact substring replacement is
  intentionally length-limited so tiny tokens do not corrupt ordinary text.
- `legacy_route` in `Pipeline._resolve_session` is deliberately coupled to
  keyed/non-keyed routing; changing it can merge or split user histories.
- `channel_send_file` test fixtures often insert channels directly into
  `_active_channels` in disabled initial lifecycle state; tighten readiness
  checks only after updating those fixtures deliberately.
