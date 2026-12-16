# v0.2.10 Work Details

Status: all planned. Baseline: `7540027` / `v0.2.9` (audit originally on
`d675c01` / `v0.2.8`).
Planning is not implementation, test evidence or a release claim.

Scope: [release plan](../v0.2.10-release-plan.md).
Vocabulary: [CONTEXT](../../../CONTEXT.md).
Binding behavior: [contracts](contracts.md).
Verification: [acceptance matrix](acceptance-matrix.md).

The updater fixes from PR #130 shipped in v0.2.9; W5 verifies that baseline
and fixes reproduced remaining gaps, rather than delivering it again.
Upgrade evidence must start from v0.2.9; v0.2.8 is optional older coverage.

## Workstreams

| ID | Spec | Dependencies | Acceptance |
|---|---|---|---|
| W0 | [Audit, decisions and fixtures](00-contracts-fixtures.md) | Latest source/tag | Prerequisite for all |
| W1 | [Agent Builder](01-agent-builder.md) | W0, D01-D02 | A01-A05 |
| W2 | [Channel foundation](02-channel-foundation.md) | W0, D03-D06 | A06-A10 |
| W3 | [Discord Gateway](03-discord-gateway.md) | W2 | A11-A13 |
| W4 | [Slack Socket Mode](04-slack-socket-mode.md) | W2 | A14-A17 |
| W5 | [Reliability](05-reliability.md) | W0, D07-D09 | A18-A21 |
| W6 | [Workspace file drag to chat](06-workspace-file-drag.md) | None | A25 |
| W7 | [Accessibility-first computer use](07-computer-use.md) | W0, D10 | A26-A29 |
| W8 | [Integration and release](08-integration-release.md) | W1-W7 | A22-A24 and integrated matrix |

## Build Order

1. W0 freezes the source map, resolves the implementation choices and creates
   egress-blocked upgrade fixtures before any copied database is booted.
2. W1 implements a dashboard builder vertical slice. W2 establishes the
   shared event/identity/listener contract. W5 can proceed independently.
3. W3 proves one normal Discord message through run, text/file reply and
   decision resolution. W4 proves the same through Slack with thread isolation.
   Their implementations can proceed independently after the W2 contract holds.
4. W6 can proceed independently. W7 follows W0's desktop support/permission
   decisions and adds native tools plus the governed computer-use skill.
   W8 verifies all slices including restart, upgrade, rapid messages, native
   desktop control, packaged networking and journeys in both doc locales.
5. Version/release preparation happens only after evidence and approval.

## Planning Decisions

Agreed scope: builder creation; Discord Gateway; Slack Socket Mode; updater,
session-close retry and image/media budget fixes; workspace file
drag-to-chat; accessibility-first computer-use tools and skill. Desktop
platform support must be agreed in W0; macOS-first is only a recommendation.
No new autonomy modes.
Video analysis, workflow execution and remote terminals remain deferred.

The contracts select product behavior. W0 must settle concrete storage fields,
SDK choices, finite queue/retention limits and exact tool/route names before
implementation. Proposed names in a workstream are not shipped interfaces.

## Evidence Discipline

- Each task begins unchecked; create `test_result/` records when checks run.
- Record candidate SHA and dirty-tree identity, commands, results and limits.
- Do not copy old passing counts into new candidate evidence.
- Do not edit historical v0.2.8 results to imply v0.2.10 verification.
- Keep one normal dev backend; QA uses separate ports and synthetic data.
- Inspect dirty changes before editing; do not overwrite operator work.
- Ask before commits, pushes, live sends, paid calls or tagging.
