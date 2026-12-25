# CaberOS — Technical Reference

Deep reference for the current code line, including v0.2.7.
For conventions and workflow see
`../AGENTS.md`; for product framing see `PRODUCT.md`; for rationale see
`spec-v0.1.md` (D1–D40) and `plans/`. Implementation is distinct from release
publication and platform-specific verification.

---

## 1. Architecture layers

```
Clients (React dashboard · Tauri shell · external channels · future CLI)
        │  REST + SSE (bearer token or session cookie)
        ▼
FastAPI gateway (api/* routers) — transport only, no business logic of its own
        ▼
runner.py → pipeline.py → harness/loop.py
        │                    │            │
        │                    │            └── SyscallHandler protocol
        │                    │                  (approval gate · credential
        │                    │                   injection · sandbox · audit)
        │                    └── model adapter (LiteLLM; ScriptedModel in tests)
        └── session lifecycle: open → idle sweep → close (learning) → reflection
        ▼
Storage: SQLite WAL + FTS5 (Postgres optional) · filesystem workspaces ·
         Fernet-encrypted secrets
```

All entry points converge on `run_agent()` → `Pipeline.handle_inbound()` → `Harness.run()`. The transport (SSE, channel poller, scheduler) only supplies an `event_callback`.

## 2. Module map (`backend/src/agentos/`)

| Path | Role |
|---|---|
| `main.py` | FastAPI app: API routers, CORS, lifespan (startup reconcile, sweeper, scheduler, channel boot) |
| `runner.py` | `run_agent()` — DB session, model selection, harness+pipeline wiring, event emission |
| `run_manager.py` | `RunContext` registry, start/stop/get, in-memory window over durable rows |
| `rooms.py` | Room admission, membership, bounded shared context, ordinary run dispatch and invocation recovery |
| `room_files.py` | Retained shared copies, explicit input staging, preview sources and completed-room-run artifact publication |
| `pipeline.py` | Inbound pipeline: session resolution, manifest assembly, run record, attachment persistence, sweeper pokes |
| `config.py` / `config_schema.py` | Env settings (`AGENTOS_*`); Pydantic `AgentConfig`/`Limits`/`ModelConfig` |
| `agent_service.py` | Agent CRUD, version snapshots, YAML import/export |
| `versioning.py` | AgentVersion write path |
| `db.py` / `db_backends/` | Engine + `init_db()` (create_all + patches); SQLite/Postgres backend split |
| `auth.py` | Operator auth — session cookie **or** `Authorization: Bearer` (desktop), bcrypt |
| `seed.py` | First-run operator + capabilities seed |
| `defaults/` | `caber.yaml`, `agent-builder.yaml` — bundled into PyInstaller builds |
| `notifications.py` | `create_notification()` dedupe by type+entity+unread; SSE fan-out |
| `session_activity.py` | `session_activity` SSE frames; `learning` flag on sessions list |
| `reflection.py` | RSI skill-reflection pass — restricted Harness run over frozen session evidence |
| `redaction.py` | Shared read boundary for audit/timeline payloads — fails closed |
| `manifest.py` | `ExecutionManifest` assembly — pinned revisions per run |
| `previews.py` | Byte classification → bounded renderers (md/code/csv/image/pdf/office/media) |
| `runtime_installer.py` / `runtime_support.py` / `dependencies.py` | Consent-gated managed installs for optional tools/runtimes |
| `scheduler.py` | Durable schedule engine — tick, missed-run sweep, occurrence spawn |
| `secret_store.py` / `ssl_utils.py` | Fernet key custody; shared CA bundle (corporate firewalls) |
| `api/` | routers — see §5 |
| `capabilities/` | Registry, catalog metadata, effects, `builtin.py` registration, `tools/` impls |
| `capabilities/bindings.py` | Global tool-binding specs, readiness resolution, provider/model/options validation |
| `syscall/` | `mediator.py` (the boundary), `protocol.py`, per-session lock, approval/elicitation registries |
| `harness/` | `loop.py` (reason→act→observe), `context.py` (assembly + multimodal), `conversation.py` (reads + compaction budgeting), `base_prompt.py`, `litellm_adapter.py`, `scripted_model.py`, `guardrails.py` |
| `memory/` | `core.py` (MEMORY.md publication), `episodic.py` (close_session, idle scan), `auto_extract.py`, `triples.py`, `recall.py`, `history_queries.py`, `notebook.py` (legacy) |
| `skills/` | `resolution.py` (effective set), `reconcile.py` (built-in seed/retire), `service.py` (Studio ops), `usage.py` + `usage_queries.py` (activations), `importer.py` (ZIP/repo hardening), `validate.py`, `builtins.py` (`BUILTIN_SKILLS`) |
| `knowledge/` | `ingest.py`, `extractors.py`, `chunker.py` (parent/child), `tabular.py` (CSV/XLSX rows and exact queries), `retrieval.py` (FTS + RRF), `embeddings.py`, `vectors.py`, `indexing.py` (generations) |
| `speech/` | Operator STT/TTS service, operation-specific provider adapters, deterministic Markdown-to-speech rendering |
| `artifacts/` | Format handlers — docx/xlsx/pptx spec→bytes, pdf build+inspect |
| `browser/` | Managed Chrome-for-Testing runtime, CDP session control, profiles, domain leash |
| `mcp/` | `client.py` (stdio/HTTP), `registry.py`, `credentials.py`, `oauth.py` |
| `channels/` | `base.py` (Channel ABC), `registry.py`, `admission.py` (durable bounded ingress/FIFO/recovery), `decisions.py` (text HITL), `media.py` (size limits), telegram/discord/slack/zalo_oa/zalo_bot; `channel_outbound.py` (durable file snapshots + receipts) |
| `sandbox/` | `seatbelt.py` (macOS), `bwrap.py` (Linux), `docker.py`, MXC (Windows), `workspace.py` (`resolve_within`) |
| `terminal/` | Background sessions, ownership and cleanup; `resolution.py` (local backend binding), `transport.py` (`SpawnedProcess`, `TerminalTransport`, `LocalTransport`) |
| `models/` | SQLAlchemy tables — see §4 |
| `services/` | `model_ledger.py`, `observability_timeline.py`, `observability_spend.py`, `observability_filters.py`, `call_accounting.py`, `accounting_projection.py`, `cost_assessment.py`, `usage_receipts.py`, `context_capture.py` (+queries), `data_lifecycle.py`, `backups.py`, `migration.py`, `tool_status.py` |

