# W6 - Integrated Acceptance And Release Readiness

Status: in progress. W6.7 docs updated to implemented facts (README,
CHANGELOG `[0.2.7] — Unreleased`, TECHNICAL, CONTEXT glossary, AGENTS.md,
capabilities docs EN+VI, global-YOLO references corrected EN+VI). W6.8
source gates run on `feat/v0.2.7` @ `e933b34`+docs: ruff check/format clean,
pytest 2137 passed/4 skipped, eslint warnings-only, vitest 387 passed,
`npm run build` OK, `check-version.sh` OK (all 0.2.6 — bump is a W6.9
release-prep decision), `git diff --check` clean; website build blocked by
local Node v22.22.3 < required 22.23.4 (locale check passed).

W6.8 evidence added 2026-12-04 (candidate `5cf7bb3`+working tree):
- **Isolated QA instance**: fresh `AGENTOS_DB_PATH` backend on :8082 +
  Vite on :5174 (`VITE_API_PROXY`). Playwright pass: first-run login
  (admin/admin → must-change-password gate → skip), welcome modal,
  Today/Traces render, zero console errors. QA instances torn down after.
- **Packaged macOS backend smoke**: `scripts/build-gateway.sh` PyInstaller
  bundle built clean; `caberos-gateway` binary on :8083 with isolated data
  dir — honest port-conflict refusal on :8081 verified, fresh-DB boot,
  `/health` 200, `POST /api/auth/login` 200 (admin/admin seeded),
  `/api/agents` returns seeded agents. Windows runtime untested.
- **Upgrade rehearsal (W6.6, DB-level)**: packaged `caberos-gateway` booted
  against a copy of the real 162MB dev `agentos.db` (secret.key included)
  on :8083 — clean startup, no migration errors. Verified via API: login
  200, 9 agents + version history load, run detail 200, schedules intact
  (2 operator + 8 system-heartbeat rows correctly filtered), archived rows
  preserved. Only errors: MCP stdio `npx` unavailable in the smoke env
  (environmental, not a regression). Interactive UI pass on upgraded data
  not performed.
- Not yet run: full scripted interaction story on this candidate (W6.2–
  W6.5), version-tagged release build + `latest.json` (post-merge).
Depends on completed W1-W5 exits and W0 contracts. Owns integrated
A01-A25; primary A17-A18.

## Operator Outcome

One coherent experience from assigning work, through intervention/absence and
continuation, to future scheduled work and inspectable memory learning.

## Tasks

- [ ] W6.1 Freeze an isolated candidate with exact commit/tree, accepted memory
  patch and fixture/runtime versions. Leave unrelated working-tree edits out.
- [ ] W6.2 Run the full interaction story in direct chat and Rooms: routine
  progress, parallel mandatory decision, clarification, absence/reminder,
  answer or expiry, navigation/disconnect and explicit continuation.
- [ ] W6.3 Exercise Stop/deadline/response races, duplicate tabs/delivery,
  restart pending/after acceptance, and confirm no automatic effect replay.
- [ ] W6.4 Run create/edit/pause/resume schedule through chat, fire a scripted
  occurrence, inspect linked result, mandatory decision and missed-run behavior.
- [ ] W6.5 Run memory migration, next-run refresh, active snapshot, incremental
  close/retry and episodic retrieval across channels; inspect real revisions
  separately from model extraction proposals.
- [ ] W6.6 Upgrade synthetic v0.2.6 SQLite/Postgres databases; initialize twice.
  Preserve existing settings/agents/approvals/room history, schedules, files,
  workspace pins and memory evidence. Confirm no automatic new agents/jobs.
- [x] W6.7 Update README, changelog, technical reference, glossary, agent
  guidance and English/Vietnamese official docs to implemented facts.
- [ ] W6.8 Run source gates, real-browser UX/accessibility and packaged-backend
  smoke on supported hosts. Packaged GUI QA is not mandatory per the operator.
  Record unavailable platform evidence honestly; scope changes need consent.
- [ ] W6.9 Before release preparation, check product versions/lockfiles,
  dependency findings and release-note extraction. Use the release procedure;
  no tagging against an unnamed Unreleased section.

## Required Source Gates

```bash
# backend/
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run pytest -q

# frontend/
npm run lint
npm run test
npm run build

# frontend/src-tauri/ when affected
cargo test --locked

# website/ for the required bilingual docs
npm run build

# repository root
./scripts/check-version.sh
git diff --check
```

Select a runtime compatible with the checked-out dependency requirements.
Use `scripts/release-body.py` against the eventual named release section and
review its generated content before authorizing a tag. Host builds and source
tests are not proof of Windows/macOS runtime behavior.

## Release Evidence

- Every [matrix row](acceptance-matrix.md) links candidate-specific pass/fail/
  blocked evidence; no empty checkbox inferred from code existence.
- Record browser versions, widths, exact scripted provider modes, DB backend,
  race barriers, screenshots/logs and remaining warnings without secrets.
- Source tests for policy use real mediation, not prompt auto-resolution.
- Notification/side-effect capture stays local; no paid calls or customer-data
  migration. No replacement of the installed app or real dev database.
- CI verifies the accepted pushed sources, not just the developer's dirty tree.

## Exit

- [ ] All A01-A25 have results; no unresolved security/authorization blocker
  is described as passed.
- [ ] UI, effective policy, durable decision/action outcomes and memory agree.
- [ ] Bilingual documentation and scoped regressions pass.
- [ ] Version/lockfile/changelog consistency is checked during release prep.
- [ ] Operator approves any remaining platform/scope exception explicitly.

This document authorizes neither commits/pushes nor tag/publication or history
rewrites. Obtain approval for those actions separately.
