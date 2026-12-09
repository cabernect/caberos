# W5 - Integration, Documentation And Release Readiness

Status: planned. Depends on W1-W4 and W6 exits. Owns A15 and integrated
A01-A14/A16-A19.

## Tasks

- [ ] W5.1 Freeze candidate commit/tree, supported adapter/mode matrix,
  fixture versions and explicitly deferred scope. Use isolated ports/data.
- [ ] W5.2 Browser story: create schedule without destination, confirm, run
  with fake model, read result and existing notification; zero external sends.
- [ ] W5.3 Browser/adapter story: confirm destination, finish report, observe
  failed delivery, recover and retry delivery only. Repeat with an uncertain
  send, restart, revoked destination and oversized multipart output.
- [ ] W5.4 Text story: paired operator answers Q3, then approves A7; wrong
  sender and stale reply are rejected. Race a dashboard rejection against a
  channel approval and verify one side effect at most.
- [ ] W5.5 Memory story: close session, inspect actual persisted contribution,
  correct/revoke in agent settings and inspect a new run's recall. Check
  failed/no-change/legacy cases and scope filters.
- [ ] W5.6 Execute W4 upgrade fixtures on the exact candidate. Verify no
  new external destination, implicit pairing, grant changes or live egress.
- [ ] W5.7 Update README/CHANGELOG/TECHNICAL/AGENTS as applicable and EN/VI
  user docs for scheduling destinations, text commands/pairing, supported
  channel limitations, memory views and upgrade behavior. Keep examples aligned.
- [ ] W5.8 Run repo lint/format/test/build/version gates, UI browser checks,
  website build and packaged checks. Record actual commands/results/candidate,
  not earlier releases' counts. All matrix rows need evidence or explicit deferral.
- [ ] W5.9 Only after operator approval: version/lock bump, commit/PR,
  candidate checks, merge/tag/publication and verify release workflow/artifacts.
  A green tag push is not proof the release artifacts finished building.
- [ ] W5.10 Media story: Telegram photo/document input through normal attachment
  handling, selected generated output returned to its originating chat, then
  explicitly configured scheduled file delivery. Use fake transport/model;
  verify partial failure, uncertainty and resend of identical retained bytes.
  Record per-adapter support and operator-run live-check limitations.
- [x] W5.11 Focused EN/VI landing-page polish: playable hero with three sample
  tasks, allow/deny outcomes, an accessible sample viewer and shared scroll/
  activity surfaces. Outdated screenshots are removed; the original product
  film remains separately accessible from the hero. Prepared illustrative
  content makes no model calls or real tool executions.
  Compact mobile navigation, editorial sections and reduced-motion behavior
  remain. Website evidence is separate from release gates:
  `test_result/2026-12-08-interactive-landing.md`.

## Evidence Format

Create results records only after execution, containing:

- Candidate commit plus dirty patch/tree identity, OS/runtime/tool versions.
- Fixture origin and checksum; exact command or reproducible browser steps.
- Expected versus observed state, assertions and relevant receipt identities.
- No-secret logs/screenshots, limitations, failures and follow-up ownership.

Live provider calls/channel sends require separate explicit approval; local
fake transports can verify deterministic behavior without contacting users.