## 3. Execution semantics

**Loop invariant** — reason → act → observe → repeat, one reasoning step at a time. Same-turn tool calls may run concurrently; separate steps never do. Parallel schedule occurrences spawn separate sessions.

**Durable runs** — status persists on every transition: `running`, `awaiting_approval`, `completed`, `failed`, `stopped`, `interrupted`. Startup reconciles orphaned `running` → `interrupted`. `get_run_status` falls back to DB after the in-memory `RunContext` window (~60s).

**Admission and early events** — resolve the session workspace before creating
the current `Run`, so it cannot count itself as unknown historical evidence.
Failed workspace admission persists a failed run and emits `run_started` to
satisfy the startup contract. The run manager buffers and replays events emitted
before `RunContext` registration, preserving terminal status for instant failures.

**Run triggers** — `chat`, `heartbeat`, `schedule`, `channel`, `reflection`, `test`.

**Session idle close** — eligibility = `last_activity_at + limits.session_idle_timeout_min` (per-agent live read; in-flight run ⇒ never idle). Sweeper sleeps until the nearest deadline (300s fallback cap); session/run/config events poke its wake event. Run start lazily closes *other* idle sessions as background tasks.

**close_session** (`memory/episodic.py`) — full-transcript `ConversationSummary` + session-scoped durable-fact extraction over terminal non-test runs, then conditional `closed` write. Provider/parse/core-conflict failure leaves the session open with originals + scratch retained. Dashboard resume reopens like a channel resume.

**Reflection (RSI)** — post-close: `snapshot_agent_local_drift` pins untracked live-dir skill edits; `reflect_session` may run one bounded pass (real `Run` row, `trigger="reflection"`) with inspect/edit authority over frozen evidence + staged agent-local edits only. Restricted runs bound *concurrency* (≤4 simultaneous mediated calls), not count — oversized tool-call batches drain through bounded slots rather than failing. Dedupes by evidence fingerprint; skipped-while-busy stays unclaimed and retries within a 7-day lookback. Never reopens the session, never rolls back learning, invisible to chat history and activation counts.

### Agent Rooms (v0.2.6 development)

`rooms.py` orchestrates normal `run_manager.start_run()` calls with
`channel="room"` and `trigger="room_mention"`; it does not own another model
loop. A participation ID binds each member to a separate execution session.
Removing/re-adding a member starts a fresh participation boundary while
preserving historical attribution. Room notes do not dispatch work.

Operator-selected recipient IDs, not agent output or arbitrary mention text,
control dispatch. A per-room admission lock validates recipients and records
pending invocations before spawning independent runs. Room tools retain normal
capability grants, workspace pins and operator approval policy.

The attributed recent timeline uses a 30-message window and 12,000-character
budget, with each operator/agent text clipped to 2,000 characters. A same-room
reply source is appended separately before the current assignment; the normal
model-input budget still applies. Per-agent session compaction remains
separate. There is no rolling archive digest, automatic
next-agent handoff, shared credential pool or merged workspace.

`RunEventPersister` checkpoints partial assistant output and projects approval
wait/resume state under the existing DB lock. Invocation recovery reads durable
Run status; lost approval/input waits are reconciled on restart. Notifications
resolve room destinations, and room cost projections preserve unknown pricing.
Sessions use ordinary idle-close learning and eligible reflection.

`room_files.py` retains immutable input/output bytes under `room-files/` beside
the database. Selected files become separately staged attachments with IDs and
hashes; publication never grants arbitrary path access. Eligible artifact
revisions from completed room runs are published idempotently, subject to
membership and storage limits. Ordinary workspace files require explicit
publication. Missing/corrupt retained bytes return 410, not a live substitute.
Include `room-files/` and `room-avatars/`, as well as the DB, in backups.

### Durable channel admission and recovery (v0.2.10)

`channels/admission.py` is the supported-work ingress seam for Telegram,
Zalo Bot and generic webhook adapters. Adapters first resolve deterministic
`chatid`/decision/notice-only cases; ordinary work is committed as a bounded
`ChannelAdmission` before media download, run start or webhook ACK. The dedup
key is `platform:channel_config_id:event_identity`; a conflict is an ACKable
duplicate, not another run. Payloads contain bounded redacted text plus remote
attachment metadata only — never media bytes.

Admission caps are enforced in one process-local critical section so concurrent
poll/webhook arrivals cannot both observe free capacity and exceed it together:
100 nonterminal messages per conversation and 1000 nonterminal admissions
globally. `run_linked` and `delivering` rows count toward both caps, so linking
a run does not free worker capacity while that worker is still active. An
existing dedup key is acknowledged as a duplicate before either cap is applied;
the uniqueness constraint still closes same-instant races. Overload is raised
before ACK/work, produces the adapter-visible refusal path and writes a
per-channel hourly deduplicated operator notification. Terminal tombstones are
kept for 72 hours for platform retries and pruned at startup plus at most once
per hour while new traffic continues; unresolved nonterminal rows are never
pruned.

One drain lane per `conversation_key` claims accepted rows in acceptance order
with a 300-second owner lease, revalidates the admission's exact owning
`ChannelConfig`, enabled state, registry ownership and current platform-verified
chat access, then materializes media inside the lane, starts the run, and commits
`run_linked` with the same owner before awaiting that run. A deleted or
replaced connection never inherits old queued work because the recorded
`channel_config_id` must still match the live config and registry object. After
a completed run, the lane commits a `delivering` transition and revalidates the
same current config/access immediately before any reply/file dispatch. That
extra state is the
crash-line: `run_linked` proves dispatch had not begun; `delivering` means it
may have begun. The in-process owner task renews an expired pre-link lease
while it is demonstrably alive; a minute maintenance pass performs that check
even while the lane is busy. If the owner is dead or absent, expired pre-link
work returns to `accepted` and an exact pre-link run match is adopted instead
of duplicated. A cancelled loser cannot settle the recovering owner's row. A
non-`completed` linked run makes the admission `failed` rather than silently
counting "nothing to deliver" as success. Selected-file snapshot failures and
failed/uncertain file parts count toward the admission outcome even when the
text part was accepted or no deliverable payload remains. Definitive delivery
rejection is `failed`; transport/receipt ambiguity is `uncertain`. Neither state
is retried automatically. Terminal failed/uncertain admissions emit redacted operator
notifications, normally in the same commit as the terminal admission state;
notification failure never rolls the state back into a retry.

