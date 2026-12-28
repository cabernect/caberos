# W0 - Source Audit, Decisions And Fixtures

Status: planned. Owns implementation readiness, not product acceptance.

## Tasks

- [x] W0.1 Fetch latest main; record SHA/tag and dirty changes. PR #130's
  updater fixes and PR #131's shutdown fix are already in released v0.2.9.
  Reconcile subsequent changes rather than duplicating released work.
  Record a source map with actual symbols, transaction owners and test seams.

  Done on `feat/agent-builder-w0-w1` branched from origin/main `7540027`
  (v0.2.9). No unreleased upstream work duplicated.
- [x] W0.2 Trace builder defaults, seed-once behavior, manual/YAML creation,
  agent versioning, skill assignments, mediation and schedule proposal receipts.
  Set concrete discovery/proposal/create interfaces, proposal expiry, mutation
  identity and required approval behavior in Standard/YOLO (D01-D02).
  Compare AgentBuilder's template and creation guidance with canonical current
  config/creation defaults. Record outdated fields/examples, intentional
  builder-specific overrides and the governed skill assignment/upgrade path.

  Audit findings, now implemented in W1:
  - `agent_service.create_agent` committed internally with no skill
    assignments or receipt — split into `add_new_agent_rows` (flush-only)
    + committing callers so creation is one transaction.
  - Schedule proposal discipline (`schedule_propose`/payload hash/
    `ScheduleMutation` dedup) is the exact template; agent creation reuses
    it with `agent_discover`/`agent_propose`/`agent_create`, a 30-minute
    expiry pinned inside the hash, and an `AgentCreation` receipt table
    unique on (creator, idempotency_key).
  - Mediation: `capabilities=None` never grants the trio (added to
    `_OPT_IN_CAPABILITY_NAMES`); `agent_create` is mediator-forced to
    operator review — yolo, channel auto-approve, session allowlists and
    grant flags cannot weaken it — and is denied for channel sessions,
    sub-agents and scheduled/heartbeat/reflection triggers.
  - The old default builder taught YAML-copy creation with
    `max_cost_per_run: 200` and omitted-as-all grants; the refreshed
    template uses explicit grants, current defaults and the
    discover/propose/create flow. Existing builders upgrade through the
    reviewed template-update path (`builder_template.py` + API + settings
    banner), never a silent seed overwrite.
- [x] W0.3 Trace channel registry startup/reload/shutdown, API secret handling,
  platform-specific modes, run admission, contact/session resolution, decisions,
  selected-file and scheduled delivery. Document current assumptions shared by
  Telegram/Zalo before extending identity and lifecycle (D03-D06).

  Audit findings (baseline `7540027` + W1), concrete symbols:
  - Registry (`channels/registry.py`): keyed `(platform, agent_id)`;
    `list_active_channels` hardcodes `connected: True` for any instance —
    no lifecycle states at all. `reload_channel` pops then reinstantiates;
    `stop_polling` is duck-typed, no ownership-release barrier, no settle
    policy for in-flight work.
  - Admission (`telegram.py:_poll_loop`/`_process_update`): fire-and-forget
    `asyncio.create_task` per update — no durable admission record, no
    persisted dedup key. The Telegram offset lives only in memory; the
    server-side ACK happens implicitly on the next getUpdates, so the crash
    window is every acknowledged-but-unprocessed update. Same shape in the
    Zalo adapters.
  - Update tasks `await ctx.task` for the whole run but are never tracked —
    `stop_polling` cancels only the poll loop; orphaned run-waiters die
    silently on shutdown and their replies are lost.
  - Ordering: none. Same-chat concurrent messages race into separate tasks;
    `pipeline.py` Step 6 serializes harness execution per session via
    `session_locks`, but lock acquisition order is arrival-race, not FIFO,
    and waiting tasks are unbounded in-memory.
  - Sessions (`pipeline.resolve_session`): keyed `channel +
    external_user_id` (which carries the platform *chat* id, misnamed),
    persistent reuse even across close. No thread concept anywhere.
  - Decisions (`channels/decisions.py`): deterministic regex commands,
    pending-only transitions, first-valid across surfaces, deadline suffix,
    access = inbound policy (`chat_may_decide`). Solid base — extend with
    thread-aware matching, do not rebuild.
  - Secrets: `encrypted_bot_token` Fernet at rest; API exposes `has_token`
    presence only. Correct pattern — extend to the Slack app token.
  - Delivery: `deliver_run_reply` after `await ctx.task`; file sends are
    durable (`ChannelOutboundFile` snapshot bytes) but text replies are
    not — a crash between run completion and delivery loses the reply
    with no uncertainty record.
- [ ] W0.4 Choose async Discord/Slack SDKs or direct clients with reasons:
  heartbeat/resume/ACK support, TLS trust/proxy behavior, license, Python 3.12,
  PyInstaller hidden imports, dependency advisories and shutdown behavior.
  Capture current official protocol/scopes/limits; no new SDK is installed
  merely to write the plan.
