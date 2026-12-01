# W0 - Contracts And Synthetic Fixtures

Status: contracts selected during implementation; D03 and the file portion of
D05 are recorded in [contracts.md](contracts.md), and the remaining decisions
were exercised through the W1-W4 workstream results below. This file remains
the fixture catalogue; it does not claim every W0 exit checkbox was re-audited.
Dependencies: [release scope](../v0.2.6-release-plan.md).
Blocks: W1-W4 implementation at the affected contract boundaries.

## Goal

Remove the ownership, admission, context and storage ambiguities before a room
can run agents. Produce concrete contracts and deterministic test material,
not a generic collaboration framework.

## Existing Integration Targets

- Persistence: `backend/src/agentos/models/{session,run,execution_manifest}.py`,
  `db.py` and `db_backends/`.
- Admission/execution: `api/chat.py`, `runner.py`, `pipeline.py`,
  `run_manager.py`, `event_persistence.py` and `syscall/lock.py`.
- Context/privacy: `harness/{conversation,context}.py`, `memory/episodic.py`,
  history/recall tools, `reflection.py` and close/idle processing in `main.py`.
- Files: `api/agent_files.py`, attachment persistence in `pipeline.py`,
  `sandbox/workspace.py`, `artifacts/service.py` and `previews.py`.
- Client: `frontend/src/lib/api.ts`, `lib/types.ts`, `pages/Conversation.tsx`,
  `pages/conversation/`, chat input, previews, notifications and navigation.

Inventory actual authorization and lifecycle callers, not just these entry
points. Document where room sessions must differ from private direct chats.

## Contract Deliverables

Record decisions and concrete examples in a `contracts.md` companion here when
W0 is implemented. It must resolve, rather than merely repeat, the following:

| Decision | Required output |
| --- | --- |
| D01 - Context and learning isolation | Room/member/session relationships; per-session reasoning invariant; explicit input coverage; room-aware recall/search; safe close/reflection/core/skill publication rules. |
| D02 - Messages, runs and events | Notes without fake runs; message/recipient/run linkage; immutable speaker identity; timeline ordering; event IDs, hydration/replay/gap behavior; idempotency and retry lineage. |
| D03 - Shared-file authority | Snapshot/revision identities; authorized share/read/staging paths; immutable bytes; ownership, retention, cleanup and missing-source behavior; no arbitrary path grant. |
| D04 - Admission and membership races | Atomic fan-out preflight; busy-member rejection; idempotency collision rules; membership/archive versus dispatch; disable/delete/config changes; supported writer/process topology. |
| D05 - Bounds and compatibility | Concrete recipient/member/history/file limits with rationale; SQLite/Postgres additive initialization; error shapes; UI disclosures; upgrade and legacy regression cases. |

For each decision record selected behavior, rejected alternatives, callers and
tests affected, plus unresolved questions. All five start **unresolved**; a
dependent implementation cannot treat this proposed inventory as a closed gate.
Security/lifecycle blockers require a decision before the first affected run.

Specify authenticated request/response examples for:

1. Room create/list/detail/rename/archive and membership add/remove.
2. Paginated timeline, notes and addressed messages, same-room reply references.
3. Submission idempotency, accepted run associations and atomic validation errors.
4. Active-run hydration, streaming events, gap/reconnect and terminal outcomes.
5. Existing run stop, approval and elicitation actions reached from a room.
6. Explicit file/revision share, list, preview/download and invocation access.

Include success, forbidden/not-found, invalid recipients, busy/stale membership,
unavailable agent/provider, missing bytes and unsupported preview responses.
Use actual repository error conventions; do not invent a new generic RPC layer.

## Synthetic Fixture Catalogue

IDs are shared by downstream workstreams. Create reusable fixtures through
existing test factories/scripted providers; this table does not claim they exist.

| Fixture | Required contents |
| --- | --- |
| F01 - Legacy installation | Synthetic v0.2.5 database with direct chat, runs, pinned workspace, artifact revision, schedule and permission records. |
| F02 - Independent agents | Researcher/Writer with distinct IDs, model offerings, capability ceilings, private sentinel transcripts and temporary workspace roots; duplicate display names too. |
| F03 - Room conversation | Notes, final/partial replies, reply links, removed/re-added membership, quoted/code/generated mentions and a forged cross-room reference. |
| F04 - Controlled execution | Barrier-controlled simultaneous streams/tools, approvals and elicitation, provider failure, stop and interrupted startup. No timing-only sleep assertions. |
| F05 - Shared bytes | Ordinary file, exact artifact revisions, mutable source, missing source, external root, traversal, symlink escape and unauthorized IDs. |
| F06 - Bounded context | Small/large model windows, large room history, private sentinel text, stable source IDs and summary/coverage boundaries. |
| F07 - Admission races | Controllable dispatch/membership/archive/config races, busy member and duplicate HTTP requests, including partial preflight failure. |
| F08 - Delivery recovery | Duplicated/out-of-order events, disconnect/navigation, durable terminal state and a restart between admission and execution. |

Use temporary directories and isolated databases. Never copy real private chat,
keys or customer files into fixtures, or start a real paid model for unit tests.

## Verification And Exit

- [ ] D01-D05 have selected, testable contracts, not placeholders.
- [ ] Examples cover every endpoint/stream family above and map errors to UI states.
- [ ] Fixtures are reproducible; barriers can deterministically reproduce the races.
- [ ] SQLite migration/repeated-init and Postgres compatibility strategy is explicit.
- [ ] Privacy review inventories both prompt construction and tool/close bypasses.
- [ ] W1-W4 cite the same contracts and fixture IDs; no scheduler/workflow scope added.

W0 owns fixtures/contracts. Product schema, routes and room UI land in W1 onward.
If a probe changes a product default, update the release plan before proceeding.