Startup recovery runs before ingress resumes: `processing` rows become
`accepted`; dead-lease `run_linked` rows remain resumable because dispatch had
not begun; and `delivering` rows become `uncertain` because the platform may
already have accepted some or all of the reply. `adopt_orphaned_links()` then
exact-matches an accepted row's `(event_id, conversation_key, agent_id)` to a
durable run created in the tiny pre-link crash window. That row stays
`accepted` with the run id populated; because the drain cannot reach delivery
before the link commit, the resumed lane may finish that exact run without
replaying it or risking a duplicate resend. `resume_accepted_lanes()` restarts
lanes for accepted and not-yet-delivering linked rows after channels load,
preserving acceptance order across old linked results and newer queued work.
This is a local durability/order boundary, not exactly-once external delivery:
events the platform never delivered are outside the replay guarantee.

### Discord Gateway (v0.2.10/W3)

Discord normal-message ingress is Gateway-only. The adapter discovers
`/gateway/bot`, connects with the minimum guild-message/direct-message/
message-content intents, tracks sequence numbers, heartbeats/ACKs, READY and
resume state, resumes after server reconnects where possible, clears invalid
non-resumable sessions, and treats revoked tokens/sharding/intent close codes
as actionable fatal lifecycle errors. Discord exempts app-authored messages,
DMs with the app, app mentions and some replies from Message Content intent;
CaberOS still requests the intent because ordinary guild-channel text is in
scope. Backoff is capped and jittered; Discord 429 responses receive at most
one explicit `Retry-After`-bounded retry because the request was definitely
rejected. Legacy webhook/interactions configs are
not silently reported connected: they show an unsupported migration error,
and the generic webhook endpoint rejects Discord before body parsing or
message handling. Client-initiated Gateway reconnects close with Discord's
resumable 4000 code; intentional shutdown and non-resumable invalid sessions
keep normal closure. Admission authority is rechecked after any awaited
platform thread-parent verification before queued work or delivery continues.
Decision resolution and pending-decision prompts use the same fresh
config/registry snapshot discipline: they reload current ownership, enabled
state and access after platform verification and again before resolving or
sending.

Real `op=0/t=MESSAGE_CREATE` dispatches are the supported input shape. The
adapter drops own/bot/webhook-authored messages, non-default/non-user-reply
message types, edits/deletes and other events before access checks. Restricted
thread access is fail-closed and uses the immutable parent returned by
`GET /channels/{thread_id}`; a claimed parent in event data is never trusted.
That same verifier is used at ingress, decision resolution and admission
revalidation before deferred CDN download or dispatch. Discord conversation
identity remains platform + connection + guild/DM scope + actual channel or
thread id, so threads are isolated without moving legacy Telegram/Zalo keys.
Outbound text/file payloads suppress all mention parsing, preserve the source
message reference on the first part and post files to the actual thread/channel
destination. HTTP 4xx send failures are definitive failed parts; network or
ambiguous transport failures remain uncertain.

### Slack Socket Mode (v0.2.10/W4)

Slack normal-message ingress is Socket Mode only — no public callback URL.
The adapter holds two credentials: the bot token (`xoxb-…`) for the Web API
and the app-level token (`xapp-…`, `connections:write`) for socket
management; both are Fernet-encrypted in `ChannelConfig` and redacted
everywhere. `handshake()` verifies identity through `auth.test` and the
listener owner key is `team_id:bot_id`, so two configs on the same
workspace+app install collide instead of double-consuming events.

Each connection calls `apps.connections.open` for a fresh single-use WSS
URL (never logged), expects Slack's `hello` frame, and treats `disconnect`
frames and socket close/errors as reconnect signals with capped jittered
backoff. `apps.connections.open` auth-class failures (`invalid_auth`,
`token_revoked`, `account_inactive`, `not_allowed_token_type`,
`missing_scope`, HTTP 401/403) are fatal lifecycle errors; everything else
reconnects. Inbound envelopes flow through a bounded queue (1,000) into a
single serialized ingress worker: normalization, decision interception,
allow-list verification and `admit_and_drain` all complete **before** the
`{"envelope_id": …}` ACK is sent — Slack retries unacked envelopes and
admission dedup makes the retry safe, while a processing exception leaves
the envelope unacked rather than silently dropping it. Unsupported envelope
types (`interactive`, `slash_commands`, unknown) are ACKed without work.

Supported events: `app_mention` in channels/DMs and `message` events for
one-to-one DMs (`message.im`) plus replies inside already-admitted channel
threads (`message.channels`/`message.groups` with a matching
`(channel, thread_ts)` pair remembered from an admitted mention, bounded
FIFO 1,024). A root mention opens a thread-scoped conversation —
`conversation_key` gains the thread id and `reply_address.thread_id` carries
the Slack `thread_ts`; a second root mention stays isolated. DM conversations
stay channel-scoped while `thread_id` still routes replies into DM threads.
Group DMs (`mpim`), Slack Connect, bot/edit/delete/system subtypes and the
bot's own messages drop before access checks; the app's own `<@UID>` mention
is stripped from inbound text. Slack has no verified-parent lookup need —
thread replies carry the channel id, so the base exact-match allow-list
check covers them.

Deferred media: `files[]` entries stage as `Attachment.remote` refs (hosted
mode only; external/snippet/post modes produce a visible skip notice).
`materialize_attachments` downloads bounded bytes from `*.slack.com` hosts
with the bot token, re-verifying every redirect hop so Authorization never
reaches a foreign host. Outbound text goes through `chat.postMessage` with
`thread_ts` on every chunk; Markdown converts to mrkdwn (escape `& < >`,
`**bold**`→`*bold*`, `[t](u)`→`<u|t>`, ATX headers→bold). Files use the
external-upload flow — `files.getUploadURLExternal` → raw byte POST to the
presigned Slack URL → `files.completeUploadExternal` with `channel_id` +
`thread_ts` (+ `initial_comment` caption) — never the retired `files.upload`.
Receipts track `slack_file_id` per part; definitive Slack rejections are
`failed`, transport ambiguity at the completion stage is `uncertain`.

