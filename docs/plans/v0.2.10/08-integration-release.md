# W8 - Integrated Verification, Docs And Release

Status: planned. Depends on W1-W7. Owns A22-A24 and matrix reconciliation.

## Tasks

- [ ] W8.1 Freeze candidate SHA/tree, dependency versions and support matrix.
  Inventory every A01-A29 requirement and link workstream evidence. Resolve
  changes to scope explicitly; no silent deferral of Slack/Discord live gates.
- [ ] W8.2 Verify builder end-to-end in the browser: discovery, proposal
  review, rejection, expired/tampered approval, one creation under retries,
  handoff, permission enforcement and existing custom-builder upgrade path.
  Verify the refreshed default AgentBuilder config and governed skill on a
  fresh install and v0.2.9 upgrade, including accepted/declined changes,
  custom-setting/history preservation and idempotent repeated setup.
- [ ] W8.3 Verify Discord and Slack live stories using the application, not
  ad hoc API sends. Include deny/allow, media both ways, approvals/questions,
  disconnect/resume, rapid messages, same conversation delivery order, thread
  isolation and scheduled channel delivery. Ask before real sends/paid calls.
  Queue ordinary messages behind a waiting run and prove approval/question
  prompts, approve/reject/answer replies and Stop are not blocked by the queue.
- [ ] W8.4 Browser-check Channels status/secret edit forms, chat streaming and
  queued runs, Settings deep-link, dismissed update progress/ready state, and
  session retry status on desktop/mobile layouts. Record console errors.
- [ ] W8.5 Upgrade the genuine v0.2.9 synthetic fixture under blocked egress.
  Verify agents/versions/grants/workspaces, secrets, sessions/summary coverage,
  memory, schedules/destinations, decisions and receipts survive. New fields
  have safe defaults; existing configs do not start new Gateway/Socket
  listeners or gain creation/desktop authority. Older v0.2.8 fixtures are
  optional additional coverage, not a substitute for the released baseline.
- [ ] W8.6 Run backend lint/format/tests, frontend lint/build/tests, website
  locale/check/build, dependency audit and CodeQL. Record command exit codes
  without masking them through shell pipelines. Investigate new warnings and
  distinguish pre-existing warnings from new failures.
- [ ] W8.7 Build and exercise supported desktop packages (macOS and Windows)
  and Docker/source deployment. Verify SDK imports, packaged TLS/proxy trust,
  reconnect/shutdown, secret storage and update/restart. Confirm no duplicate
  listeners after gateway supervisor restart. Record unsupported platform
  evidence honestly rather than equating a source pass with package support.
  Include W6 drag-to-chat and W7 native computer-use evidence on its agreed
  support matrix: cross-workspace drag rejection and unchanged OS attachments;
  desktop permission denial/revocation, self-authorization prevention, Stop
  and cleanup after normal and failed runs.
- [ ] W8.8 Update EN/VI creation, channel and troubleshooting guides plus
  TECHNICAL, AGENTS, PRODUCT, README and CHANGELOG. Document Discord intents,
  Slack tokens/scopes/thread behavior, group-channel authority, transport
  limitations, budget semantics and session retry behavior. Replace stale
  "Discord slash commands work" claims; do not promise unimplemented HTTP
  interaction verification.
  Include the computer-use skill, desktop grants, screen/text disclosure,
  OS permissions and actual platform/display limitations.
- [ ] W8.9 Final review and approval: version bump/check through repository
  scripts, release PR, CI/security checks, merge, then separately approved
  tag on the merged commit. Never tag the feature branch early. Verify release
  artifacts/signatures/updater manifest and publication before claiming release.

## Required Gates

```bash
# backend/
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run pytest -q

# frontend/
npm run lint
npm run build
npm run test

# website/ (supported Node version)
npm run build

# repository root
./scripts/check-version.sh
```

Check current CI/release workflows for additional required commands. Security
alerts must be reviewed by full data flow; do not dismiss custom sanitizer
findings automatically. No version changes are part of writing these plans.

## Evidence Format

Each `test_result/<date>-<workstream>-<topic>.md` records:

- Candidate SHA/tag plus dirty diff identity; OS/runtime/package versions.
- Fixture origin and how real egress, schedulers and credentials were isolated.
- Exact commands, exit codes and observed results; link automated test names.
- Browser/live artifacts with secrets and private content redacted.
- Supported platform/mode and inspected paths; blocked/skipped cases and why.
- Acceptance IDs established, failures, residual limits and explicit deferrals.

States: Planned, In Progress, Pass, Fail, Blocked, Explicitly Deferred.
Only candidate-specific evidence changes Planned to Pass. Prior v0.2.8 test
totals, mocked protocol tests and real live round-trips are different evidence.
