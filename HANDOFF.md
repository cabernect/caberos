# HANDOFF - v0.2.10 W2 channel foundation

Branch: `feat/channels-w2`; commit `1bf5807` contains the W2.1/W2.3/W2.4
implementation slice. The current uncommitted tree adds the verified W2.5
configuration/identity/secret-handling slice.
Plan spec: `docs/plans/v0.2.10/02-channel-foundation.md`.
Progress evidence: `docs/plans/v0.2.10/test_result/2026-12-16-w2.1-w2.4-progress.md`
and `docs/plans/v0.2.10/test_result/2026-12-16-w2.5-progress.md`.
Start a session with: "Continue v0.2.10 W2 on branch feat/channels-w2 -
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

## Done in the current uncommitted tree — W2.5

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

## Verification already green for this slice

- `cd backend && uv run ruff check src/ tests/` — pass.
- `cd backend && uv run ruff format --check src/ tests/` — pass, 408 files.
- `cd backend && uv run pytest -q` — **2326 passed, 4 skipped**.
- `cd frontend && npm run lint` — pass, warnings only.
- `cd frontend && npm run build` — pass.
- Focused W2.5 suites (`tests/test_channels.py` + `tests/test_channel_lifecycle.py`)
  — **132 passed**; admission suite — **91 passed**.
- Earlier W2.1/W2.3/W2.4 focused channel/chat selection — **125 passed**.
- Migration columns were smoke-checked on the dev SQLite DB: sessions, runs and
  channel_outbound_files all have the additive columns.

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

## Key decisions to not relitigate

- Run linkage crash window: serialized per-conversation execution makes
  adoption unambiguous; crash between run start and link commit remains the
  accepted tiny window. Recovery never re-runs linked rows.
- Decisions never enter admission — adapters resolve them pre-admission, which
  is the D05 bypass. Thread-aware matching is still W2.6.
- Webhook ACK happens after admission commit. `admit_and_drain` awaits only the
  commit, not the FIFO lane.
- Admission payload cap is 8000 chars and must remain valid JSON. Text is the
  compressible part; metadata/remote refs are structurally bounded. Media bytes
  never persist in payload JSON.
- Telegram/Zalo legacy conversation keys must not move in W2. Thread-native
  Slack/Discord semantics land in W3/W4 on top of the normalized key/address.
- One backend process is assumed by D06 for now.

## Next in order

1. Inspect `git status`/`git diff` before editing; new work should build on
   `1bf5807` and must still ask before any commit or push.
2. W2.6: thread-aware deterministic decision matching and group-authority
   disclosure; preserve deny/open/restricted behavior. Check unfinished
   W0.6/W0.9 fixture/planning gates first.
3. W2.7: finish reply-address use for scheduler destinations and chat-picker
   responses; do not put composite session keys in adapter chat IDs.
4. W2.8/W2.9: cleanup/overload visibility, restart matrix, token rotation,
   revoked access, duplicate same-bot configs and cross-agent/thread isolation.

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
- Earlier in the pass `tests/test_browser.py::test_download_lands_in_staging`
  failed once with an empty staged file, then passed repeatedly in isolation;
  the final full suite passed. Treat as browser-timing flake unless reproducible.