### Channel decision replies (v0.2.8)

`channels/decisions.py` intercepts inbound text on every adapter path
(Telegram/Zalo-Bot poll loops, `api/channels.py` webhook receiver,
Discord Gateway and Slack Socket Mode envelope processing) before
model dispatch: `approve|reject|answer <ref>` commands resolve pending
`ApprovalRequest`/`ElicitationRequest` rows through the same
`resolve_approval`/`resolve_elicitation` pending-only updates, waiter
registries and `retry_locked_transaction` as the dashboard API — first valid
response wins across surfaces. Authority follows the channel's inbound
access policy: an open channel decides for anyone who can message the bot,
a restricted channel only for allow-listed chats or platform-verified covered
threads. Channel approvals pass `remember=False` so they cannot
mint session grants. Refs are the first 8 chars of the request id.
`maybe_reply_chat_id` answers `chatid`/`myid` before the allow-list check —
it only echoes the sender's own ID, so unlisted chats can self-discover the
ID to paste into settings. `notify_pending_decision` mirrors a pending
prompt into the run's channel chat when that session's chat may decide;
delivery failures are logged, never raised.

v0.2.10/W2.6 scopes deterministic decisions to the owning conversation.
Production adapters pass the normalized `conversation_key` and reply address
into the resolver; a keyed run must match that key exactly, and thread IDs
are exact whenever either side carries one, so a root/cross-thread message
cannot resolve a thread prompt. Direct legacy service callers that omit all
scope metadata retain the old agent-wide reference behavior; scoped calls may
fall back only to the legacy same-platform/same-chat route for pre-D03 rows,
including when only reply-address metadata is present.
The resolver reloads the current channel row at execution time and rejects
disabled or no-longer-allowed chats rather than trusting stale admission
state; after any awaited platform thread lookup it takes a fresh config +
registry snapshot before resolving, and `notify_pending_decision` repeats that
check before sending the prompt. When the adapter supplies a verified
`actor_id`, decision audit fields
record that platform actor; older paths retain the chat fallback. Creating a
new Discord or Slack channel requires the `allowed_chat_ids` field to be
explicitly present (`null` = open, list = restricted) so group decision
authority is a deliberate setup choice.

## 4. Data model (`models/`)

Tables, grouped:

- **Identity/config:** `Agent`/`AgentVersion` (config snapshot rows), `Provider` (Fernet key), `ModelCatalogOffering` (models.dev snapshot + refresh state; `revision` is a change marker — `ModelCatalogRevision` is legacy/unused)
- **Execution:** `Session` (status, last_activity_at, pins), `Run` (status, trigger, cost/tokens), `ExecutionManifest` (pinned skill revisions, schedule/plan refs), `TerminalSession` records, `SubAgent` records. `ScheduleOccurrence` and the manifest correlate a run back to its schedule
- **Mediation:** `AuditRecord` (every syscall: allow/deny, redacted args, latency, `call_id`/`sub_agent_id` correlation), `ApprovalRequest` (decisions + remembered scopes), `ElicitationRequest`
- **Observability:** `ModelCall` (unified ledger: chat/embedding/probe/extract/title; thinking reported-only), `ModelRequestCapture` (redacted bodies, retention-governed)
- **Memory:** `MemoryTriple`, `ConversationSummary` (immutable), `CoreRevision` (MEMORY.md evidence/pins)
- **Skills:** `Skill`, `SkillRevision`, `SkillAssignment`, `SkillActivation` (activations), `SkillReflection` (pass records + fingerprints)
- **Knowledge:** `Document`, `DocumentChunk`, `DocumentSheet`, `DocumentRow`, `EmbeddingResource`, `RetrievalProfile`, `IndexGeneration` (one `active`), `ChunkEmbedding`
- **Artifacts:** `Artifact`, `ArtifactRevision`
- **Rooms:** `Room` (name, description, avatar, archive state), `RoomMember`,
  `RoomMessage`, `RoomInvocation` (normal run/session linkage), `RoomFile`
  (retained bytes and provenance), `RoomMessageFile` (timeline/assignment links)
- **Tool configuration and speech:** `ToolBinding`, `SpeechAudioCache`; dedicated search/speech services reuse encrypted `Provider` storage
- **Scheduling:** `Schedule`, `ScheduleRevision`, `ScheduleOccurrence` (`retry_of` chains, `next_fire_at` truth)
- **Comms/ops:** `ChannelConfig`, `ChannelAdmission` (dedupe/state/lease/payload tombstone), `ChannelOutboundFile`, `Notification` (deterministic event-id dedupe), `Operator`/`OperatorSession`, `BrowserProfile`, `WebSource` (references), `Contact`

## 5. API surface

Routers under `/api` (route counts in `api/*.py`):

`auth` · `providers` (CRUD, model discovery, 1-token validation) · `agents` · `agent_files` (MEMORY.md, workspace, memory mgmt, previews) · `chat` (message, SSE events, run control) · `approvals` · `elicitation` · `knowledge` (documents, sources, index generations, embed spend) · `skills` (scoped views, effective, validate, publish/promote, drafts, import) · `scheduler` (heartbeat facade — legacy shape) · `schedules` (CRUD, pause/resume, run-now, occurrences) · `mcp` (servers, credentials, OAuth, catalog, bindings) · `notifications` · `channels` (CRUD, webhooks, test, `GET /api/channels/stream` lifecycle SSE) · `observability` (runs, timeline, audit, spend, health) · `settings` · `data` (lifecycle/backup) · `browser` (profiles/settings) · `dependencies` (optional tools/runtimes)

Notable reads: `GET /api/home` → aggregated Today payload (agents + live-run state, needs-you items, recent activity); `GET /api/runs/{id}` → projected `timeline`; `GET /api/spend?scope=platform` → ledger totals (`priced_calls`/`unpriced_calls`/`thinking_reported_calls`); `GET /api/stats` and `GET /api/spend` (both scopes) report cost/tokens from the `model_calls` ledger — `Run.cost` only covers a run's reasoning loop and is never summed into totals; per-run cost on `/api/runs` and `/api/runs/{id}` is the ledger sum for that run's own calls (session-lifecycle operations excluded, `Run.cost` fallback for pre-ledger runs); `GET /api/runs/lifecycle-spend` → the session-close/learning spend that anchors to a session's latest run rather than any single run, so Traces rows + this bucket reconcile to ledger totals; `GET /api/model-calls/{id}/context` → re-projected capture.

