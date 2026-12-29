# CaberOS — Agent Context

## What is this project?

CaberOS is an open-source, local-first AI Agent Operating System. It hosts personal agents on the operator's machine, gives them a workspace, connects them to services (chat, external channels, MCP servers, the web, a managed browser), and mediates every capability call through a single syscall boundary that checks permissions, requests approvals, and writes audit records.

**Language:** Python 3.12 (backend), React 19 + TypeScript + Vite (frontend)
**Package manager:** uv (backend), npm (frontend)
**Repo structure:** Monorepo — `/backend`, `/frontend`, `/website`, `/docs`, `/skills`, `/sandbox`, `/scripts`, `/design-system`
**Desktop shell:** Tauri 2 (Rust) — `frontend/src-tauri/`
**Container:** Docker + docker-compose — `backend/Dockerfile`, `frontend/Dockerfile`, `docker-compose.yml`
**Current line:** v0.2.9 "Hotfix" is released (tag `v0.2.9`, 2026-12-14): update notifications deep-link to Settings > About, updater popup dismissal no longer hides download/install/restart states, manual `/compact` forwards Responses-API routing, and headless browser idle timeout is configurable via Settings/env (default 8h). See `CHANGELOG.md`.
**Next planned:** v0.2.10 "Agent Builder, Connected Conversations & Computer Use" (working title): reviewed mediated agent creation, Discord Gateway, Slack Socket Mode, updater UX, bounded session-close retries, image/media-inclusive run budgets, workspace drag-to-chat and accessibility-first computer-use tools plus a governed skill. All W0-W8 tasks and acceptance checks are planned, not implemented or verified; see `docs/plans/v0.2.10-release-plan.md` and `docs/plans/v0.2.10/`. Desktop platform support requires an explicit W0 decision. No new autonomy modes; video/meeting analysis, workflows and remote execution remain deferred.
**Previous release:** v0.2.8 "Reliable Everyday Automation" (2026-12-11): scheduled-result delivery, channel media both ways (Telegram/Discord/Zalo Bot/Zalo OA), text-based HITL decisions on text channels, memory visibility, and ledger-reconciled spend/trace accounting. Discord inbound is webhook/interaction-only — regular chat needs a gateway WebSocket that is not implemented. See `docs/plans/v0.2.8/` for specs and `test_result/` for evidence.
See `docs/plans/v0.2.2-release-plan.md` and `docs/plans/v0.2.2/README.md`.
PPTX/DOCX/XLSX creation/editing, HTML presentations, revision-bound rendering,
and visual quality are planned requirements, not shipped capabilities. PPTX
preview may be static while native effects remain in the exported file; HTML
playback must be isolated. Formula authoring is included; in-app calculation is
a separate decision. LibreOffice is excluded: uploaded/generated Office files
keep best-effort content previews with visible limitation alerts; no full Office
layout engine is required. See `docs/plans/v0.2.2/preview-contract.md`.
HTML capture/runtime policy still needs explicit decisions; a Canva-like editor
and agent-authored apps remain future scope.

W2 implementation scope: `.deck.json` is the canonical presentation source.
Editing is agent-driven through targeted operations and base-revision checks;
history and restore-as-new-revision remain. The manual slide editor and separate
proposal-review/approval pipeline are removed/deferred, not current W2 gates.

## Where things are

- `docs/spec-v0.1.md` — the v0.1 specification, 40 decisions (D1–D40).
- `docs/plans/` — v0.1 plans (00–15); `docs/plans/v0.2/` — v0.2 workstream specs (00–15) with `test_plan/` and `test_result/` records.
- `docs/plans/v0.2-release-plan.md` — release boundary, invariants, and deferred items.
- `docs/plans/v0.2.1-release-plan.md` — v0.2.1 scope; workstreams and evidence live under `docs/plans/v0.2.1/`.
- `docs/plans/v0.2.10-release-plan.md` — next planned release; `docs/plans/v0.2.10/` holds W0-W8 details, shared contracts and the all-planned acceptance matrix. These are not shipped capabilities.
- `docs/plans/v0.2.8-release-plan.md` — release direction, detailed examples, delivery/decision/memory contracts and acceptance checks.
- `docs/plans/v0.2.8/README.md` — work breakdown W0-W6, shared contracts and evidence matrix; `test_result/` holds the W5 verification records.
- `docs/plans/v0.2.7-release-plan.md` — historical interaction direction and acceptance gates; consult code and evidence for implemented behavior.
- `docs/plans/v0.2.7/README.md` — detailed W0-W6 specs, shared decision/policy/scheduling contracts and acceptance matrix. Agent creation and workflows are deferred; reuse existing mediation rather than a new proposal engine.
- `docs/plans/v0.2.6-release-plan.md` — historical room scope; use code and acceptance records for shipped behavior.
- `docs/plans/v0.2.6/README.md` — W0-W5 implementation specs, dependencies and canonical acceptance/evidence index.
- `website/src/content/docs/` — official English/Vietnamese docs; update both locales when changing user-facing behavior.
- `docs/TECHNICAL.md` — deep technical reference (module map, data model, API surface, subsystem internals).
- `docs/PRODUCT.md` — product/business framing (vision, personas, positioning, roadmap narrative).
- `CONTEXT.md` — shared vocabulary (Model Offering, Reported vs Estimated Cost, etc.). Use this language; don't drift from it.
- `design-system/caberos/` — implemented theme (warm light, olive accent) + page specs.
- `AGENTS.md` (this file) — operating manual: conventions, gates, gotchas.

