# v0.2.8 Acceptance Verification — 2026-12-08

Independent verification of `feat/v0.2.8` against the
[acceptance matrix](../acceptance-matrix.md). Candidate: the `feat/v0.2.8`
working tree at the time of the run; the runtime edits were subsequently
committed on this branch. Environment: live main instance —
backend `:8081`, frontend `:5173`, real `backend/data/agentos.db`.
Playwright-driven UI checks; in-process Python probes for decision-parser
boundaries; direct sqlite reads for state assertions. Unit run:
`pytest tests/test_delivery_decisions.py` → **26/26 pass**.

Scope note: no real external sends were performed. Delivery paths were
verified through recorded outcomes, guaranteed-failed revalidation, and
existing live evidence (a real `sent` delivery and a real
`telegram:`-attributed approval both already exist in the DB).

Post-verification note: the working tree was committed on `feat/v0.2.8`, and
the channel decision surface was subsequently redesigned in `cdc7989`.
Decision authority now follows inbound chat access and `decision_chat_ids`
was removed, so D1 below is superseded rather than current behavior. D2/D3
and the A14/A15 gaps remain as recorded unless separately retested.

## A01–A05 Scheduled result delivery — PASS

| Check | Result |
|---|---|
| Destination validation (create) | **6/6 paths verified live**: foreign channel → 400; nonexistent id → 400; chat outside `allowed_chat_ids` → 400 "delivery never targets unlisted chats"; missing keys → 400; non-dict → 422; valid same-agent+listed → created |
| Exact authorized destination | Occurrence `19bac035`: `completed` + `delivery_status: sent` — real Telegram delivery Dec 7, receipt tied to occurrence |
| No destination stays local | Occurrence `37e9d254` on a *pre-destination revision* → `delivery_status: null`, zero send attempts — destination is **revision-bound**, absent fields normalize local-only |
| Changes need consent | Duplicates arm `enabled=false` (deliberate act, code-verified); validation runs on every create/update |
| Retry never reruns | `POST /occurrences/{id}/redeliver` calls `_deliver_result` only — no `run_agent`. Verified live: redeliver under disabled channel updated outcome without creating any run |
| Revocation blocks delivery | Disabled caber's telegram channel → redeliver → `delivery_status: failed`, "destination channel is disabled or no longer valid", **no send attempted** (early return before adapter) |
| Honest outcomes | `sent`/`failed`/`uncertain` states; transport exception → `uncertain` (provider may have accepted); empty output → "run produced no result text"; 3900-char bound; missed runs → honest `skipped_missed` row "4 occurrence(s) missed while inactive" |
| Occurrence UI | Execution vs delivery shown separately: `delivered` badge on sent run, none on pre-destination run, cancelled runs carry no delivery |

Redeliver guards: no-destination → 400, nonexistent → 404, guards
non-completed/non-recorded occurrences. Partial: concurrent-worker
double-send and restart-mid-send paths exist in code (`uncertain`
records honestly) but were not stress-tested.

## A06–A09 Channel HITL — PASS with defects

