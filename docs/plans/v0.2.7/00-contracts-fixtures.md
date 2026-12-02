# W0 - Contracts And Deterministic Fixtures

Status: planned. Dependencies: released baseline and
[source audit](../v0.2.7-interaction-audit.md).
Owns: closing D01-D07 in [shared contracts](contracts.md), not product delivery.

## Outcome

Implementation starts with precise state/authority contracts and reproductions
of real defects, not more loosely related switches or a new framework.

## Tasks

- [ ] W0.1 Inventory working-tree hunks: memory, trace output, ancillary room
  tests/fixtures, file previews and settings. Record keep/review/exclude and
  baseline/tree identifiers without reverting anything.
- [ ] W0.2 Map approval/question state writers and readers: mediator,
  registries, endpoints, event persistence, Stop/startup, run/room hydration,
  notifications, Traces and channel handling.
- [ ] W0.3 Reproduce empty-answer timeout and persist-before-missing-waiter
  behavior with controlled clocks/events. Record failing regression targets.
- [ ] W0.4 Settle D01/D02 storage/wire examples: terminal reasons, accepted
  versus executed, identical versus conflicting retry, dead-waiter response,
  deadline winner and Stop-after-approval behavior.
- [ ] W0.5 Specify validated wait config and legacy global-timeout mapping:
  finite/indefinite/reminder, policy snapshot, timestamps and reminder dedupe.
- [ ] W0.6 Produce D04 concrete mandatory/routine rule matrix for built-ins,
  terminal, browser and MCP; map existing YOLO/channel/session/schedule
  precedence and restricted/sub-agent contexts.
- [ ] W0.7 Trace scheduler output/notification routes and choose the supported
  result destination(s). Define actor-scoped schedule management, exact
  confirmation args, retry identity and revision conflicts. Resolve explicit
  opt-in for new schedule tools, including legacy "all tools" configurations.
- [ ] W0.8 Review memory snapshot/migration/coverage interfaces and clarify
  glossary contradictions without declaring uncommitted behavior shipped.
- [ ] W0.9 Write examples for request, response and event projections; enumerate
  additive schema changes, backwards-compatible reads and init strategy.

## Fixture Catalogue

Fixtures use temporary roots, isolated DBs and scripted providers only.

| ID | Material / controllable behavior |
| --- | --- |
| F01 | Released v0.2.6 SQLite/Postgres records: settings, agents, runs, pending/terminal decisions, schedules, notebook revisions and legacy receipts. No real operator data. |
| F02 | Two calls in one turn and two independent room members, distinct IDs/permissions, held execution barriers and exact call/decision correlation. |
| F03 | Fake clock/event gates for deadline/response/Stop permutations; notification capture and transaction-failure injection. No timing-only sleeps. |
| F04 | Detached/missing waiter, restart after pending/acceptance, two-tab duplicate/conflicting responses, replayed/dropped SSE and transport loss after commit. |
| F05 | Standard/legacy YOLO/Delegated configs, channel/session/schedule grants, restricted contexts, malicious agent prose, opaque terminal/browser/MCP calls. |
| F06 | Legacy notebook wrappers/revisions, two-run snapshots, private transcript/contact sentinels, covered/uncovered learning evidence, failed publication and credential-like output. |
| F07 | Schedule once/interval/cron, explicit IANA zones/DST, stale revisions, duplicate intent, managed/foreign records, overdue resume, fake time and captured supported delivery. |
| F08 | Direct chat, Rooms and scripted external-channel actors with separate contact/operator authority, decision drafts, mobile/keyboard and navigation cases. |

## Integration Points

Inspect `syscall/{mediator,approval_registry,elicitation_registry}.py`,
`api/{approvals,elicitation,schedules}.py`, `models/{approval,elicitation,
schedule}.py`, `event_persistence.py`, `run_manager.py`, `main.py`,
`scheduler.py`, `pipeline.py`, and existing conversation/room projections.
Use existing test factories and modules; don't plant a parallel fake runtime.

## Exit

- [ ] D01-D07 have concrete examples, owners and contract test targets; any
  unresolved safety/delivery decision blocks its dependent slice explicitly.
- [ ] F01-F08 have reproducible locations, setup instructions and assertions.
- [ ] The actual released defects fail before W1 fixes them.
- [ ] Test mode cannot silently bypass the permission/wait behavior under test.
- [ ] Worktree inventory preserves user changes and supports scoped validation.

No paid calls, real schedules, new agents or release actions in this stream.