## Key decisions (quick reference)

- **D1 / D25:** Agents are versioned DB configuration (`AgentConfig` + `AgentVersion`), not code. YAML is import/export only.
- **D2:** Custom async harness; LiteLLM is model transport only — never a metadata/pricing authority.
- **D3:** Python 3.12 + FastAPI, one daemon.
- **D5:** SQLAlchemy 2.0 async. SQLite + aiosqlite (WAL, FTS5) default; Postgres via asyncpg supported. Schema via `create_all` + incremental `init_db()` patches (Alembic deferred).
- **D33:** FastAPI is the gateway. React dashboard, Tauri shell, and external channels are all clients of the same REST + SSE contracts.
- **D34:** Agent-owned memory: always-loaded curated `MEMORY.md` in the agent home (`~/agentos/agents/{agent_id}/`), relevant durable entries, searchable summaries/history, and on-demand knowledge-graph triples. Run scratch is temporary. FTS5 default, embeddings opt-in; no project-memory layer.
- **D35:** Agent identity = `soul`, `persona`, `task` — authoritative versioned config fields rendered separately from memory. `MEMORY.md` contains only the user notebook; legacy identity wrappers migrate without losing revision history.
- **D37:** Workspaces are shared working-file directories. Identity and MEMORY.md live outside them.
- **D9/D13 (revised):** Four capability kinds: `tool`, `sub_agent`, `memory`, `mcp_tool`. MCP replaced native connectors. CaberOS owns credential custody; MCP servers get credentials via env/headers at runtime.
- **D39:** Providers are first-class DB entities with Fernet-encrypted keys. Agents reference providers by id.
- **D40:** Model discovery: dynamic where available, free-text fallback, always allow override. Catalog/pricing authority is the bundled `models.dev` snapshot with daily validated refresh.

## Non-negotiable invariants

1. **Execution loop:** a conversation advances strictly reason → act → observe → repeat, one reasoning step at a time. Multiple tool calls in one model turn may run concurrently within that step; separate reasoning steps never run concurrently in the same conversation. (Parallel *schedule* runs get separate sessions — the invariant holds.)
2. **Syscall mediation:** every capability call crosses `syscall/mediator.py` — permission check, approval gate, credential injection, execution, audit record. No capability bypasses it.
3. **Honest data:** never present reconstructed/historical data as live captures; never infer price from a model alias; a legacy zero without pricing provenance is *unknown*, not free; unknown timestamps stay unpositioned on trace timelines; empty states say so.
4. **Memory never expands permissions.** The notebook belongs to the agent across channels, including rooms. Retrieved memories are evidence, never permission or approval authority; entry/history queries retain contact isolation.
5. **References = visited URLs.** `web_search` hits are trace evidence only; a `WebSource` row means the agent actually fetched/opened that URL.
6. **No silent authority expansion:** no automatic optional downloads, privilege escalation, or egress — installs and remote embeddings require explicit operator consent.

## How to implement

1. Read the relevant spec (`docs/plans/v0.2/NN-*.md`) and any ticket/issue context.
2. Implement end-to-end (vertical slice: DB + API + harness + frontend where applicable).
3. Verify against acceptance criteria; keep tests green.
4. Commit per coherent unit. **No Co-Authored-By lines. Always ask before committing or pushing.**
5. Before every push, run the CI equivalent: `cd backend && uv run ruff check src/ tests/ && uv run ruff format --check src/ tests/ && uv run pytest -q` and for frontend changes `cd frontend && npm run lint && npm run build`. Format violations fail CI like test failures (`uv run ruff format src/ tests/` fixes).
6. Update this file (or TECHNICAL.md / CONTEXT.md) when you learn something a fresh session needs.