Room routes under `/api/rooms` require operator authentication: list/create,
get/update, archive, member changes, paged messages, invocation retry, avatar
PUT/GET/DELETE and shared-file upload/publication/preview/download/export.
Run stop, event streams, approval and elicitation use existing gateway APIs.

Runtime endpoints: `GET /api/dependencies` + `POST /api/dependencies/recheck` probe Node.js, uv, Git, and Chromium — Ollama is a convenience link, not a probe. Sandbox health is a separate surface under `GET /api/health`; the managed browser runtime has its own settings API under `api/browser`.

v0.2.1 also adds operator speech endpoints (`api/speech.py`), home-confined
directory browsing and native picking (`api/fs.py`), tool bindings under
settings, and persisted chunk/row inspection under knowledge. See route
definitions for request schemas; these APIs do not widen agent capability grants.

Auth (`/api/auth`): `login`, `logout`, `me`, `change-password`, `setup-credentials`. Session cookie or bearer. Webhook endpoints verify per-channel signatures (Zalo OA raw-body SHA-256 MAC / secret-token headers).

**First-run lifecycle:** after login, `setup-credentials` lets the operator store credentials inline or skip; onboarding's credential step drops once setup completes, and its runtime checks report real Node.js/uv/Git/Chromium/sandbox status. Afterwards, Settings → General → Sign-in manages credentials, and the Product tour/hints surfaces live under their own General settings.

Thinking note: token usage is not reasoning text — the adapter reports `reasoning_content`/delta reasoning for chat only when the provider actually returns content; a Responses `summary:auto` flag is used only when enabled. There is no fabricated historic thinking; captures allowlist omits `extra_body`, so an omitted count does not prove the exact effective request.

## 6. Syscall boundary (`syscall/`)

Every capability call → `SyscallHandler` (`mediator.py`): resolve caller → permission check (grant model + remembered approvals: exact → same-verb → pattern → capability) → approval gate (`ApprovalRequest` row + `asyncio.Event`) → credential injection → execute (sandbox/workspace scoped) → audit record. Elicitation pauses via the same event-registry pattern. Per-session `asyncio` lock serializes reasoning steps; concurrent same-step tool calls are permitted.

`capabilities/effects.py` declares per-tool effects (egress, filesystem, approval-required); `catalog.py` + `capabilities_search`/`capabilities_load` implement progressive schema disclosure — loaded ≠ permitted.

## 7. Context assembly (`harness/`)

At run admission: platform instructions → versioned identity (soul/persona/task) → whole curated `MEMORY.md` → capability/skill/runtime guidance → relevant durable entries → coherent uncovered conversation + active compaction summary; enabled schemas are attached separately. The notebook refreshes between runs, including reopened sessions, and stays frozen during a run. Each execution manifest retains its notebook revision and independent config version. `Session.core_revision_id` tracks the last admitted run for maintenance accounting.

Automatic entry recall is agent + contact scoped and excludes scratch/revoked entries. It searches the current message (last 1200 characters) plus up to two recent user turns (400 characters each), falling back to 800 characters of compaction summary when no user turns remain. At most five matching entries / 600 key+value characters are injected as evidence, not instructions; no matches means no section. KG and past-session summaries stay tool-on-demand through memory tools / unified `search_history`.

`memory/core.py` publishes notebook-only MEMORY.md with a `core_max_tokens` ceiling (32k default), optimistic hash checks, atomic writes and revision history. Legacy managed identity wrappers are validated against configuration history, archived verbatim, and stripped on the next run. Configured identity is budgeted in the full model input, not the notebook ceiling. Close-time extraction evaluates two outputs: broadly useful confirmed user knowledge updates MEMORY.md; context-dependent knowledge becomes durable MemoryEntries. Pure episodes stay in summary/history. This flow applies across channels, including rooms. Full-input budgeting precedes each turn; mid-run overflow force-compacts once then fails honestly.

