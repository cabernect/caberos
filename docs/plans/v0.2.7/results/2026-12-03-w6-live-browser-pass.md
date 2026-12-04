# W6 — Live Browser Pass (real dev DB, real model calls)

Date: 2026-12-03
Candidate: `feat/v0.2.7` @ `ce8c797`
Environment: consolidated worktree `foundation-agentos`; backend `:8082`,
frontend `:5173`; **real dev database** `backend/data/agentos.db` (post
v0.2.6→v0.2.7 `init_db` upgrade in place). Agent under test: `caber`
(deepseek-v4.1-flash via OpenRouter, `autonomy_mode=standard`).
Browser: Playwright MCP, desktop viewport; mobile 390px pass done earlier
on the same build against a DB copy.

This pass exercises W1/W2 decision UX and the W5 conversational
scheduling journey end-to-end with live model calls (~$0.02 total).

## 1. Approval gate — `browser_open` (W1/W2)

- Prompt: "Open https://example.com in the managed browser…"
- UI: tool-call card paused (`⏸`), approval card rendered
  "Wants to browser open", **"The run is paused until you decide.
  Approval required by policy. Expires 12:39 PM if unanswered."**,
  args shown (`https://example.com`), buttons Allow once / Always allow /
  Deny.
- Clicked **Allow once** → run resumed, `browser_open` executed.
- Managed browser hit a network error; agent reported the failure
  honestly instead of claiming success (invariant 3 held).
- DB evidence (`approval_requests`): `status=approved`,
  `decided_by=<operator>`, `gate_reason='operator_review'`,
  `deadline_at` populated. Follow-on `browser_extract`/`browser_act`
  audit rows `allowed=1, outcome=ok`.

## 2. Elicitation — `agent_ask_user` (W1/W2)

- Prompt asked the agent to use `agent_ask_user` (tea or coffee).
- UI: question card "Do you prefer tea or coffee?" +
  **"Expires 12:40 PM if unanswered"**; composer switched to
  "Or type your own answer…".
- Typed `tea` → run resumed → agent answered "Tea."
- DB evidence (`elicitation_requests`): `status=answered`,
  `responded_by=<operator>`, `deadline_at` + `wait_policy` populated.

## 3. Conversational scheduling — W5 full journey

Setup: schedule capabilities are opt-in. Settings → Capabilities showed
all 8 `schedule_*` tools as **"Not permitted"** (legacy all-tools grant
does not include them — W5.2 confirmed in UI). Granted on-demand via the
same UI control (schedule_list) and `PUT /api/agents/caber` for the
remaining seven (agent version 266).

Journey (single chat message):

> "Please create a schedule for me: every day at 9:00 AM (my local time)
> run a task that says \"daily check-in\". Use the schedule tools…"

Observed tool sequence in the run: `schedule_list` →
`capabilities_search`/`capabilities_load` (on-demand discovery) →
`schedule_preview` → `schedule_propose` → `schedule_create`.

- Agent inferred `Asia/Saigon` from the existing stock-check schedule
  and disclosed the assumption in its reply.
- `schedule_create` parked the run (`awaiting_approval`) with card
  "Wants to schedule create", arg `daily-checkin-create-1`,
  "Expires 12:48 PM if unanswered", Allow once / Always allow / Deny.
- DB: approval `status=approved`, `gate_reason='operator_review'`.
- DB `schedule_mutations` receipt (same transaction as the write):
  `op=create`, `idempotency_key='daily-checkin-create-1'`,
  `payload_hash=eed11da7…`, `schedule_id=4932466e-…`, `run_id` pinned.
- DB `schedules`: "Daily check-in", agent `caber`, enabled, rev 1,
  `next_fire_at=2026-12-04T09:00:00+07:00`.
- Tool result disclosed delivery honestly: dashboard notification +
  `/scheduler` link; **"No external channel delivery exists yet"**.
- Scheduler page renders the schedule: "Daily check-in · Caber · rev 1 ·
  Every day at 09:00 · Asia/Saigon · On · next Dec 4, 9:00 AM".
- Agent's closing message disclosed both assumptions (timezone, verbatim
  prompt) and that no capabilities were auto-approved.

## 4. Expected non-approval path (not a bypass)

`terminal` executed without a card because Caber's capability grant sets
`require_approval=false` for it — per-agent policy, not a mediation
bypass. Audit row recorded `allowed=1, outcome=ok`, `gate_reason=NULL`
which is correct: no gate was evaluated for an ungated grant.
Gated calls do carry provenance — `browser_open` and `schedule_create`
audit rows show `gate_reason='operator_review'`.

## 5. Console / stability

- 0 console errors during the pass. Historical `ERR_CONNECTION_REFUSED`/
`502` entries are from the backend restart window only.
- Settings page took ~10s post-restart (MCP/skills sync) — known
  startup cost, splash shown normally.

## Gaps / follow-ups

- Live expiry (deadline lapse → `expired`) not exercised — would need a
  ≥5 min wait; covered by fake-clock tests instead.
- Room-origin decision routing (W2.7) not exercised live; Rooms parity
  covered by stream tests.
- Test artifact left in dev DB: schedule "Daily check-in"
  (`4932466e-f1a2-465c-9841-a499df4090e5`), enabled, fires Dec 4 09:00
  +07:00 — pause/delete in Scheduler UI or ask the agent
  (`schedule_pause`) if unwanted.