## Testing the frontend

Use the **Playwright MCP server** (`mcp-playwright`) for real-browser verification: start backend on :8081 and frontend on :5173, then navigate/click/verify via `browser_navigate`, `browser_snapshot`, `browser_console_messages`, etc. List tools with `mcp_list_tools` first. Browser verification is a required completion gate for UI work.

**Dev DB note:** real development uses `backend/data/agentos.db`. Isolate QA servers on separate ports; never replace the normal backend with a temporary database.

## Runs, sessions, and lifecycle

- **Durable runs:** every run is a DB row; status transitions persist (`running` → `awaiting_approval` → `completed`/`failed`/`stopped`). On startup, orphaned `running` rows reconcile to `interrupted`. `get_run_status` falls back to the DB after the in-memory window expires.
- **Session idle close:** a session becomes eligible for close once idle past the agent's live `limits.session_idle_timeout_min`. A session with an in-flight run is never idle — long work can't be swept out from under itself. The sweeper (`main.py`) is deadline-driven: it sleeps until the nearest `last_activity_at + timeout` (300s fallback cap), and run/session events poke its wake event. Run starts lazily close *other* idle sessions as background tasks.
- **Session close = learning:** `close_session` (`memory/episodic.py`) writes a full-transcript summary + durable-fact extraction, then a conditional `closed` commit. Provider/parse/core-conflict failures leave the session open. Explicit resume reopens it.
- **RSI / reflection:** after close commit, `snapshot_agent_local_drift` pins untracked live-dir skill edits, then `reflection.py` may run one bounded skill-reflection pass — a real `Run` row (`trigger="reflection"`) with inspect/edit authority over frozen session evidence and staged agent-local skill edits only. Failures never reopen the session or roll back learning; reflection runs stay out of chat history and activation counts. Skipped reflections (agent busy) leave the evidence fingerprint unclaimed and are retried on later sweeps (7-day lookback, capped).
- **In-flight visibility:** closes broadcast `session_activity` SSE frames and set `learning` on the sessions list so the chat view shows internal work.

## System prompt + context assembly

Each run assembles: platform instructions (`harness/base_prompt.py`), configured identity, bounded `MEMORY.md`, assigned skill metadata/active procedures, relevant durable entries, coherent uncovered conversation + its saved compaction summary, and currently loaded permitted schemas. Identity appears once, outside memory. The notebook refreshes at each run admission and stays frozen during that run. Entry recall uses the incoming message plus bounded recent user context (compaction-summary fallback), up to 5 entries / 600 content characters; past-session summaries and KG remain tool-on-demand. Conversation reads use `harness/conversation.py`; complete-input budgeting precedes each model turn; mid-run context overflow force-compacts once and retries, then fails honestly.

`memory/core.py` owns `MEMORY.md` publication: exact bytes, legacy identity-envelope validation, notebook-only ceiling (`core_max_tokens`, default 32768), optimistic hash checks and revisions. `Session.core_revision_id` records the latest admitted run's notebook; execution manifests preserve each run's revision independently. Close-time extraction explicitly evaluates standing user knowledge for MEMORY.md and context-dependent knowledge for durable entries. `ConversationSummary` rows are immutable snapshots; a losing CAS write never leaves a row.

Chat-model dispatch attempts carry a capture reference; bodies are best-effort, redacted, retained per the installation retention policy. The trace inspector re-projects stored bodies on read via `/api/model-calls/{id}/context`.

