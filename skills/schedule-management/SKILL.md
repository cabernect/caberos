---
name: schedule-management
description: Use when the user asks to create, change, pause, resume, inspect, or remove a recurring or one-off scheduled task (cron, interval, or "at" time), or asks about scheduler timing, timezone, retries, overlap, or delivery of scheduled runs.
license: MIT
compatibility: CaberOS >= 0.2
allowed-tools: capabilities_search capabilities_load schedule_list schedule_get schedule_propose schedule_create schedule_update datetime_now
---

# Recurring schedules — discover, propose, create/update

Schedules run real work unattended, so the procedure is: discover the tools, infer or ask for the timezone, validate everything through `schedule_propose`, show that proposal, then perform the mutation. Never guess a config straight into a mutation tool.

## 1. Discover and load the schedule tools

Call `capabilities_search` with a query like `schedule cron recurring task`, then `capabilities_load` the ones you need: `schedule_list`, `schedule_get`, `schedule_propose`, and the matching mutation (`schedule_create` or `schedule_update`).

Approval expectations, so you can tell the user what to expect:
- Read-only (`schedule_list`, `schedule_get`, `schedule_propose`): no approval, persist nothing.
- `schedule_create` and `schedule_update`: require operator approval showing the exact normalized config — including pause (`enabled=false`) and resume (`enabled=true` on a paused schedule).

**Done when:** the tools you intend to use are loaded and you know which step will prompt for approval.

## 2. Establish the timezone — never silently default

Run `schedule_list` and look for an existing user-created schedule with the same target time. Reuse its `trigger.timezone` (an existing `0 9 * * *` / `Asia/Saigon` entry is strong evidence of the user's local zone). Cross-check with `datetime_now` when the current local date matters.

If there is no existing schedule to infer from, or the evidence conflicts, ask the user rather than picking a zone. Remember `schedule_list` excludes managed heartbeat projections, so a `managed: "heartbeat"` row tells you nothing about the user's location.

**Done when:** the IANA timezone is either supported by existing state or explicitly confirmed by the user, and you can say which.

## 3. Validate with `schedule_propose`

Call `schedule_propose` with `op` (`create` or `update`), `name`, `trigger`, `task_prompt`, `enabled`, `policies`, `auto_approve`. For `update` pass `schedule_id` and `expected_revision` — take the revision from `schedule_get` (`revision_number`), never reuse a stale one. If you omit `expected_revision` the proposal still works but is marked `revision_unverified` — prefer passing it. Pause is `op=update` with `enabled=false`; resume is `op=update` with `enabled=true` on a paused schedule — a resume proposal reports the `missed_window` (how much work the missed policy will materialize) before approval.

The proposal's `preview` field already shows the next fire instants in UTC with real offsets (`2026-12-04T09:00:00+07:00`) — quote them to the user and catch an inverted or mistyped cron before it reaches approval.

Known schema pitfall: `policies.failure.mode` accepts `no_retry` or `bounded_retry`. A plain `"retry"` is rejected with `policies.failure.mode must be no_retry|bounded_retry`. For bounded retries use `{mode: "bounded_retry", max_attempts: N, backoff_seconds: N}`. `missed` and `overlap` accept `skip` in observed use; if a value is rejected, read the returned `errors` array and re-propose rather than dropping the policy.

If `propose` returns `ok: false`, read the error carefully — it names the missing or wrong argument. Fix only the named errors and call it again; the tool persists nothing, so retrying is free. Do NOT retry an identical failing call.

**Done when:** `schedule_propose` returns `ok: true` with a `payload_hash`, an occurrence `preview`, and `readiness`.

## 4. Show the proposal, then commit

Summarize the normalized config to the user before the mutation: name, exact cron plus IANA timezone, next fire time in their local time, `task_prompt`, missed/overlap/retry policies, `auto_approve` scope, and the delivery note. Flag anything you inferred instead of being told (especially the timezone and any widened scope). For a resume, state the `missed_window` plainly.

Then call the matching mutation (`schedule_create` or `schedule_update`) with the `proposal` object **verbatim** — do not construct, trim, or recompute `payload_hash`, `preview`, or `readiness` yourself. Pass an `idempotency_key`; reuse the same key only for retries of the same proposal, and use a new key for a genuinely different config.

**Done when:** the mutation returns `ok: true` with a `schedule_id`, `revision_number`, and `next_fire_at`, and you have reported those.

## 5. Report honestly and name the assumptions

Confirm: what is live, when it next fires in local time, the task text, the policies, and where to see history (`/scheduler`, `schedules_url`).

Delivery is currently a dashboard notification linking to the run, with occurrence history at `/scheduler` — there is no external channel delivery. Do not promise email, chat, or SMS. If `auto_approve` is empty, say so: each run will pause for approval before acting outside plain reasoning.

Close by listing the assumptions you want confirmed — timezone source, task wording (leave a quoted task prompt verbatim unless asked to expand it), and retry policy — and offer to revise via `schedule_propose(update)` + `schedule_update` rather than creating a duplicate schedule.

**Done when:** the reply states only facts present in tool results, and every inferred value is presented as an assumption the user can change.

## Failure checks

- Creating a second schedule instead of updating an existing one — check `schedule_list` first.
- Hardcoding a timezone from memory rather than from `schedule_list` or the user.
- Claiming external delivery, or implying a scheduled run will complete a multi-step task unattended when no capabilities are auto-approved.
- Passing anything other than the exact returned proposal to a mutation tool, or reusing an `idempotency_key` for a different config.
- Omitting `expected_revision` on `schedule_propose(update)` or applying a stale one — re-read with `schedule_get` and re-propose.
- Retrying an identical failing `schedule_propose` call — the error names what's wrong; fix the argument instead.