- [x] W0.5 Fix concrete admission schema, uniqueness keys, queue/worker caps,
  owner/lease recovery, local ordering and retention. Draw crash windows:
  receipt commit -> ACK -> run creation/link -> completion -> reply dispatch.
  Ensure run linkage cannot race the receipt transaction.
  Separate deterministic decisions/Stop and in-run prompts from ordinary
  conversation queue/result barriers so a waiting run cannot block its input.

  Concrete decisions:
  - New table `channel_admissions`: `id`, `platform`, `channel_config_id`,
    `conversation_key` (platform scope + channel/chat + optional thread —
    exactly what D03 resolves), `actor_id`, `event_id`, `dedup_key`
    UNIQUE (`platform:channel_config_id:event_identity`),
    `state` (accepted | processing | run_linked | completed | failed |
    uncertain | consumed_decision), `run_id` NULL, `lease_owner` NULL,
    `lease_expires_at` NULL, `payload_json` (bounded text + attachment
    metadata, never media bytes), `error`, timestamps.
  - State machine: insert `accepted` (dedup-key conflict = duplicate, no
    work) -> claim with owner token + lease -> `processing` -> run creation
    and `run_linked` update commit in ONE transaction (link cannot race)
    -> terminal `completed`/`failed`/`uncertain` after reply-dispatch
    outcome is known. Decision commands skip the run states straight to
    `consumed_decision`.
  - Crash windows: (1) committed admission, crash before ACK — platform
    retries, dedup key absorbs the duplicate, ACK every duplicate envelope;
    (2) crash after ACK before run-link — startup recovery finds
    accepted/processing rows with expired leases and reprocesses WITHOUT
    re-ACKing; (3) crash after run-linked — never re-run; recovery attaches
    only delivery of the existing run's outcome; (4) reply dispatch crash —
    outcome is `uncertain`, operator-visible, never blindly auto-resent.
  - Caps: per-conversation nonterminal backlog 100, global nonterminal
    admissions/workers 1000 — overload refuses admission BEFORE ACK with a
    visible error path (Slack may then retry; Telegram drops are documented as
    loss, not exactly-once). Lease 300s, owner = uuid per claim.
    Tombstone retention 72h covers Slack/Discord retry windows; Telegram
    duplicates beyond its own server-side window are operator-visible
    misses, not silent.
  - FIFO: per-conversation execution order = `channel_admissions.created_at`
    acceptance order; one worker per conversation drains in order, holding
    no session-lock across admissions. Unrelated conversations drain
    concurrently. Reply dispatch is part of the same per-conversation
    drain, so a slow file upload cannot be overtaken. Terminal failure is
    ordering-terminal too — later work proceeds, nothing deadlocks.
  - Decision bypass: deterministic decision/Stop matching runs at admission
    parse time, BEFORE queue insertion; consumed decisions never enter the
    FIFO. In-run approval/question outbound prompts bypass the reply-order
    barrier by construction (they are not final results).
- [ ] W0.6 Define Slack event subscriptions/scopes, bot/app identity verification,
  exact trigger rules and supported file types; confirm Discord intents,
  thread-parent lookup and file limits. Review shared-channel disclosure and
  destination mapping with synthetic multi-person/thread examples.
- [ ] W0.7 Reproduce close retry and image-budget gaps in isolated tests. Fix
  retry/backoff defaults, new-activity generation semantics, spend attribution,
  reservations and unknown-price policy. Record the latter as an explicit
  decision before W5 implementation (D08-D09).
- [ ] W0.8 Create a genuine v0.2.9 fixture via the tagged code with synthetic
  providers, agents, decisions, schedules, channels and memory. Stop writers
  or use SQLite backup; preserve WAL consistency. Block HTTP, sockets, provider
  calls, channel polling and real schedulers before booting the upgraded copy.
  v0.2.8 fixtures may add older-version coverage but do not replace this gate.
- [ ] W0.9 Establish fake socket/clock/model transports; include duplicate,
  reordered, cross-actor/thread, disconnected, stale-token and crash-recovery
  cases. Record real-platform credentials as operator prerequisites, not
  environment assumptions. Never copy live credentials into fixtures.
- [x] W0.10 Settle D10 with the operator-approved desktop platform/display
  matrix, native backend/IPC and dependency choices, explicit grants and
  sandbox compatibility, OS permission flow, run-bound ownership/Stop lifecycle,
  protected CaberOS consent surfaces across all input paths, observation
  validity, screenshot egress/retention and tool schemas.
  Use synthetic desktop fixtures; no real OS control is authorized by planning.
  **Settled:** see `contracts.md` "D10 Resolution" — macOS-only matrix,
  Rust `caberos-desktop-helper` JSON-RPC sidecar, frozen tool names/schemas,
  opt-in grants, run-bound single-owner lifecycle, whole-app protected
  surfaces, transient screenshots, in-app ownership indicator.

## Source Starting Points

| Area | Existing modules |
|---|---|
| Builder | `defaults/agent-builder.yaml`, `seed.py`, `agent_service.py`, `api/agents.py`, `config_schema.py` |
| Mediation/proposals | `syscall/mediator.py`, `syscall/decision_lifecycle.py`, `capabilities/tools/schedule.py`, capability registry/catalog |
| Connections | `channels/{base,registry,discord}.py`, `api/channels.py`, `models/channel_config.py`, `secret_store.py`, `main.py` |
| Conversations | `pipeline.py`, `run_manager.py`, `runner.py`, `channels/decisions.py`, `channel_outbound.py`, `scheduler.py` |
| Reliability | `memory/episodic.py`, `harness/loop.py`, `model_calls` ledger writers, `capabilities/tools/media.py` |
| UI | `CreateAgentModal.tsx`, `Channels.tsx`, `Conversation.tsx`, `ProvidersSettings.tsx`, `UpdateChecker.tsx`, `lib/updater.ts` |

Paths are relative to `backend/src/agentos/` or `frontend/src/` as applicable.
The current agent service commits inside creation; the registry equates object
presence with connected and starts only `polling` listeners. Both require
deliberate changes, not wrappers that preserve those defects.

## Exit

Reviewed concrete D01-D10 representations, source map, dependency decision,
finite limits, migration/rollback constraints and deterministic fixtures.
Unresolved contract questions block their dependent slice, not unrelated work.