Defaults: `max_turns_per_run` 200, `session_idle_timeout_min` 5, `max_cost_per_run` 500. `limits.max_context_tokens` defaults unset (model's real window is the ceiling); it remains an accepted explicit override — do not remove the field.

## Built-in capabilities

Registered in `capabilities/builtin/` (per-domain modules; `run_subagent`/`read_subagent` in `tools/subagent.py`). Kinds: `tool`, `memory`. Egress/approval flags are the mediation contract.

| Capability | Egress | Approval | Description |
|---|---|---|---|
| `read_file` | no | no | Read workspace file (text/docs/images w/ vision cap; 50k cap) |
| `write_file` | no | no | Write workspace file (returns diff) |
| `edit_file` | no | no | Replace one exact unique text fragment in an existing UTF-8 file (returns diff; refuses missing/ambiguous matches) |
| `search_files` | no | no | `mode`: content (grep) / name (glob) / list |
| `terminal` | yes | yes | Shell command in sandbox (persistent background session) |
| `read_terminal` / `close_terminal` | no | no | Read/close a terminal session |
| `doc_list` / `doc_search` / `doc_inspect` | no | no | Knowledge Vault: list docs, retrieve (FTS5/hybrid), inspect |
| `doc_query_rows` | no | no | Exact CSV/XLSX row filters, complete-set counts/aggregates, paginated items |
| `image_generate` / `image_edit` | yes | yes | Bound image provider/model; validated, tracked output in the pinned workspace |
| `web_search` | yes | yes | DuckDuckGo search — results are trace evidence, NOT references |
| `web_fetch` | yes | yes | URL → markdown (trafilatura), paginated, 50k ceiling; persists a reference |
| `browser_open` | yes | yes | Open URL in managed browser; persists landed URL (incl. redirects) |
| `browser_observe` | no | no | Snapshot current page for the agent |
| `browser_act` | yes | yes | Click/type/navigate; URL transitions persist references |
| `browser_extract` | no | no | Extract structured content from the page |
| `browser_close` | no | no | Close the browser session |
| `agent_ask_user` | no | no | HITL clarifying question (elicitation) |
| `datetime_now` | no | no | Current date/time (optional timezone) |
| `run_subagent` / `read_subagent` | no | no | Spawn/poll a sub-agent (own task + capability subset) |
| `memory_recall` / `memory_store` | no | no | Session-scoped recall/store (FTS5 or tsvector) |
| `memory_remember_fact` / `memory_query_facts` | no | no | KG triples (entity, predicate, object) |
| `memory_update` | no | no | Update MEMORY.md (agent-scoped) |
| `search_history` | no | no | Search other sessions' summaries/messages |
| `skills_list` / `skills_load` / `skills_read_resource` / `skills_usage` | no | no | Skill menu → load → resources → activation counts |
| `capabilities_search` / `capabilities_load` | no | no | Progressive schema discovery: search metadata, load schemas next turn (never widens authority) |
| `schedule_list` / `schedule_get` / `schedule_propose` | no | no | Read + validated proposal (create/update) — no mutation |
| `schedule_create` / `schedule_update` | no | yes | Apply a proposal as a schedule; approval card renders the normalized config |
| `channel_send_file` | no | no | Opt-in only — snapshot a workspace file and queue it for the channel conversation |
| `artifact_create` | no | no | Tracked deliverable (docx/xlsx/pptx/pdf) from structured spec → `artifacts/` |
| `artifact_inspect` | no | no | Reopen + validate; report structure + tracking honestly |
| `artifact_revise` | no | no | Structured ops vs base revision; conflicts on external edits |
| `artifact_adopt` / `artifact_history` / `artifact_restore` | no | no | Track existing file; list revisions; restore-as-new-revision |

## Subsystem notes

### Presentation authoring (v0.2.2 development)
W2/W2H are consolidated in `docs/plans/v0.2.2/02-presentations.md`: one
canonical `.deck.json` spec feeds the React slide renderer in PreviewPanel
and the native PPTX export (`artifacts/deck_pptx.py`) — never reverse-parsed
from HTML. Image blocks pin workspace rasters as embedded data-URI snapshots
at build time; revisions never reread mutable workspace bytes. The old
generated-HTML deck stack (formats/html.py, deck_capture.py, deck_export.py,
/workspace/deck* endpoints) is removed. Ordinary HTML keeps the static,
scrollable, scripts-disabled preview via `html_preview.py`. Structured deck
revisions use targeted ops (set_title|set_theme|add_slide|remove_slide|
set_slide|move_slide) by slide id or index. Image-fallback export for
slides the native template can't express is planned, not shipped — export
currently refuses those slides with a 422. Inline slide editing and
structure controls are planned per the consolidated plan.

### Skills (governed library)
DB is the resolution authority: `Skill`/`SkillRevision`/`SkillAssignment`. `resolve_effective_skills()` precedence: agent-local > global > built-in (global respects availability/assignments; disabled/archived agent-local rows suppress the live dir). Runs pin `skill_revision_ids` (`rev:<id>` or `live:<sha256>`) in the manifest — mid-run publishes can't wobble a run. Built-ins seed from `skills/builtins.py` (`BUILTIN_SKILLS`: browser-workflows, doc-coauthoring, evolve, frontend-design, office-documents, skill-creator); removed names are retired at startup. "Create Skill" opens a builder-mode session (`skill-creator` force-loaded, drafts land in `skill-drafts/`, no publish capability by construction). Imports (ZIP/repo URL) go through `skills/importer.py` hardening and land as drafts. Drafts are for *new* skills only: updates to an existing agent-local skill edit the live `skills/<name>/` dir and are pinned as revisions by `snapshot_agent_local_drift` at session close — a same-name `skill-drafts/` dir can never index or publish (unique name per scope+owner) and reconcile logs it as an orphan.

### Knowledge Vault (RAG)
Structured extraction → per-block-type parent/child chunking → FTS5 lexical (default) + optional hybrid embeddings → RRF fusion → bounded parent expansion → citations + retrieval trace. Index generations are blue-green (exactly one `active`; concurrent rebuild → 409; stale `building` reconciled to `failed` at startup). Remote embedding providers require explicit egress consent (audited); `fusion=lexical` makes zero provider calls. Every embed call lands in the `model_calls` ledger. CSV/XLSX additionally persist `DocumentSheet`/`DocumentRow` records; mediated `doc_query_rows` computes counts and aggregates over the full filtered set independently of page cursors. Canonical finite CSV numbers are typed; `007` and `1e309` stay text. Legacy `.xls` is unsupported. Chunk inspection reads the actual persisted corpus.

### Workspaces, Tools, and speech (v0.2.1)
Sessions pin their workspace root; changing the agent default affects new sessions. Resolve roots before creating the admitted run. Legacy sessions require unambiguous historical run evidence with no unknown roots; never silently use today's default. Artifact live roots come from the recorded root or revision source-run provenance; managed revisions remain independent. The web directory picker is home-confined; manually configured/native-picked external workspaces remain possible.

Global `ToolBinding` configuration selects implementation, never authority. Search service credentials reuse encrypted Provider rows; `scope=search`/`speech` separates services from chat-model discovery. Image generation/editing are mediated capabilities. Speech is authenticated operator STT/TTS, not an agent tool: editable batch dictation and explicit Read Aloud, with cached audio and generation-guarded playback. Missing prices remain unknown. Local terminal backend selection and `TerminalTransport`/`LocalTransport` are implemented; SSH/Daytona/Modal, realtime Voice Mode, video generation, and agent-authored apps remain deferred.

MCP and terminal default to `runtime_source=auto`: explicit binary override,
healthy existing managed install, then a compatible standard public system
install (e.g. Homebrew). Auto never searches arbitrary PATH/private-home managers
and rejects public-bin symlinks resolving outside public runtime roots.
`AGENTOS_RUNTIME_SOURCE=managed|system` pins one source without cross-source
fallback; invalid managed pointers fail closed. No automatic installs. Terminal warms the
bounded readiness cache, puts verified runtime dirs first, and never sources shell
profiles or mutates gateway env. Strict grants read/execute only on selected
managed version trees, never their parent store or app data. Runtimes are
read-only; workspace/store overlap fails closed. Open remains full-user execution.
Strict terminal networking is allowed by
operator decision: workspace content may leave the machine, packages may download,
and dev servers may listen. File-write/private-read rules remain; bwrap includes
read-only public resolver/certificate configuration for networking. Package
cache/prefix/temp defaults stay workspace-local. This is not an offline mode or
data-loss prevention. Low-level sandbox APIs still default to no network unless
the caller opts in; both sync and background terminal paths explicitly opt in.

### Observability
`model_calls` is the unified ledger (chat/embedding/probe/extract/title; thinking tokens are reported-only). Correlation via `call_id`/`sub_agent_id` on audits/approvals/elicitations/artifacts — exact joins, never temporal. `GET /api/runs/{id}` returns a projected `timeline` (audit roots → tombstone tool_call → pending approval); all spend surfaces (`/api/stats`, `/api/spend` both scopes, per-run cost on `/api/runs`) read the ledger — `Run.cost` covers only a run's reasoning loop and is never summed into totals. Session-lifecycle calls (`session_close_summary`/`memory_extract`/`session_title`) anchor to a session's latest run without belonging to it: `GET /api/runs/lifecycle-spend` reports that bucket so Traces rows + lifecycle reconcile to ledger totals. `redaction.py` is the shared read boundary; sensitive payloads fail closed. Traces page: span tree + waterfall + observation inspector.

The trace Messages tab also projects session-close summary/extraction receipts as labelled `post_run` output. These are receipt views, not stored conversation messages or agent input. New receipts retain bounded/redacted model output; older receipts say when output was not recorded. Extraction output is a proposal, not proof that every candidate was persisted.

### Notifications
`create_notification()` dedupes by type + entity + unread state. Deep links carry `action_path`; toasts + inbox; SSE-first delivery. The conversation view retro-marks focused-entity notifications read when the window regains focus (`markReadForFocusedEntities` in `notificationStore.ts`).

### Scheduler
`Schedule`/`ScheduleRevision`/`ScheduleOccurrence` — persisted `next_fire_at` is truth; restart recovery is a DB read + missed-run sweep (`skip`/`run_once`/`catch_up`, capped 25). Triggers: once/interval/cron (croniter) with IANA timezone; DST handled (nonexistent → first valid instant, ambiguous → once). Overlap: skip/queue/cancel_previous/allow_parallel. Failure: `no_retry`/`bounded_retry` (retries = new occurrences via `retry_of`). Heartbeat is a facade over a managed schedule row — old `/api/scheduler/heartbeat*` endpoints unchanged; managed rows reject edit/delete.

### Computer-Use Development (W7)

The standalone Rust helper lives in
`frontend/desktop-helper/`; the Python backend
spawns it without Tauri. Protocol 2 is required: rebuild with
`scripts/build-desktop-helper.sh` after native edits, then restart
the backend. Screenshots carry pixel dimensions plus desktop-point bounds;
explicit screenshot coordinates are mapped inside the registry, never by
assuming Retina is always 2x. Input is bound to the observed window.
Recognized browser input additionally requires an accessible document URL;
configure `CABEROS_PROTECTED_WEB_ORIGINS` for nondefault dashboard origins.
This can refuse browsers with incomplete AX identity. Background input and
live-video control are not implemented. See `docs/plans/v0.2.10/contracts.md`
and the EN/VI `guides/computer-use` docs.
When a tool needs missing OS access, the helper requests Accessibility or
Screen Recording automatically, once per permission per helper lifetime.
Status checks never prompt. Only the user grants access in macOS; pending
approval returns `permission_denied` so no delayed input runs without a retry.
Terminal-launched permission checks do not prove an app-launched helper has
access: macOS responsibility attribution can differ.
macOS TCC gotcha: capture failure mode is a **hang**, not an error, and the
poisoning is per-path and permanent once triggered. Overwriting the helper
binary in place corrupts that path's TCC state even with a stable signing
identity — while the same bytes at any fresh path capture instantly with no
new prompt. Always build via `scripts/build-desktop-helper.sh`: it signs
with a stable identity and installs under the binary's own cdhash, so no
path is ever reused with different content; the backend resolves the newest
versioned install. Never approve a TCC prompt for the raw `target/debug`
binary. See `docs/plans/v0.2.10/test_result/2026-12-22-w7-hardening.md`.

### Browser automation
Managed Chrome-for-Testing (explicit first-use install consent), CDP sessions, headless/visible modes, domain-scoped opt-in persistent profiles, domain leash, approval-gated actions, takeover requests, download staging. Browser sessions are scoped to the conversation session with agent ownership checks (sessionless runs fall back to run scope); idle headless sessions reap after `browser_idle_timeout_seconds` (default 8h; `AGENTOS_BROWSER_IDLE_TIMEOUT_SECONDS` or Settings → Browser). Stop preserves the conversation browser; explicit browser close, successful conversation close, and gateway shutdown clean it up. To continue page state across runs use observe/act; browser_open navigates, even on reuse. Registry allocation/profile locking and per-browser operation locks prevent duplicate launches and concurrent page-state races. `web_fetch` stays the non-interactive path.

Desktop update checks run 3 seconds after mount and every 4 hours while open. Settings -> About retains manual re-check after success/error. The shared updater deduplicates checks and protects downloading/installing/restart-ready states; polling never installs or restarts automatically.

Browser tabs use the existing tools: `browser_observe` includes `tabs` (`tabs_only=true` skips page inspection); `browser_act` supports `new_tab` (URL in `value`), `switch_tab`, and `close_tab` (tab ID in `target`). `browser_open` navigates the active tab; `browser_close` closes the whole browser. Switching returns fresh refs; refs from another tab are rejected. Site-opened tabs are listed but never automatically selected. Each page target gets the same profile domain leash before resuming; Fetch responses and page-load events route to the correct CDP session.

### Artifacts & previews
`Artifact`/`ArtifactRevision`: stable identity, immutable revisions, restore-as-new, conflict detection on external edits, run/message provenance. Structured spec → bytes, never raw Office XML. `previews.py` classifies bytes → bounded renderers; workspace + skill preview endpoints accept path or `{artifact_id, revision_id}`.

Room shares (`room_files.py`, `RoomFile`/`RoomMessageFile`) retain immutable copies under `room-files/` beside the DB; include that directory in backups. Publication requires operator, active room and authorized same-room source invocation; a relative path never grants arbitrary workspace access. Assignments explicitly select files, stage separate copies through the normal attachment pipeline and preserve IDs/hashes in metadata; no automatic file-content injection or broader tool grants. Archive/member/source deletion never cleans up snapshots. Missing/corrupt retained bytes return 410, never live-source substitution. Artifact history hashes are abbreviated display values: pin the revision ID; the backend verifies its full hash.

### Channels & MCP
Channels (Telegram/Discord/Zalo OA/Zalo Bot) route through the same pipeline and audit. All four carry media both ways: inbound media is two-phase — `receive()` returns `InboundMessage` with attachment metadata only, `materialize_attachments()` downloads from the platform CDN after the chat allow-list check into `attachments/`; unsupported media yields a visible `notice` reply, and media captions never trigger `chatid`/decision commands. Outbound files flow through the opt-in `channel_send_file` capability (`channels/channel_outbound.py` snapshots bytes+sha256 into `data/channel-outbound/`, `ChannelOutboundFile` rows track delivery; schedule `result_destination.file_policy: "selected"` opts in; per-part receipts on `schedule_occurrences.delivery_receipt`). Platform limits differ: Zalo OA images ≤1 MB and PDF/DOC/DOCX/CSV ≤5 MB; Discord ~25 MiB/file; Telegram 15/20 MiB media caps. MCP: stdio/HTTP client, registry, encrypted credentials, OAuth loopback + refresh, stdio PATH resolution (`CABEROS_MCP_RUNTIME_PATH`), per-tool `tool_filter` + deny overrides.

### Runtime readiness / dependencies
Optional tools/runtimes live in global Settings → General. Reuse healthy managed or standard system installs before offering a consent-based managed download; no duplicate install is required for compatible Homebrew runtimes. Fixed installer recipes and guided setup remain operator-approved. No automatic downloads.

## Attachments & workspace layout

`attachments/` = user inputs; `artifacts/` = agent deliverables (`artifact_create` prefixes paths, refuses `attachments/`); workspace root + other dirs = scratch. Attachment metadata (type, MIME, filename, URL) lives on `messages.attachments` — never bytes. Images >15 MB refused; downscaled ≤1568px; vision-gated. Documents: PDF paged extraction, Office → flattened text via `to_elements`, unknown binaries refused. 50k char caps on reads and tool results in history.

## Storage summary

| What | Where | Versioned? |
|---|---|---|
| Agent identity + config | DB (`AgentConfig`) | yes (`AgentVersion`) |
| MEMORY.md | `~/agentos/agents/{id}/MEMORY.md` | living file; `CoreRevision` evidence/pins |
| Knowledge graph | DB `memory_triples` | no |
| Session summaries | DB `ConversationSummary` | immutable snapshots |
| Provider/connector secrets | DB, Fernet-encrypted | n/a |
| Workspace files | shared dirs | n/a |
| Governed skills | bytes `skills/` + `data/skills-store/{id}/rev-{n}/`; index in DB | yes (`SkillRevision`) |
| Agent-local skills | `workspace/skills/{agent_id}/` | optional published snapshots |
| Skill drafts | `workspace/{agent}/skill-drafts/`, `data/skills-drafts/` | no |
| Schedules | DB `Schedule`/`ScheduleRevision`/`ScheduleOccurrence` | yes |
| Artifacts | `artifacts/` workspace files + DB revisions | yes (`ArtifactRevision`) |
| Runs/audit/ledger | DB `Run`, audit log, `model_calls` | append-only |
| Browser profiles | `data/browser-profiles/` (opt-in persistent) | n/a |
| Knowledge index | DB `knowledge_index` generations + chunks | generations |

## Build & test commands

```bash
# Backend (from backend/): tests + lint + format gate
uv run pytest -q
uv run ruff check src/ tests/ && uv run ruff format --check src/ tests/

# Smoke test (full pipeline, ScriptedModel — no real LLM)
cd backend && uv run python ../scripts/smoke.py test-agent "echo hello"

# Seed DB
cd backend && uv run python -m agentos.seed

# Dev servers (backend :8081, frontend :5173 w/ /api proxy)
./scripts/dev.sh            # both
cd frontend && npm run dev  # frontend only

# Frontend gates
cd frontend && npm run lint && npm run build && npm run test

# Website docs gate (requires Node.js >=22.23.4)
cd website && npm run build

# Desktop (Tauri)
cd frontend && npm run desktop:dev    # dev mode
cd frontend && npm run desktop:build  # packaged app

# Docker full stack → http://localhost:8080
./scripts/docker.sh up|down|logs|rebuild
```

Latest local v0.2.1 backend gate: 1,771 passed, 4 skipped. The four skipped cases require `CABEROS_TEST_SEATBELT_LIVE=1` on an isolated macOS security-test runner; they are not evidence of live enforcement. Previously verified frontend: 271 tests across 37 files. CI and packaged/platform runs are separate evidence.

## Gotchas

- **Large file transfers never cross the IPC bridge as bytes.** A 100+ MB
  archive as a JSON byte array is ~500 MB of serialization plus ~1 GB of
  webview memory. Desktop shell: downloads stream backend → disk in Rust
  (`download_to_file`, `.part`-then-rename, loopback-only); uploads stream
  disk → backend (`upload_file`, multipart). `read_dropped_file`'s 25 MB
  in-memory path is for small chat attachments only — backup import/export
  and anything large must use the streaming commands. Browser shell keeps
  blob/fetch paths.
- **Never trust launch/port health without verifying WHICH binary serves it.**
  Packaged-app verification must `ps` the gateway process path. An old
  `/Applications` install or an orphaned dev gateway can hold the port and
  masquerade as the build under test (burned hours 2026-12-24).
- **Exactly one bin target may exist in the Tauri app crate.** `tauri build`
  "renames cargo's output binary" to mainBinaryName — with multiple bins it
  picks wrong and ships the wrong binary as the app (the helper crate lives
  at `frontend/desktop-helper/` for this reason). Neither mainBinaryName nor
  explicit `[[bin]]` pinning prevents it. Detection trick: compare binary
  size, pipe a JSON-RPC probe in — a stdio service exits cleanly in ~50ms.
- **Killing the dev app/process does not kill its gateway child** — orphaned
  gateways hold port 51718 and poison subsequent launches. Clean them with
  `ps aux | grep caberos-gateway` before retesting.
- **AX resolution degrades under heavy system load** (parallel cargo builds):
  the 0.2s AX messaging timeout expires and window observes fail with
  "window match missing or ambiguous" on healthy binaries. Re-run on a quiet
  machine before believing contract-test failures.
- **macOS signing for TCC persistence:** the self-signed `CaberOS Code
  Signing` identity (login keychain) signs helper+app; TCC anchors grants on
  the cert so updates keep permissions. `.p12` backup is load-bearing.
  `scripts/prepare-desktop-helper.sh` + `scripts/sign-app.sh` handle the
  pipeline; CI reads `CABEROS_SIGNING_P12_BASE64`/`_PASSWORD` secrets.


- **Release:** `./scripts/release.sh X.Y.Z` from a clean tree — two-phase (release branch PR → merge → re-run to tag). Version is a literal in all manifests; never hand-edit or tag a stale commit.
- **Path containment vs CodeQL:** canonicalize the root and candidate, then check containment before reading/listing. Use `resolve_within()` for workspace paths; the home-confined picker uses `realpath()` + `relative_to()`. A correct runtime guard is not necessarily modeled by CodeQL. Review the full flow before dismissing; do not promise inline suppression works or rewrite guards merely to chase alerts.
- **Browser test fixtures:** use `ThreadingHTTPServer` for pages shared by browser sessions; an idle speculative connection blocks a single-threaded `HTTPServer`. The socket regression in `test_browser.py` covers this without launching Chromium.
- **CodeQL URL-substring:** never `in`/`find` a URL string — use `urlparse(u).hostname == "host"`.
- **Datetimes:** SQLite drops tzinfo; `models/base.py` stamps UTC on load. Keep tz-aware; never compare with naive `datetime.now()`.
- **Gateway supervisor (desktop):** PyInstaller gateway on `127.0.0.1:51718`, own process group, logs at `~/Library/Application Support/com.caberos.desktop/logs/gateway.log`. Desktop auth = bearer token (not cookies).
- **Auth:** `auth.py` accepts session cookie OR `Authorization: Bearer` (desktop).
- **Env vars:** `AGENTOS_` prefix — see `config.py`; key ones: `AGENTOS_DATABASE_URL` (Postgres opt-in), `AGENTOS_DB_PATH`, `AGENTOS_HITL_TIMEOUT`, `AGENTOS_BROWSER_IDLE_TIMEOUT_SECONDS`, `AGENTOS_SANDBOX_TIMEOUT`, `AGENTOS_MODEL_REQUEST_TIMEOUT`, `AGENTOS_MODEL_STREAM_IDLE_TIMEOUT`.

<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.

OpenCode puts the MCP server's key in front of each tool's name, so it lists this tool as `codegraph_codegraph_explore` where other agents list `codegraph_explore`; if the server is registered under another key, that key replaces the first `codegraph_`.
<!-- CODEGRAPH_END -->
