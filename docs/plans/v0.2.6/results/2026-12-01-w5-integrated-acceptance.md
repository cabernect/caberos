# v0.2.6 W5 integrated acceptance record

Date: 2026-12-01.
Candidate: isolated snapshot of `feat/v0.2.6` equivalent to `8498c15` for the
Rooms scope (exported before `a53a8f6`/`8498c15` were committed; both fixes were
applied to the snapshot and main worktree identically).
Snapshot root: `/var/folders/dk/nqq2jtks7z1gdtns__rk3hx00000gp/T/caberos-v026-w5-ljk2d47h`.
Unrelated memory-layer and post-run trace changes were excluded from the
candidate and remain uncommitted in the main worktree.

## Environment

- Backend gateway `127.0.0.1:18081`, Vite dev `127.0.0.1:15173`, deterministic
  lifecycle provider `127.0.0.1:18001`, files provider `127.0.0.1:18002`.
- Disposable PostgreSQL 16 on `127.0.0.1:55432` (socket
  `/tmp/caberos-w5-pg-ai9clxu3`) for upgrade coverage; SQLite for the rest.
- Packaged macOS QA bundle `com.caberos.qa.v026`, gateway binary run directly on
  `127.0.0.1:51999` against `~/Library/Application Support/com.caberos.qa.v026`.
  The installed `/Applications/CaberOS.app` holds the fixed gateway port 51718,
  so the QA app shell and the installed app could not run simultaneously; the
  packaged-backend smoke used the bundled gateway binary with the same
  environment contract the Tauri shell sets (`AGENTOS_*` data-dir vars).

## A18 - Upgrade and regressions: local pass

- Legacy v0.2.5 fixture (`make_legacy_fixture.py`, `legacy/` snapshot) upgraded
  on SQLite: additive/idempotent init, preserved sessions/runs, workspace pins,
  artifact bytes, approvals, memory and schedules; room creation issues no
  model run (`evidence/upgrade.log`, `evidence/postgres-upgrade.json`).
- Same fixture on disposable Postgres 16: init twice, same preservation
  assertions pass (`evidence/postgres-upgrade.log`, `postgres.log`).
- Full candidate suite: backend 2,078 passed / 4 skipped (live-sandbox skips
  recorded, not counted as enforcement evidence); frontend 376 passed;
  Rust `cargo test --locked` 4 passed; Ruff check/format, ESLint and Vite
  production build pass (`evidence/backend-full.log`, `frontend-test.log`,
  `frontend-lint.log`, `frontend-build.log`, `cargo-test.log`).
- `react-router` patched to 7.18.5 for the GitHub advisory plus two newer
  router advisories found on re-audit; manifests/lockfiles carry 0.2.6,
  committed as `20e5874`.

## A19 - Integrated room UX: local pass

Real-browser pass on the candidate dev stack (`evidence/browser-*.json`,
`mobile-accessibility.png`, `mobile-mention.png`, `order-desktop.png`,
`recovery-desktop.png`):

- Room dashboard and detail: create/rename/archive, avatar-triggered edit
  dialog (avatar upload/remove, name, description), member management.
- Composer: `@` mention picker, `@Everyone` fan-out, IME composition, keyboard
  selection, narrow-width (375px) layout with no horizontal overflow, all
  buttons exposed with accessible names, Jump-to-latest.
- Defect found and fixed during this pass: Escape on the mention listbox
  reopened it on keyup; suppression added and committed as `a53a8f6`.
- Multi-recipient assignment: independent streaming cards under the triggering
  message, submitted recipient order retained regardless of completion;
  manual handoff delivered frozen v1 bytes byte-identical while the source
  file later changed, and the recipient could not read the source agent's
  private sibling file.
- Lifecycle controls: stop, completed, failed and retry paths exercised;
  retry produces a `kind="retry"` message linked by `retry_of_message_id`;
  retry-of-retry completed. A held retry hit the 60s model-stream idle
  timeout: partial output and a friendly-timeout assistant message both
  persisted — verified not a defect.
- Recovery: SIGKILL restart (true crash, after a SIGTERM false negative where
  the old gateway stayed alive ~60s) marked both running invocations
  `interrupted` with "Gateway restarted — run was interrupted" and preserved
  checkpoint text; `reconcile_invocations` synced Run rows at startup; retried
  invocations resumed. SSE `Last-Event-ID` replay and keepalive verified
  (`evidence/sse-reconnect.json`, `browser-recovery-*.json`).
- Trace navigation defect found and fixed: room runs had no room origin, so
  "Open in chat" routed to the private agent conversation; room links added
  and committed as `8498c15`.

## A20 - Packaged, docs and release gates: partial

- Packaged macOS backend smoke (`native_smoke.py` adapted to port 51999,
  `evidence/native-before-restart.json`, `native-after-restart.json`;
  `CaberOS QA.app` gateway bound the fixed port 51718 once the installed app
  was quit, serving the `com.caberos.qa.v026` data dir):
  admin login, agent reconfiguration, room create, description edit, avatar
  upload, member add, file upload with byte-identical preview/raw, note post
  with zero model calls (provider counters unchanged), dual-recipient
  assignment completed (researcher held then released, writer independent),
  SIGKILL restart with room/files/messages state identical, archive to
  `status=archived`. Pass for the packaged gateway. The app GUI was opened
  and rendered the login screen, but full GUI interaction was descoped by the
  operator: real-browser evidence is accepted as sufficient for the UI and
  the packaged backend is covered by the smoke above.
- Docs: README, changelog, technical reference and English/Vietnamese Rooms
  guides validated — see [documentation record](2026-12-01-documentation.md).
- Windows runtime: **not run** — no Windows host available; remains blocked,
  not a pass.
- Version/lockfile commit: manifests bumped to 0.2.6 and `react-router`
  patched to 7.18.5, committed as `20e5874` after verifying the manifest diffs
  contained only version/dependency changes.
- CI on the pushed branch: not yet run for `a53a8f6`/`8498c15` (branch was
  pushed at `5e43e37`).

## Limitations

- Packaged evidence covers the bundled gateway binary; the Tauri window was
  verified to launch and render, and GUI interaction was descoped by the
  operator in favour of the real-browser evidence.
- Windows packaged/runtime acceptance remains open.
- The 0.2.6 version bump and `react-router` 7.18.5 lockfile changes are
  committed (`20e5874`) but not yet pushed; CI has not run on them.
- Memory-layer refactor and Traces post-run output remain uncommitted by
  design and are outside this record.
