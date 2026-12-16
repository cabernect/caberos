# HANDOFF - v0.2.10 W2 channel foundation

Branch: `feat/channels-w2` (rebased onto main after PR #132 merged).
Plan spec: `docs/plans/v0.2.10/02-channel-foundation.md`.
Start a session with: "Continue v0.2.10 W2 on branch feat/channels-w2 -
read HANDOFF.md first, use ponytail."

## Done and committed

- W0.3/W0.5 audits in `docs/plans/v0.2.10/00-contracts-fixtures.md` — concrete
  baseline symbols (fire-and-forget crash windows, registry hardcoding
  `connected: True`, racing `session_locks` acquisition) and the fixed
  admission schema.
- `backend/src/agentos/models/channel_admission.py` — `channel_admissions`
  table per the W0.5 decisions (dedup_key unique, lease_owner/lease_expires_at,
  states accepted/processing/run_linked/completed/failed/uncertain/
  consumed_decision).
- `backend/src/agentos/channels/admission.py` — the engine: `admit` (caps
  100/conversation, 1000 global), `claim_next` (FIFO by created_at + lease),
  `settle` (owner-checked), `drain_conversation` (the lane: revalidate access
  -> materialize media -> start_run -> link -> await -> deliver -> terminal),
  `recover_interrupted` + `prune_tombstones` (wired in `main.py` before
  `load_all_channels`), lane lifecycle race closed (no pop-in-finally,
  2s grace re-check).
- Ingress rewired: `telegram.py:_process_update`, `zalo_bot.py` same shape,
  `api/channels.py` webhook receiver now ACKs after the admission commit
  instead of fire-and-forget. `Channel.channel_config_id` threaded through
  the registry for connection identity.
- 15 tests in `backend/tests/test_channel_admission.py`; channel tests green.

## Key decisions to not relitigate

- Run linkage: serialized per-conversation execution makes adoption
  unambiguous; crash between run start and link commit is the accepted tiny
  window — recovery marks run_linked rows uncertain, never re-runs.
- Decisions never enter admission — adapters resolve them pre-admission,
  which IS the D05 bypass. What remains is thread-aware matching (W2.6).
- Webhook ACKs after admission commit — platform retries dedup via the
  dedup key; overload returns 503 before ACK (documented loss, not silent).

## Next in order

1. W2.3 tail: decision-bypass proof test (waiting run + queued ordinary
   messages — resolve immediately, no duplicate decision/new run) and the
   dashboard in-flight visibility check (pending runs must not hide the
   active one — see spec).
2. W2.4 lifecycle states — replace `connected: True` with real states;
   ready requires handshake; reload awaits old ownership release.
3. W2.1 thread/reply-address metadata — actor_id already captured in
   admissions; thread model lands with D03 conversation_key extension
   (adapters canonicalize; telegram keys must not change).
4. W2.5-W2.9 per the spec tasks; verification per the exit criteria —
   the fake adapter seam should reuse `tests/test_channel_admission.py`'s
   `_FakeChannel` pattern.

## Gotchas

- `admit_and_drain` awaits only the admission commit, not the lane.
- Payload json caps at 8000 chars; never media bytes (remote refs only).
- `_drain_tasks` entries linger per conversation key by design (race fix).
