# W5 - Integration, Acceptance And Release

Status: in progress; integrated local acceptance recorded below.
Windows runtime acceptance remains open; packaged GUI interaction was descoped by the operator; the version/lockfile bump is committed.
Dependencies: required exits of W0-W4.
Acceptance: all A01-A20 integrated; primary owner of A18-A20.
No commit, push, paid provider QA or release is authorized by this document.

## Recorded Local Inputs

- [W4 local evidence](results/2026-11-27-w4-local.md): source-mode snapshots,
  file controls, SQLite initialization/restart, full backend/frontend
  regressions and narrow-width browser behavior pass locally.
- [Expanded W3 UI](results/2026-11-27-w3-mentions-local.md): `@` member
  picker, `@Everyone` fan-out, composer auto-grow and Jump-to-latest pass
  locally; include them in the integrated room UX pass.
- [Rooms-only source checks](results/2026-12-01-rooms-staged-validation.md)
  and [collaboration follow-up](results/2026-12-01-collaboration-followup.md)
  pass against isolated staged snapshots.
- [Documentation validation](results/2026-12-01-documentation.md): README,
  changelog, technical reference and bilingual Rooms guide updated. The website
  passes locale coverage (30 pages per locale), Astro diagnostics and the
  65-page static build on an existing Node 22.23.4 runtime. Node v22.22.3 on the
  default PATH remains too old; select the compatible runtime explicitly.
- These inputs are not complete A18-A20 evidence or packaged/platform approval.
- [W5 integrated acceptance](results/2026-12-01-w5-integrated-acceptance.md):
  A18 upgrade/regression (SQLite + Postgres) and A19 real-browser UX pass;
  packaged macOS backend smoke passes; Windows runtime blocked; version
  committed (`20e5874`); CI pending. Two defects found in this pass are fixed on the
  branch (`a53a8f6` mention picker, `8498c15` trace room links).

## Operator Outcome

One polished experience: create a room, address two existing agents, inspect
their independent progress, manually hand one result to another, explicitly
share a deliverable and reopen the room without losing history or authority.

## Integration Ownership

W1-W4 own their complete vertical functionality and targeted tests, not
unfinished backend pieces for W5 to implement. W5 owns cross-feature composition,
regressions, packaged/browser evidence, documentation and release readiness.
Any missing W1-W4 exit remains a blocker with its actual owner.

## Implementation And Verification Slices

1. **Freeze candidate.** Record integration commit/worktree state, fixtures,
   environments and known limitations. Every matrix row needs a result.
   Add only necessary adapters between settled workstream contracts.
2. **Room UX integration.** Preserve existing theme/navigation. Verify member
   controls, note versus dispatch affordance, reply provenance, multi-stream
   layout, status/approval/input, failure/retry and shared-file discoverability.
   Test keyboard/IME, accessibility, narrow layouts, scrolling and navigation.
3. **Cross-feature story.** Run the complete operator outcome above with scripted
   providers, including failed/partial output, one stopped agent, duplicate
   delivery, reconnect and restart. Prove no automatic next-agent invocation.
4. **Upgrade/regressions.** Upgrade disposable F01, repeat initialization and
   verify legacy sessions/runs, workspace pins, memory/learning, browser
   continuity, files/previews, schedules, temporary sub-agents and auth.
   Maintain SQLite/Postgres initialization support; lack of a Postgres runtime
   environment is recorded, not represented as a passing integration test.
5. **Packaged validation.** Obtain actual macOS/Windows app core-flow evidence.
   Include room auth/streams, file preview/download and gateway restart.
   A successful host build or Linux/source test is not Windows runtime evidence.
   Do not replace the running user app or its database to perform QA.
6. **Documentation.** Update English/Vietnamese official docs for rooms,
   mentions, manual handoffs, provider/history sharing, stop/retry, file
   limitations and scheduler distinction. Update README, technical/product
   docs, glossary, agent guidance and changelog to describe implemented facts.
7. **Release preparation.** Include all product manifests, npm/uv/Cargo product
   lockfile versions and curated release notes in the same PR before merge.
   Reaudit affected dependencies without hiding existing upstream findings.
   Commit/push only when approved; separately obtain release authorization
   before the existing tag/publication workflow.

## Required Checks

Run from the indicated directory against the candidate:

```bash
# backend/
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run pytest -q

# frontend/
npm run lint
npm run test
npm run build

# frontend/src-tauri/ (host tests, not cross-platform runtime evidence)
cargo test --locked

# website/ (locale coverage, Astro diagnostics and static build)
npm run build

# repository root
./scripts/check-version.sh
git diff --check
```

Inspect product entries in all lockfiles too. Run npm audits for frontend/
website and the Python/Rust audit procedures in the dependency audit record.
Real-provider tests require explicit cost/egress consent; scripted requests
are sufficient for deterministic behavior, not proof of provider reliability.

## Deferred decisions

- Room context stays at two layers for v0.2.6: the injected timeline digest
  (bounded by `ROOM_CONTEXT_MESSAGE_LIMIT`/`ROOM_CONTEXT_CHAR_BUDGET`, recent
  window only) plus per-agent session compaction via the shared harness. A
  rolling room digest for older-than-window context was considered and
  explicitly deferred by the operator; revisit if long rooms show context
  decay in practice.

## Exit

W3 browser follow-up for the existing trace page: raw zero run/call costs still
render as numeric amounts when pricing source is unknown, and Open in chat
routes room runs to the agent conversation instead of their room. W3's room
cards use ledger provenance and its notification links correctly hydrate the
room/run; align the existing trace-page projections and return action during
W5 integration. See [W3 evidence](results/2026-11-26-w3-complete-local.md).

- [x] All A01-A20 have candidate-linked results using the matrix evidence format.
- [x] Security/concurrency/recovery gates pass; no skipped blocker labelled passed.
- [ ] Real-browser and packaged macOS/Windows core-flow evidence is recorded.
  Real-browser and packaged macOS backend evidence recorded; packaged GUI
  interaction descoped by the operator; Windows runtime remains open.
- [ ] Full checks, locale coverage, versions/lockfiles and notes are consistent.
  Checks and locale coverage pass; the 0.2.6 version/lockfile bump is committed (`20e5874`).
- [x] Public docs in both locales match delivered features and known limitations.
- [ ] The complete release package is verified on the pushed branch before PR content.
  Branch pushed at `5e43e37`; `a53a8f6`, `8498c15`, `b4d24c8` and `20e5874`
  are not yet pushed and CI has not run on them.

If a mandatory gate is blocked, state why and obtain an explicit operator
scope/support decision. Do not silently replace rooms with sub-agents, remove
multi-agent support or add a sequence runner to make a demonstration pass.
