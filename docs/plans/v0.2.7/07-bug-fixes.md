# W7 — Bug Fixes

Status: W7.1, W7.2, W7.4, W7.5, W7.6 fixed; W7.3 resolved outside W7.
Work deferred by operator instruction: finish all Ws first so the flow runs
properly, then fix these. Bugs discovered live during W6 QA are also
collected here.

## In scope

### W7.1 Context-window input budget reserves the capability ceiling — FIXED
Confirmed live. `resolve_input_budget` (`providers/catalog_policy.py`)
computed `input_budget = context_window - reserve` where `reserve` fell back
to the catalog's `max_output_tokens` — the model's theoretical output ceiling,
not a per-call output budget. Observed: `deepseek-v4.1-flash` (context
1,048,576, catalog output ceiling 384,000) yielded `max_context_tokens`
664,576 on runs. Fix: `reserve = model.max_tokens` when configured, else
`DEFAULT_OUTPUT_RESERVE` (8,192) capped by the catalog ceiling only when the
ceiling is genuinely smaller — never the ceiling itself. Regression:
`test_catalog_output_ceiling_never_starves_the_input_budget`; the stale
compaction-budget expectation in `test_call_accounting_glue.py` was updated
to the corrected semantics. `context_budget_source`/`output_reserve`
provenance unchanged.

### W7.2 Image generation params (aspect ratio / resolution) — FIXED
Operator report: the agent could not pass aspect ratio or resolution itself.
Decision (operator): no per-model-family mapping — providers clamp the
normalized enum. `image_generate`/`image_edit` accept optional per-call
`aspect_ratio` (full OpenRouter enum), `resolution` (tier: 512–8K), `size`
(explicit pixels — authoritative, cannot mix with tier/ratio) and `quality`
(low–max). All forward on the OpenRouter `/images` path; pinned binding
options (size/resolution/quality) are operator policy and win — a pinned
pixel size suppresses every composition arg, a pinned resolution tier
suppresses agent resolution/size but composes with aspect_ratio. Off-enum
values and illegal combos are honest pre-dispatch errors. Also fixed:
provider failures surfaced only `RuntimeError` — the tool error now carries
the exception detail (HTTP status/body excerpt, 300 chars); and the
OpenRouter path previously dropped the binding `format` (now mapped to
`output_format`). `format` stays operator-set via the binding.

### W7.3 "Jump to latest" issues — RESOLVED OUTSIDE W7
Operator confirmed fixed (v0.2.6/v0.2.7 work absorbed both the workspace-panel
overlap and the Room vs Agent chat behavior differences). No action needed.

### W7.4 Remove global YOLO — FIXED (removal, not deprecation)
Global `settings.yolo_mode` predated per-agent YOLO and silently widened
authority installation-wide. Removed entirely: the `Settings` field +
overlay whitelist entry (a persisted `yolo_mode` key is now ignored on
load), `GET`/`PUT /api/settings/yolo`, the `AGENTOS_YOLO_MODE` env var,
the mediator's `settings.yolo_mode or` bypass, and all FE references
(`getYoloMode`/`setYoloMode`, `globalYolo` state, the "forced on" advisory,
`yoloLocked`/picker `disabled` props, override tests). Per-agent
`AgentConfig.yolo_mode` is unchanged and remains the only bypass; docs
(EN+VI), README, SECURITY.md, docker-compose and `.env.docker.example`
updated.

### W7.5 Scheduled-run SSE 404 — approval cards unreachable — FIXED
Confirmed live. `scheduler._execute` called `run_agent` directly without a
`RunContext`, so `GET /api/chat/{agent}/runs/{id}/events` returned 404 for
every schedule/heartbeat run. Pending approvals existed in the DB and
`needs_you` linked to the session, but the chat could never render the
`pending_approval` card — operator saw "Approval required" with no way to
decide (1,300+ logged 404s). Fix: `_execute` now registers a `RunContext`
with buffered pre-`run_started` events, status tracking and the same 60s
cleanup as chat runs. Verified: scheduler tests 52 passed; live
`test-run` on "Daily check-in" → `/events` returns 200. Runs already parked
before the fix have no event callback and can only be decided via API —
startup reconcile interrupts them honestly on restart.

### W7.6 Runtime install progress % hidden — FIXED
`RuntimeInstallDialog` computes % only when `plan.total_download_bytes` is
set; the backend nulls the total if ANY selected dep lacks `download_bytes`.
The nodejs recipes declared `null` on all four platforms, so any install
including Node showed no percentage. Pinned real Content-Length values from
nodejs.org (darwin-arm64 52,909,993; darwin-x64 54,203,979; windows-arm64
33,679,608; windows-x64 37,618,919). Phase state (downloading/extracting/
verifying/activating + current_dep) already flowed via `job.state`; % now
renders for node-inclusive plans. Runtime/installer tests: 96 passed.

## Out of scope

- Composer-scoped autonomy mode picker (Standard/Delegated/YOLO per run) —
  a feature with security semantics, candidate for v0.2.8, not a bug fix.
- Per-agent or per-kind HITL timeout — feature, not a bug.

## Acceptance additions

Each fix gets a failing reproduction (test or documented manual repro) before
the fix lands, and a regression test after. Update the acceptance matrix with
W7 rows when fixes are implemented.
