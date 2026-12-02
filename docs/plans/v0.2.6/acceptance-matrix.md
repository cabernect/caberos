# v0.2.6 Acceptance Matrix

Status: W1/W2 local source-mode evidence covers A01-A07 and A12-A14.
[Original W3 completion](results/2026-11-26-w3-complete-local.md) covers
A08-A11 and its A17 portion; [W4](results/2026-11-27-w4-local.md) covers
A15-A16 and file-related A17 behavior. Expanded W3 UI work is covered by
[mention evidence](results/2026-11-27-w3-mentions-local.md).
[W5 integrated acceptance](results/2026-12-01-w5-integrated-acceptance.md)
covers A18-A19 locally and the macOS packaged-backend portion of A20;
packaged GUI interaction was descoped by the operator. Windows runtime
acceptance remains open.
Scope/defaults: [release plan](../v0.2.6-release-plan.md).
Dependencies/owners: [workstream index](README.md).
Fixtures: [W0 catalogue](00-contracts-fixtures.md#synthetic-fixture-catalogue).

The owner column identifies the implementation/evidence lead. W5 reruns the
integrated set against the final candidate; a W0 fixture is not a product pass.

| ID | Scenario / expected result | Owner | Required evidence | Result |
| --- | --- | --- | --- | --- |
| A01 | Create/rename room, add/remove agents and archive; idle-only mutations enforced on the server; history survives. | W1 | API lifecycle/race tests; browser | [local pass](results/2026-11-26-w1-w2-local.md) |
| A02 | An ordinary note or unaddressed reply creates zero model calls and zero fake runs. | W1 | API/model-call assertions; composer test | [local pass](results/2026-11-26-w1-w2-local.md) |
| A03 | One explicit mention invokes exactly the selected existing agent with its admitted identity/model/authority. | W1 | Scripted execution capture; browser | [local pass](results/2026-11-26-w1-w2-local.md) |
| A04 | Multiple recipients run independently with the same admitted shared-input boundary; duplicate IDs do not duplicate work. | W2 | Barrier-controlled concurrent execution/captures | [local pass](results/2026-11-26-w1-w2-local.md) |
| A05 | Ambiguous names, removed members, stale membership and busy recipients fail without guessed routing or partial preflight starts. | W1/W2 | Validation/admission races; composer errors | [local pass](results/2026-11-26-w1-w2-local.md) |
| A06 | Mentions in generated text, quoted text, code or attachments trigger nothing. | W1/W2 | API dispatch and adversarial input tests | [local pass](results/2026-11-26-w1-w2-local.md) |
| A07 | Reply handoff includes the selected same-room source with authorship; cross-room/private sources are refused. | W2 | Context/authorization tests; browser handoff | [local pass](results/2026-11-26-w1-w2-local.md) |
| A08 | Two agents stream into separate stacked cards grouped under their triggering message, retain submitted recipient order regardless of completion, and preserve speaker/tool/run/approval associations after navigation/reconnect. | W3 | Stream/order tests; real-browser reconnect and scroll stability | [local pass](results/2026-11-26-w3-complete-local.md) |
| A09 | Deny one approval, answer one elicitation and stop one run without affecting the other agent or granting its permissions. | W3 | Concurrent mediation/control tests; browser | [local pass](results/2026-11-26-w3-complete-local.md) |
| A10 | Duplicate submissions/events do not duplicate model starts or messages; retry is a separate explicitly linked attempt. | W3 | Idempotency/replay/retry tests | [local pass](results/2026-11-26-w3-complete-local.md) |
| A11 | Provider/tool failure preserves partial output and clear error; restart marks abandoned runs interrupted without replaying effects. | W3 | Controlled failure/restart integration | [local pass](results/2026-11-26-w3-complete-local.md) |
| A12 | Large shared history stays bounded; compacted coverage/source attribution is inspectable and direct-chat context remains unchanged. | W2 | Small-window context/compaction tests | [local pass](results/2026-11-26-w1-w2-local.md) |
| A13 | Recall/search/close/reflection cannot import private transcripts or silently promote room content into unrelated memory/skills. | W2 | Private-sentinel tool/close/reflection tests | [local pass](results/2026-11-26-w1-w2-local.md) |
| A14 | New membership history disclosure is visible; removal/re-addition does not silently resume old participation state. | W1/W2 | Membership/session tests; browser disclosure | [local pass](results/2026-11-26-w1-w2-local.md) |
| A15 | Explicit file/revision sharing gives only the selected bytes to another agent; private files, traversal/symlinks and forged IDs are refused. | W4 | File authorization/containment tests; browser | [local pass](results/2026-11-27-w4-local.md) |
| A16 | Changing source bytes or restoring an artifact does not relabel an already-shared revision; unsupported previews stay honestly labelled. | W4 | Revision/snapshot tests; browser preview | [local pass](results/2026-11-27-w4-local.md) |
| A17 | Notes, replies and delivery/run links hydrate in stable order after app/gateway restart; status and cost reflect durable records. | W3/W4 | Restart/hydration/provenance/ledger tests | [W3 local pass](results/2026-11-26-w3-complete-local.md); [W4 file hydration local pass](results/2026-11-27-w4-local.md) |
| A18 | Old databases initialize additively/idempotently; direct-chat histories, browsers, attachments, approvals, scheduler and sub-agents retain behavior. | W5 | Legacy fixture upgrade; full regression suite | [local pass](results/2026-12-01-w5-integrated-acceptance.md) (SQLite + Postgres) |
| A19 | Desktop/mobile-width layouts, keyboard/IME mentions, scrolling during streams and accessible member/status controls pass real-browser checks. | W5 | Frontend regression suite; real-browser evidence | [local pass](results/2026-12-01-w5-integrated-acceptance.md) |
| A20 | Packaged macOS/Windows smoke evidence, English/Vietnamese docs, full CI and version/lockfile/release-note checks are recorded. | W5 | Platform results, docs/build/CI/version checks | [partial](results/2026-12-01-w5-integrated-acceptance.md): macOS packaged backend + docs pass; GUI descoped by operator; Windows runtime blocked; version committed (`20e5874`), CI pending |

## Evidence Record

Create result files only when executing checks. Link them from the Result column
and record the actual outcome, not a checkbox inferred from implementation.

```text
Scenario IDs / workstream:
Candidate commit / dirty worktree state:
Fixture IDs / source revision or hash:
Environment: OS, browser/app, runtime/provider mode, database
Command or reproducible manual procedure:
Expected:
Actual:
Status: pass | fail | blocked | skipped
Evidence: logs/screenshots/assertions (no secrets or customer data)
Limitations / follow-up / owner:
```

No real database/app replacement or paid calls without specific authorization.
Source-mode, scripted-provider and packaged-platform evidence are separate.
Keep existing warnings visible. A blocked required gate remains open unless
the operator explicitly approves a scope/support change.