| Check | Result |
|---|---|
| Approve/answer by text | **Live evidence**: approval `038759bc` has `decided_by=telegram:8639206454` — real channel resolution Dec 7. Shared `decision_lifecycle` + waiter registries used by both surfaces |
| Parser boundaries (12 in-process probes) | Ordinary text → `None` (falls to model); wrong chat → "cannot send decisions"; already-approved/rejected/answered → honest recorded status; unknown hex ref → "No approval matching"; `approve <ref> junk` → Usage error; `answer <ref>` bare → Usage error; no channel/disabled → refused |
| Ordering | `maybe_reply_chatid` (pre-allowlist, echoes sender's own id only) → allow-list drop → `maybe_handle_decision` → **then** model dispatch |
| Actor/authority | `actor = platform:chat_id`; ambiguity → "reply with more characters"; pending-only resolution; no-live-waiter → honest "the run is gone"; `retry_locked_transaction` for races |
| Policies distinct | `approval_policy` untouched by decision transport; `deny`/`operator`/`auto_approve` unchanged; answer never grants approval |
| Adapter matrix | **telegram + zalo_bot** wired; **discord + zalo_oa unwired** — decision commands there pass to the model as ordinary chat with no explicit unsupported signal |

### Defects

- **D1 (medium): `decision_chat_ids` is dead.** Channels UI exposes a
  "Decision replies" section + `updateChannel({decision_chat_ids})`, and
  both docs locales + the commit message describe it as a separate list —
  but `ChannelUpdate` has no such field, the serializer never returns it,
  and PATCH silently drops it (verified live: 200 + no state change).
  Actual authority = `allowed_chat_ids` (by design per api/channels.py
  comment). The UI section always shows "No chat can approve" and
  linking no-ops. Docs/UI claim a feature that doesn't exist.
- **D2 (minor): grammar edge.** Non-hex refs (`answer zzzzzzzz`),
  uppercase verbs (`APPROVE`), and bare `approve` don't match
  `_COMMAND_RE` → fall through to a normal agent run rather than bounded
  "unknown-reference" help. Spec A07 wants deterministic help for
  malformed commands; hex-but-unknown refs do get help.
- **D3 (note): in-memory update dedup.** Telegram `_last_update_id` is
  monotonic in-memory only; post-restart unconfirmed updates can replay —
  decision replays land harmlessly ("already approved") but ordinary chat
  can double-run after a mid-flight restart.

## A10–A12 Memory views — PASS

- `GET /{agent}/memory/entries`: scoped listing, `contact_id`/`status`
  filters, cap 200, provenance fields (`source_refs`, `cited_session_ids`,
  `corrected_by/at`, `revoked_at`, `revision`).
- **Foreign scope**: caber entry under test-agent path → **404** ✓
- `PATCH` correct: optimistic concurrency — wrong `expected_revision` →
  409 `revision_conflict` w/ current revision; operator attribution.
- `POST /undo` revoke: sets `revoked_at`, **idempotent** (re-undo → 200),
  revoked → correct → 409 "cannot be corrected". Revoked rows excluded
  from recall/search (`revoked_at IS NULL` filters in recall.py,
  auto_extract.py) — verified in query layer + live.
- UI: Settings "Learned entries" (active vs revoked split, honest copy —
  "original conversation and notebook revisions are kept", no
  forget-everywhere promise); Conversation "What this session learned"
  banner.
- `GET /{agent}/sessions/{id}/learning`: honest `learning_state`
  vocabulary — verified `completed` (real summary + receipts) and
  `not_recorded` (legacy). `pending_close`/`still_learning`/`failed`/
  `no_changes` code-verified. Contributions = source-cited entries only;
  multi-session citation shown per session without exclusive ownership.
- Note: undo is revoke-only — no un-revoke path exists (designed; UI copy
  is honest about it). A real entry briefly revoked during testing was
  restored via DB.

## A13–A14 Release hardening — A13 PASS / A14 not built

- `scripts/check-version.sh`: all six manifests agree at **0.2.7**;
  mutating `website/package.json` → `9.9.9` produced "❌ Version drift
  detected!" + exit 1, then reverted byte-exact. `backend/uv.lock` drift
  covered (the class of bug fixed by `842491b`). No-python → exit 1.
- **A14 not implemented**: no tagged-baseline fixture, WAL snapshot, or
  boot-on-fixture verification exists (W4.4–W4.8 tasks open). Recorded
  honestly as planned — no evidence claimed.

## A15 Integrated UX / docs — PASS (partial)

- EN + VI docs updated together: `channels.mdx` (Decision replies),
  `scheduler.mdx` (result destination), `memory.mdx` (learned entries) —
  though the `decision_chat_ids` docs text describes the dead feature (D1).
- `UpdateChecker` poll 4h → **1h** (hourly desktop checks).
- UI surfaces verified: Scheduler destination picker + occurrence badges +
  Resend; Channels decision-replies card (non-functional, see D1);
  Settings learned entries; session learning banner.
- Website/package/release artifact gates not exercised.

## Verdict

**A01–A13 verified against live evidence; A14 not built (honestly open);
A15 partial.** One medium defect (D1 dead `decision_chat_ids` UI/docs —
either implement the field or remove the UI+docs section), one minor
parser-gap (D2), one restart-replay note (D3). The core v0.2.8 mechanics —
revision-bound delivery, honest outcomes, shared decision lifecycle,
scoped memory views — all hold up.

## Cleanup

Probe schedule `w28-probe` deleted (archived, disabled). Caber telegram
channel re-enabled. Occurrence `19bac035` restored to `sent`. Memory entry
`7d1709f8` un-revoked. `website/package.json` restored byte-exact. No
residual seeded rows. `git status` modifications pre-date this session.
