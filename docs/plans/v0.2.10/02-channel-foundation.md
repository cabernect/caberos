# W2 - Shared Channel Admission, Identity And Lifecycle

Status: in progress on `feat/channels-w2` (stacked on unmerged PR #132 /
`feat/agent-builder-w0-w1`). Depends on W0; D03-D06. Owns A06-A10.

## Continuation state (updated mid-implementation)

Done and committed:
- W0.3/W0.5 audits in `00-contracts-fixtures.md` — concrete baseline symbols
  (fire-and-forget crash windows, registry hardcoding `connected: True`,
  racing `session_locks` acquisition) and the fixed admission schema.
- `models/channel_admission.py` — `channel_admissions` table per the W0.5
  decisions (dedup_key unique, lease_owner/lease_expires_at, states
  accepted/processing/run_linked/completed/failed/uncertain/consumed_decision).
- `channels/admission.py` — the engine: `admit` (caps 100/conversation,
  1000 global), `claim_next` (FIFO by created_at + lease), `settle`
  (owner-checked), `drain_conversation` (the lane: revalidate access ->
  materialize media -> start_run -> link -> await -> deliver -> terminal),
  `recover_interrupted` + `prune_tombstones` (wired in `main.py` before
  `load_all_channels`), lane lifecycle race closed (no pop-in-finally,
  2s grace re-check).
- Ingress rewired: `telegram.py:_process_update`, `zalo_bot.py` same shape,
  `api/channels.py` webhook receiver now ACKs after the admission commit
  instead of fire-and-forget. `Channel.channel_config_id` threaded through
  the registry for connection identity.
- 15 tests in `tests/test_channel_admission.py`; 140 channel tests green.

Key decisions to not relitigate:
- Run linkage: serialized per-conversation execution makes adoption
  unambiguous; crash between run start and link commit is the accepted tiny
  window — recovery marks run_linked rows uncertain, never re-runs.
- Decisions never enter admission — adapters resolve them pre-admission,
  which IS the D05 bypass. What remains is thread-aware matching (W2.6).
- Webhook ACKs after admission commit — platform retries dedup via the
  dedup key; overload returns 503 before ACK (documented loss, not silent).

Next in order:
1. W2.3 tail: decision-bypass proof test (waiting run + queued ordinary
   messages — resolve immediately, no duplicate decision/new run) and the
   dashboard in-flight visibility check (pending runs must not hide the
   active one — see spec).
2. W2.4 lifecycle states — replace `connected: True` with real states;
   ready requires handshake; reload awaits old ownership release.
3. W2.1 thread/reply-address metadata — actor_id already captured in
   admissions; thread model lands with D03 conversation_key extension
   (adapters canonicalize; telegram keys must not change).
4. W2.5-W2.9 per the tasks below; verification per the exit criteria —
   the fake adapter seam should reuse `tests/test_channel_admission.py`'s
   `_FakeChannel` pattern.

Gotchas:
- `admit_and_drain` awaits only the admission commit, not the lane.
- Payload json caps at 8000 chars; never media bytes (remote refs only).
- `_drain_tasks` entries linger per conversation key by design (race fix).
- PR #132 must merge first; rebase this branch onto main after.

## Outcome

One shared admission/lifecycle seam supports two real adapters without
spreading reconnect, dedup and thread semantics into the agent loop.
This is not a generalized message broker or another execution engine.

## Tasks

- [ ] W2.1 Add normalized connection/actor/conversation/event/reply-address
  metadata. Carry it through run admission, persisted session provenance,
  decision prompts, chat history and selected-file delivery. Preserve legacy
  Telegram/Zalo keys and routes; add only necessary additive DB patches.
- [x] W2.2 Implement durable bounded admission and stable uniqueness keys.
  Persist before supported Slack event ACK, atomically link to a run and
  recover accepted-but-unlinked work. Use owner-bound claims/leases so a
  cancelled loser cannot settle another worker's admission or delivery.
- [ ] W2.3 Serialize ordinary run execution and final-result dispatch per conversation,
  independent of adapter callback scheduling. Exercise a slow first reply/file,
  a fast second run, queued latest messages and duplicate replays. Pending runs
  must not cause the dashboard to attach only to the newest run and hide the
  currently active one. Keep unrelated conversations concurrent.
  Exempt decision/Stop handling and in-run approval/question prompts from
  these barriers as specified in D05; a waiting run must remain resolvable.
- [ ] W2.4 Add explicit start/stop/status lifecycle for streaming adapters;
  bridge existing polling adapters without rewriting their transports.
  Registry reload must await old ownership release, settle workers correctly
  and never report ready solely because an instance exists.
- [ ] W2.5 Extend channel config/API/UI for platform-specific `gateway`/`socket`
  modes, readiness and token presence/update/clear semantics. Encrypt the
  separate Slack app token; prevent secrets in read projections, generic JSON,
  audit payloads, logs, diagnostics or crash reports. Verify bot/workspace
  identity before accepting events; detect duplicate listener ownership.
- [ ] W2.6 Reuse allow-list and deterministic decision services with thread-aware
  matching and current-config revalidation. Disclose group decision authority
  and require explicit access selection for new Discord/Slack setups. Preserve
  old policy semantics and test deny/open/restricted behavior separately.
- [ ] W2.7 Extend reply-address handling to decision notifications, text/files,
  scheduler destinations and chat-picker responses. Do not put a composite
  session key into an adapter's channel ID. Existing schedules remain unchanged;
  Slack channel-level schedule delivery requires an explicit allowed target.
- [ ] W2.8 Implement bounded admission cleanup/overload handling and visible
  failure outcomes. Recover on restart without replaying a linked agent run or
  auto-resending an uncertain result. Document event loss outside platform
  replay guarantees rather than claiming exactly once.
- [ ] W2.9 Verify old polling/webhook paths, shutdown, token rotation, revoked
  access, same-bot duplicate config and cross-agent/thread isolation.

## Verification

Use the same fake adapter seam for Discord and Slack, with a fake clock and
barriers at commit/ACK/run-link/send phases. Test restart from each phase,
local queue saturation, replay after completion and lease-owner cancellation.
Assert no media fetch/model call occurs for denied input.
With ordinary messages queued behind an awaiting-approval/question run,
deliver its prompt, resolve approve/reject/answer or Stop immediately through
the existing lifecycle, and prove no duplicate decision or new run results.

Browser-check Channels readiness/errors and dashboard history under consecutive
messages. Cover source-to-stream-to-persisted transitions and session switches;
the v0.2.8 poll merge is not proof that multiple in-flight messages render.

## Exit

A06-A10 plus regression evidence. W3/W4 consume the shared seam and must not
each implement a second admission queue, decision resolver or worker lifecycle.
