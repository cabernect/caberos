# W4 - Release And Upgrade Hardening

Status: planned. Depends on W0 isolation fixtures. Owns A13-A14.

## Tasks

- [ ] W4.1 Review deferred #127 (`fix/version-scripts-uv-lock`). Make bump
  tooling preflight required dependencies before editing manifests; missing
  tooling must not silently leave a partial "successful" bump.
- [ ] W4.2 Keep editable backend package and tracked npm/Rust package lock
  versions consistent without unrelated dependency upgrades. Version checking
  must reject mismatched/missing/unparsable relevant package entries, not just
  print a warning or omit the lock from comparison.
- [ ] W4.3 Add isolated temporary-fixture checks: valid bump/check, stale lock,
  missing package entry, malformed file and missing required tool. Never
  mutate real release manifests just to test failure paths.
- [ ] W4.4 Generate a synthetic v0.2.7 fixture using the actual released tag,
  with agents/config versions, channel settings, schedules/revisions, memory,
  histories and pending/terminal decisions. Use fake credentials and inert jobs.
  Document any supported v0.2.6 skip-version case separately.
- [ ] W4.5 Enforce no real outbound access before starting the candidate.
  Disable/stub workers as needed but retain independent egress blocking so
  missed startup paths cannot contact providers, OAuth, channels or MCP.
- [ ] W4.6 If snapshotting a running SQLite database, use the backup API.
  Verify a committed WAL-resident sentinel survives the snapshot. Keep source
  DB immutable to the test and record fixture digest/schema provenance.
- [ ] W4.7 Boot candidate on the fixture, verify counts/identities/revisions,
  readable agent/run/memory data, schedule policies and decision reconciliation.
  Existing schedules remain local-only; no paired decision authority appears.
- [ ] W4.8 Run packaged macOS/Windows startup/read checks where environments
  are available, and website build with supported Node. Record unavailable
  environments as blocked, not inferred pass.
- [ ] W4.9 Shorten desktop update polling from 4 hours to 1 hour. The source
  interval is changed; candidate verification remains open. Preserve the
  3-second startup check, web-mode no-op, timer cleanup and shared updater
  deduplication/install-state protections.

## Exit

Version drift is caught before publication. A genuine baseline upgrades with
expected state preserved and zero real egress. No real operator DB passwords,
credentials or schedules are modified; retained fixture files contain no live
secrets. Desktop update checks run hourly after the existing startup check.