**Learning receipts + memory views (v0.2.8, D05).** `close_session` persists a JSON receipt on `Session.learning_receipt` — `{status: completed|failed, saved, core_updated, clarifications, rejected}` or `{status: failed, stage}` on error (session stays open for retry; empty transcripts get `{completed, saved:0, empty:true}`). `NULL` on closed legacy sessions = not recorded. `GET /api/chat/{agent}/sessions/{id}/learning` projects this into `learning_state` (`pending_close`/`still_learning`/`completed`/`no_changes`/`failed`/`not_recorded`), the close summary, per-session contributions (MemoryEntries whose `source_refs` intersect the session's user-message ids — traced via `Message → Run.session_id`, capped 20 cited sessions each), and the session's `ModelCall` receipts (`session_summary` / `memory_extract`). `GET /api/agents/{id}/memory/entries` supports `status` (active/revoked/all), `contact_id`, `limit`/`offset` (cap 200); entries carry `revision`, `corrected_by`/`corrected_at`, `run_id`, and `cited_session_ids`. `PATCH .../entries/{id}` corrects `value` under `expected_revision` optimistic concurrency (409 `revision_conflict` returns `current_revision`), bumps revision, stamps the operator, and clears `source_refs` (the corrected value no longer derives from extraction evidence). `POST .../entries/{id}/undo` revoke is idempotent — repeat calls return the original `revoked_at`.

## 8. Knowledge Vault pipeline

`ingest` → `extractors` (structured blocks per format) → `chunker` (parent/child per block type) → `indexing` (blue-green generations; `reconcile_stale_builds` at startup) → `retrieval` (FTS5 always; hybrid adds embeddings + RRF + bounded parent expansion) → citations + retrieval trace. Embedding egress: remote providers require audited opt-in; locality test = local provider type or loopback/`*.local` base_url. Ledger records every embed call (operation, tokens, cost, latency).

CSV/XLSX additionally persist `DocumentSheet`/`DocumentRow` records. Discovery
text is not an exact-query substitute: mediated `doc_query_rows` receives DB,
agent, and run context and computes count/aggregates over the entire filtered
set; cursors limit returned items only. Canonical finite CSV numbers are typed;
IDs such as `007` and non-finite numeric-looking text such as `1e309` remain
strings. Formulas are never executed. Legacy `.xls` is unsupported.

Parse limits: 32 sheets, 50,000 data rows per sheet, 200 columns, 2,000 characters
per cell (with truncation warning), and 256 MiB XLSX decompressed content.
Row-query pages contain at most 200 rows. The chunk-inspection API pages actual
persisted parent/child corpus records, not reconstructed prompts or historical
chunk snapshots per embedding generation.

## 9. Scheduler engine

Tick: drain due queued occurrences → fire due schedules → commit → spawn run tasks (never inside the tick transaction). `next_fire_at` persisted; recovery = DB read + missed-run sweep (`skip`/`run_once`/`catch_up≤25`). IANA tz stored separately; DST: nonexistent → first valid instant, ambiguous → once. Occurrence pins `schedule_revision_id`; edits write hash-gated revisions. Heartbeat = managed schedule row; facade endpoints preserved; managed rows reject edit/delete (400).

Agents manage the same engine conversationally through the `schedule_*` tools (`capabilities/tools/schedule.py`): `schedule_propose` normalizes + validates a create/update into a proposal (config, fire-time preview, readiness, `revision_unverified` when the model omits `expected_revision`) without mutating; `schedule_create`/`schedule_update` are approval-gated and re-check proposal freshness against the current revision at apply time. The `schedule-management` built-in skill documents the propose → confirm flow.

Result delivery (v0.2.8, extended in v0.2.10/W2.7): a revision config may pin `result_destination` `{channel_config_id, chat_id, reply_address?}`. `chat_id` remains the platform-native chat/channel ID; optional thread/reply routing stays in bounded `reply_address` metadata rather than a composite conversation key. The destination is validated at write time to an enabled same-agent ChannelConfig whose access policy explicitly permits the target and is re-validated at dispatch time (a chat delisted after scheduling fails delivery, never sends). Slack schedule delivery requires an allow-listed target even when inbound access is open. Existing destinations without `reply_address` remain channel-level. After a completed occurrence persists, `_deliver_result` claims the occurrence atomically (`delivery_status` NULL → `sending`; explicit `redeliver` may claim any settled state but never an in-flight `sending`), sends the run's last assistant message in full through `get_channel(platform, agent_id).deliver()` — adapters chunk per their own output constraints — and records `delivery_status` (`sent`/`failed`/`uncertain`) + `delivery_error` on the occurrence. Selected-file snapshot failures count toward the outcome: a text-only success with unloadable files records `failed`, keeping Resend visible. A crash or cancellation mid-send leaves `sending`, which startup reconciliation settles to `uncertain` (never auto-resent); `POST /api/schedules/occurrences/{id}/redeliver` retries delivery only. Test runs never deliver.

Channel media (v0.2.8): inbound media is two-phase — `receive()` returns `InboundMessage` with attachment metadata only, `materialize_attachments()` downloads after the chat allow-list check; unsupported media yields a visible `notice` reply, and media captions never trigger `chatid`/decision commands. Outbound files flow through the opt-in `channel_send_file` capability: it snapshots bytes + sha256 into `data/channel-outbound/`, records a `ChannelOutboundFile` row bound to run/session/destination, and `deliver_run_reply` attaches files to the originating chat's `OutboundMessage`. Interactive file rows prefer the owning run's reply address over newer session provenance; schedule file rows use the pinned destination's explicit reply address. `result_destination.file_policy: "selected"` opts a schedule revision into file delivery; absent keeps text-only. Per-part outcomes persist as JSON on `schedule_occurrences.delivery_receipt`; resends reuse snapshot bytes. `GET /api/channels/{id}/chats` returns picker candidates with native `chat_id` plus separate thread/reply metadata, never composite adapter IDs.

Channel lifecycle (v0.2.10): `ChannelBase._set_lifecycle` broadcasts every state transition through `channel_activity.py`'s in-process pub/sub; `GET /api/channels/stream` emits a `hello` frame then `channel_lifecycle` events so the Channels page updates live without polling (single-process only — multi-worker deployments would need a broker). The "Available to connect" panel lists every platform adapter regardless of existing connections, so multiple configs per platform are allowed.

## 10. Browser subsystem

Chrome-for-Testing runtime — managed install gated on explicit consent. CDP browser per conversation session, owned by its agent; sessionless calls remain run-scoped. Headless default, visible mode for takeover. Stop preserves conversation browsers, while sessionless run cancellation closes its browser. Explicit browser close, successful conversation close, and gateway shutdown release browsers; idle headless browsers expire after `browser_idle_timeout_seconds` (default 8h; `AGENTOS_BROWSER_IDLE_TIMEOUT_SECONDS`, persisted `app-settings.json`, or `PUT /api/settings/browser-idle-timeout`). To continue a page across runs, use `browser_observe` then `browser_act`; `browser_open` navigates the shared tab and can reset page state. Registry allocation/profile locks and per-browser operation locks serialize competing calls. Domain leash bounds navigation; persistent profiles opt-in and domain-scoped (`BrowserProfile` rows). `browser_open` persists the landed URL (redirects resolved); `browser_act` persists URL transitions (clicks, submits, SPA navigations); blocked navigations persist nothing.

Tab management stays on the existing capability surface. `browser_observe`
returns tab IDs, URLs, titles, and the agent-selected active tab;
`tabs_only=true` skips page inspection. `browser_act` adds `new_tab` (URL in
`value`), `switch_tab`, and `close_tab` (tab ID in `target`). Closing the active
tab selects another remaining tab; closing the last requires `browser_close`.
`browser_open` still navigates the active tab. Target sessions share the browser's
profile and conversation lifetime. CDP auto-attachment pauses new page targets
until their profile domain interception is installed; responses use the
originating target session. The agent explicitly selects site-opened tabs.
Element refs are scoped to their tab, so a stale ref from a different tab cannot
act on a coincidentally matching DOM node.

## 11. References vs evidence

`WebSource` rows = URLs the agent **visited** (web_fetch / browser_open landed / browser_act transitions). `web_search` results are trace-only — inspectable in the tool-call record, never citable references. Base prompt instructs: open a page before citing it.

### Outbound network policy (v0.2.1 worktree)

`netpolicy.py` is the destination classifier for agent-driven HTTP: global
unicast allowed; loopback/RFC1918/ULA only via the operator's exact-host
allowlist (`web_private_allowlist`, Settings → "Private-network access" or
`AGENTOS_WEB_PRIVATE_ALLOWLIST`); link-local/CGNAT/multicast/reserved/cloud
metadata never admitted. `policy_fetch` resolves once, requires every DNS
answer to be permitted, dials the validated IP with original Host/SNI, and
re-validates at each redirect hop (≤5, 5 MB body cap, `trust_env=False`).
`web_fetch` enforces it fully; browser `navigate` applies the same URL+host
check before `Page.navigate` (subresources/rebinding residual documented in
the W7 review record). MCP HTTP applies destination policy through its
transport: explicit local origins authorize that origin, while other private
hosts require the allowlist; metadata/link-local destinations stay blocked.
Self-hosted Firecrawl keeps its own `allow_private_network` consent and shares
the classifier.

### Search service configuration (v0.2.1 worktree)

Settings -> Tools -> Web Search configures DDGS (free default), Tavily, Exa,
Brave Search, Firecrawl Cloud, or Firecrawl self-hosted. Service connections
reuse `Provider` rows and Fernet key custody; there is no separate connection
table. `search.web` binds a Provider ID without a model. Old DDGS options still
resolve with their saved engine order, region, and SafeSearch. Changing backend
never implicitly selects another paid service. Self-hosted Firecrawl requires
an explicit server URL and `allow_private_network` consent for LAN/loopback
destinations, validated and pinned at connect time.

`GET /api/providers` defaults to model connections; `scope=search` exposes search
connections to Tools and `scope=all` exposes both. Scope derives from service
type. Search connections cannot enter model discovery, catalog mapping, model
validation, or model dispatch. Blank/omitted key updates preserve the key;
`remove_api_key=true` explicitly removes it. Reads return `has_key`, never keys.

Opening Tools and saving are local-only. `POST /api/providers/{id}/test-search`
requires explicit consent and sends one synthetic query (potentially billable).
Agent searches still pass grants/approval/audit mediation. Binding/provider
identity is snapshotted before approval and checked again before dispatch.
Tavily uses a fixed HTTPS destination, no redirects or automatic retries,
bounded requests/responses, and no provider-generated answers or URL visits.
Tool results carry request/credit receipts; unavailable prices stay unknown.
They do not create model-call ledger rows or enter model-token spend totals.
Exa, Brave Search, and Firecrawl adapters are implemented; the existing backend
fixture suite covers Tavily, Exa, Brave Search, and Firecrawl. Live-provider
verification for every service, probe rate limiting, and service-usage
accounting remain separate follow-ups.

### Global Tools, speech, and media

`ToolBinding` selects an implementation, not agent authority. Settings validates
provider/service type, model and allowlisted options with optimistic revision
checks. Secrets remain in the encrypted provider store. Readiness determines
whether a configured operation is usable; saving does not test a paid service.
`image_generate`/`image_edit` remain mediated egress capabilities and record
provider attempts in `model_calls`; validated bytes are contained before staging
under `artifacts/`. Direct OpenRouter image transport supports its image API.

STT/TTS instead enter through authenticated operator endpoints. Adapters register
per operation for OpenAI/Groq, OpenRouter, ElevenLabs, and Gemini. Dictation is
batch input to an editable draft, never an automatic send. Read Aloud uses
`speech/renderer.py`; display/copy preserve the original Markdown. `SpeechAudioCache`
keys include rendered text, renderer version, and the frozen binding snapshot.
Frontend request-generation guards prevent stale synthesis from starting playback.
Available speech usage units are recorded without invented dollar estimates.

### Workspace and artifact provenance

`WorkspaceManager` resolves managed or explicitly selected external roots.
Session pins and run `workspace_path` receipts preserve location, not file
snapshots. For an unpinned legacy session, every historical run must prove the
same canonical root; unknown or conflicting evidence refuses admission. Only
sessions with no historical runs may use today's default.

Artifacts record their workspace root. Legacy ownership can be established via
`ArtifactRevision.source_run_id` → `Run.workspace_path` → session pin. Live bytes
require a proven root; managed revision bytes remain readable independently.
Unresolved path previews expose tracking state, and unresolved live artifact-ID
previews return 409. The web folder browser separately confines directory
listing to canonical home using `realpath` and `relative_to` before listing.

### Local terminal binding

`exec.terminal` selects Auto or an explicit supported local backend. Auto remains
OS-native; unavailable explicit choices refuse rather than falling back.
Strict-mode background sessions retain their admitted backend and binding
revision. `SpawnedProcess`/`TerminalTransport` isolate process spawning;
`LocalTransport` preserves local execution. SSH/Daytona/Modal drivers, workspace
transfer, and remote compute lifecycle remain deferred.

## 12. Sandbox matrix

Background terminals retain their admitted backend and a controller-owned launch
identity. Docker uses create-then-attach, with the planned identity committed
before activation, rather than treating a `docker run` CLI PID as the container.
Close, run cancellation, natural CLI exit, and gateway shutdown invoke backend
cleanup. Removal requires the exact generated resource name and matching CaberOS
ownership label. SQLite/Postgres patches retain `backend_kind`/`resource_id`;
startup retries known external resources. Failed cleanup reports `orphaned` and
remains retryable; a disconnected daemon or failed inspect is not proof of
termination. Legacy local `interrupted` records do not prove descendant cleanup.
This lifecycle slice has static checks only so far; isolated runtime, migration,
and daemon-failure tests are still required.

Docker command plans also request a non-root host-mapped UID/GID (65534 when the
controller runs as root), dropped capabilities, no-new-privileges, a read-only
image, 64 PIDs, one CPU, 256 MiB memory/no extra swap, 256 file descriptors,
64 MiB per-file limits, and a 32 MiB private noexec `/tmp`. These are requested
limits, not yet verified daemon guarantees; aggregate workspace disk quota,
background lifetime bounds, and equivalent native backend limits remain open.

Generic `policy_fetch` applies one total deadline across DNS/redirects/streaming,
clears cookies between hops, and accepts only public content request headers.
It requests identity encoding and rejects encoded responses before decoding,
rather than claiming the decoded body cap prevents decompression bombs.
Wildcard/oversized/empty private-host grants now fail validation instead of
being silently rewritten or dropped. These grants are still host-wide.

Cached MCP OAuth metadata is rechecked against the configured resource, selected
issuer, and SDK client-credential binding before refresh. Initialization remains
incomplete after a failed check, and errors do not echo metadata or credentials.
The MCP HTTP adapter now applies shared destination policy below the SDK:
logical URLs remain intact for OAuth/cookies while connections dial checked IPs
with the original Host and TLS SNI. Discovery, registration, exchange, refresh,
and redirects use the same transport. Its pool disables keep-alive and ambient
proxy environment use. The owning MCP session closes the supplied HTTP client;
the SDK deliberately does not close caller-supplied clients.

Literal local/localhost server configuration authorizes that exact origin.
Other private hostnames require the existing private-host allowlist. A public
server name does not implicitly gain private access through DNS rebinding.
Metadata/link-local/reserved destinations stay blocked even for configured
local services. This tightens previously unrestricted MCP HTTP behavior;
isolated transport/SDK regression execution is still pending. Local MCP process
isolation is not established. CaberOS's OAuth flow logs server IDs rather than
authorization or initial-request URLs.

Seatbelt (macOS) uses layered denies: broad runtime read/exec, then
deny file-read on private trees (/Users, per-user temp/caches, launchd
sockets) and deny file-write outside the workspace and /dev/null —
subpath-only grants abort processes in dyld, verified live on macOS.

`sandbox/process.py` owns sync completion, deadline, cancellation cleanup
requests, output decoding, and bounded retention. Its `drain_output` is also
used by background terminal spooling. Both retain at most 4 MiB per stream and
continue draining beyond the cap or after spool-write failure. Sync results
report `truncated` when output was lost. Background finalization waits up to
one second for buffered output before cancelling pumps and flagging truncation.
OS adapters retain launch/env decisions and backend-specific cleanup; existing
strict/open settings and syscall authorization are unchanged. This is not a
CPU/RAM limit or proof of escaped-descendant cleanup.

Address classification explicitly denies reserved/site-local IPv6 and
unsupported NAT64, Teredo, and 6to4 ranges rather than assuming `is_global`
means ordinarily routable. This also applies to self-hosted search through the
shared classifier. IPv4-mapped addresses are still classified by their IPv4
destination; explicit loopback grants remain supported.

| Platform | Backend | Notes |
|---|---|---|
| macOS | `seatbelt` (sandbox-exec) | Tier 1 |
| Linux | `bwrap` | needs `SYS_ADMIN` in containers |
| Windows | MXC (bundled `wxc-exec.exe`) | one-time consent setup |
| Future explicit opt-in | Docker prototype | Not auto-selected; setup is deferred |
| Docker deploy | Native Linux `bwrap` if available | No nested Docker fallback |

OS-native execution is the default. Native unavailability or command failure
is reported directly, without selecting Docker, another backend, or open mode.
Existing per-agent strict/open settings are unchanged. Installing or starting
Docker does not enable a terminal fallback.

`workspace.py::resolve_within` = canonical containment check (realpath + prefix). All file ops route through it.

## 13. Frontend map (`frontend/src/`)

Pages: `Today` (`/` — needs-you approvals/elicitations, recent activity, ask-an-agent), `AgentList` (`/agents`), `Conversation`, `Rooms` (`/rooms`, `/rooms/:roomId`), `Skills`, `KnowledgeVault`, `Scheduler`, `Mcps`, `Channels`, `Observability`, `Traces`, `Notifications`, `ProvidersSettings`, `Login`.

`pages/rooms/` owns room view state, mentions, stream projection, shared-file
controls, avatars and the name/description/avatar editor. State is per-room and
per-tab; initial history hydration publishes its cursor only after the winning
request finishes. Direct chat and rooms reuse `useDictation` and
`JumpToLatestButton`; preview adapters reuse the existing renderers.

Key libs: `api.ts` (single fetch layer), `notificationStore.ts` (+`notificationPrefs`, `notifAdapters`, `notificationLinks`), `sessionActivity.ts`, `focusRegistry.ts`, `crossTab.ts`, `theme.tsx`, `confirm*`, `attachmentUtils.ts`, `traceFormat.ts`, `desktopFileDrop.ts`, `openUrl.ts`, `sidebarState.ts`.

Components: `DashboardSidebar`, `ChatSidebar`, `ChatInputBar`, `PageHeader`, `NotificationCenter`/`Toasts`, `RunTimeline`, `TraceInspector`/`TraceWaterfall`, `PreviewPanel` + `previews/` renderers, `SettingsOverlay`, `CreateAgentModal`, `ModelPicker`/`ModelSelect`/`ModelCatalog`, `guidance/` (`GuidanceHost`, `PageIntro`, `TourSpotlight`, `tourStops`) + `onboarding/` (first-run shell + steps), `OptionalToolsAndRuntimes`, `RuntimeInstallDialog`, `UpdateChecker`, `ToolCallBlock`, `ThinkingBlock`, `Markdown`, `DiffBlock`, `ui/` primitives.

No global navigation transition layer — onboarding and tour transitions respect reduced-motion preferences.

## 14. Build, packaging, release

- Dev: `./scripts/dev.sh` (backend :8081 + Vite :5173 proxying `/api`). The backend runs with `AGENTOS_RELOAD=false` — restart it after Python edits; file mtimes are not proof a server is stale.
- Desktop: PyInstaller gateway (`scripts/build-gateway.*`) bundled into Tauri; gateway supervisor `frontend/src-tauri/src/gateway.rs` on `127.0.0.1:51718`
- Docker: `docker-compose.yml` — nginx frontend → `:8080`, named volume `caberos-data`
- Release: `scripts/release.sh X.Y.Z` two-phase (release PR → tag `v*.*.*` → `release.yml` builds dmg/NSIS + deploys website)
- Tests: `uv run pytest -q` · `npm run test`/`lint`/`build` · ruff check + format gate
