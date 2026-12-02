# v0.2.6 Implementation Workstreams

Status: W1/W2 and the original W3 lifecycle scope are implemented and verified
locally; [W3 completion](results/2026-11-26-w3-complete-local.md).
The expanded W3 mention/composer UI is implemented and verified locally;
[mention evidence](results/2026-11-27-w3-mentions-local.md).
W4 is implemented with [local evidence](results/2026-11-27-w4-local.md).
W5 integrated acceptance is recorded in
[the W5 result](results/2026-12-01-w5-integrated-acceptance.md): A18-A19 pass
locally and the packaged macOS backend smoke passes; packaged GUI interaction
was descoped by the operator. Windows runtime and CI on the latest commits
remain open; the version/lockfile bump is committed (`20e5874`).
The [Rooms-only staged validation](results/2026-12-01-rooms-staged-validation.md)
and [collaboration follow-up](results/2026-12-01-collaboration-followup.md)
record source checks without the unrelated memory changes.
The [documentation validation](results/2026-12-01-documentation.md) records the
README/changelog/technical updates, bilingual Rooms guide and passing website
build on Node 22.23.4. These do not complete packaged/platform or A18-A20 gates.
Baseline: v0.2.5 at `bd92744`.
Product scope: [release plan](../v0.2.6-release-plan.md).

The release plan owns scope and shared interaction defaults. Workstreams below
own implementation sequencing and exit gates. The
[acceptance matrix](acceptance-matrix.md) is the single scenario/evidence index.
API/table/helper names are proposals until W0 records their contracts.
Existing source targets are relative to the repository root; explicitly marked
new targets are suggestions, not claims that modules already exist.

## Workstreams

| Order | Spec | Dependencies | Exit condition |
| --- | --- | --- | --- |
| W0 | [Contracts and fixtures](00-contracts-fixtures.md) | Release scope | Concrete schema/API/event/security decisions and synthetic fixtures unblock implementation. |
| W1 | [Rooms and the first invocation](01-rooms-vertical-slice.md) | W0 | An operator creates a room, posts a note and invokes one existing agent through the normal execution path. |
| W2 | [Multi-agent context and manual handoffs](02-context-handoffs.md) | W0, W1 | Independent addressed agents use bounded, attributed shared context without private-history or authority leakage. |
| W3 | [Streaming, controls and recovery](03-lifecycle-streaming.md) | W0, W1, W2 | Concurrent runs, approval/input, stop/retry, reconnect and restart remain isolated and durable. |
| W4 | [Shared files and previews](04-shared-files.md) | W0, W1, W2 | Explicit immutable file/revision sharing works across member workspaces with scoped access and provenance. |
| W5 | [Integration, acceptance and release](05-integration-release.md) | W0-W4 exits | All release scenarios have evidence, required checks pass and the release PR contains the complete package. |

```text
W0 -> W1 -> W2 -> W3 --+
               \-> W4 -+-> W5
```

W3/W4 have no blanket permission to edit the same files concurrently. Coordinate
shared contracts and integration changes before splitting implementation work.
The graph is a dependency model, not a request to launch agents or workers.
Each workstream may contain several coherent commits; ask before commit/push.

## Reading And Scope Rules

1. Read the release plan, the workstream and its dependencies before editing.
2. Keep product rules in the release plan rather than copying divergent versions
   into each workstream. Update impacted specs together when a contract changes.
3. Ship vertical behavior, not backend-only tables or a cosmetic room mockup.
   Intermediate slices are not permission to expose incomplete isolation.
4. Rooms use configured persistent agents. Existing temporary sub-agents remain
   a distinct capability, not the implementation of room membership.
5. Keep direct chats, their execution-session serialization, permissions and
   existing scheduler behavior. A room is not one shared agent/AsyncSession.
6. No workflow engine, sequence runner or automatic next-agent handoff. v0.2.7
   remains a separate workflow planning candidate.

## Evidence And Status

W0-W5 start **planned**; acceptance rows start **not run**. W1/W2 now have
local source-mode evidence for A01-A07 and A12-A14; the original W3 has local
evidence for A08-A11 and A17. W4 adds A15-A16 and file-related A17 evidence.
A18-A20 remain **not run** as complete integrated scenarios until W5 executes.
Update status only with reproducible evidence, including integration commit,
fixture, environment and actual outcome. Planning text is not passing evidence.

When tests are executed, create dated result records under this directory
(for example `results/2026-11-26-room-admission.md`); do not prefill results.
Use the [matrix evidence template](acceptance-matrix.md#evidence-record).
Record pass, fail, blocked and skipped separately. Tests against a predecessor
commit are regression background, not final candidate acceptance.

No application code, version bump, migration against user data, paid provider
call, commit, push, tag or publication is authorized by creating these plans.
