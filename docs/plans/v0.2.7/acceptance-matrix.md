# v0.2.7 Acceptance Matrix

Status: all scenarios not run for v0.2.7.
Behavior authority: [release plan](../v0.2.7-release-plan.md).
Owners/dependencies: [workstream index](README.md).
Fixtures: [W0 catalogue](00-contracts-fixtures.md#fixture-catalogue).
Constraints: [shared contracts](contracts.md).

Earlier source audits and v0.2.6/memory test runs are inputs, not results here.
Each owner delivers focused evidence; W6 repeats the combined journey on the
frozen candidate. Scenario IDs match the release plan.

| ID | Scenario | Lead | Required evidence | Result |
| --- | --- | --- | --- | --- |
| A01 | Standard follows tool approval checkboxes; composer/settings expose only Standard and YOLO. | W3 | Web-search/fetch checkbox tests + settings/composer browser | Not run |
| A02 | YOLO skips prompts but not permissions/sandbox/scope; old Delegated configs preserve grants and YOLO choice. | W3 | Legacy-config and policy mediation tests | Not run |
| A03 | Clarification (`agent_ask_user`) never grants permission; approvals come only from server-side policy. | W3/W1 | Decision-lifecycle tests | Not run |
| A04 | Expiry causes no action/consent or successful empty human answer. | W1 | F03 timeout result, audit, DB and model observation | Not run |
| A05 | Wait/remind/expire policies are honest, bounded and stoppable. | W1 | Fake-clock config/snapshot/reminder tests | Not run |
| A06 | Deadline/Stop/two-tab/duplicate resolution has one durable winner. | W1 | F03/F04 barrier races; no duplicate effect | Not run |
| A07 | Transport loss/detached waiter never falsely claims resumption. | W1 | Post-commit failure + hydration + endpoint receipt | Not run |
| A08 | Navigation/reconnect restores decisions and valid drafts. | W2 | F04/F08 UI tests + real-browser return flow | Not run |
| A09 | Restart is interruption; continuation is a revalidated new run, not replay. | W1/W2 | Restart pending/accepted + explicit continuation | Not run |
| A10 | Concurrent tools/members retain independent attribution and honest progress. | W2 | F02 barriers + room/direct-chat browser | Not run |
| A11 | Channel origins, actor/contact authority and notification routes stay correct. | W2/W1 | F08 scripted external + direct/room routes | Not run |
| A12 | Keyboard/IME/mobile/focus/accessible decision states work. | W2 | Browser steps, widths and accessible names/status | Not run |
| A13 | Notebook migration and per-run frozen/next-run snapshots preserve evidence. | W4 | F06 migration/restore/two-run assertions | Not run |
| A14 | Incremental coverage/retry and episodic retrieval survive closes without relearning covered evidence. | W4 | Multiple closes, failure/retry, no-new-evidence tests | Not run |
| A15 | Cross-channel notebook use is disclosed; private transcript/contact isolation remains. | W4 | F06/F08 sentinels + Memory UX/docs | Not run |
| A16 | Learning proposals are redacted/bounded and not mislabelled saved results. | W4 | Receipt tests + actual revision/entry assertions | Not run |
| A17 | Legacy config/init is explicit and idempotent; existing functionality is retained. | W6 | F01 SQLite/Postgres init/upgrade + source regressions | Not run |
| A18 | Frozen-candidate source/docs/version/release-note gates pass before tagging. | W6 | CI-equivalent logs + docs/lockfile/named-note checks | Not run |
| A19 | Conversational timing becomes exact preview and confirmed configuration. | W5 | F07/F08 clarify/preview/confirm browser + persisted config | Not run |
| A20 | Schedule changes require exact confirmation; no consent from silence, clarification or autonomous recursion. | W5/W3 | Negative permission/context tests + no-active-row assertion | Not run |
| A21 | Duplicate schedule intent is idempotent; stale revisions conflict. | W5 | F07 commit-loss, retry/collision and concurrent edit tests | Not run |
| A22 | Scheduling tools enforce agent/actor scope and managed heartbeat protection. | W5 | Foreign/contact/managed authorization matrix | Not run |
| A23 | Scripted occurrence uses ordinary policy and exposes actual result/expiry/failure. | W5/W3 | Fake due time + real pipeline + no implicit grant | Not run |
| A24 | Pause/resume, DST, restart/missed/overlap/retry preserve scheduler semantics. | W5 | F07 scheduler regressions + in-flight revision pin | Not run |
| A25 | Supported delivery is authorized; unsupported/local-availability limits are disclosed. | W5/W2 | Captured route/output + UI/docs + no room orchestration | Not run |
| A26 | Scheduled/heartbeat runs stream events; approval cards render and decide. | W7.5 | scheduler tests + live `/events` 200 on test-run | Pass (dev) |
| A27 | Runtime install shows % whenever every selected dep declares size. | W7.6 | nodejs `download_bytes` pinned all platforms; installer tests | Pass |
| A28 | Input budget reserves the per-call output budget or a small default, never the catalog output ceiling. | W7.1 | `test_catalog_output_ceiling_never_starves_the_input_budget` + compaction budget tests | Pass |
| A29 | `image_generate`/`image_edit` accept an agent `aspect_ratio`; provider errors surface detail. | W7.2 | `test_tool_bindings` aspect-ratio/error-detail tests | Pass |
| A30 | No installation-wide YOLO override; only per-agent `yolo_mode` gates approvals. | W7.4 | syscall/browser-settings tests + FE picker tests; endpoint removed | Pass |

## Evidence Format

Create a result record only when executing checks:

```text
Scenario IDs / workstream:
Candidate commit / exact dirty patch or tree:
Fixtures / hashes:
Environment: OS, runtime, browser, DB, scripted provider mode:
Command or reproducible manual procedure:
Expected:
Actual:
Status: pass | fail | blocked | skipped
Evidence: logs, screenshots, assertions (no secrets/customer data):
Limitations / follow-up / owner:
```

## Release Limits

- No generic exactly-once claim for external side effects.
- No real emails/schedules/provider charges or data replacement without consent.
- A skipped mandatory gate is open until an explicit scope/platform decision.
- Real-browser UI plus packaged-backend smoke follows the approved approach;
  do not quietly reintroduce mandatory packaged GUI automation.
- No agent-creation tools, workflow engine or automatic room handoffs in scope.
