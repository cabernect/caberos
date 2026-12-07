# v0.2.8 Acceptance Matrix

Status: all planned. Documentation creation is not execution evidence.
Requirements originate in the [release plan](../v0.2.8-release-plan.md).
Evidence uses the [W5 format](05-integration-release.md#evidence-format).

| ID | Requirement | Owner / tasks | Required check | Status |
|---|---|---|---|---|
| A01 | Exact authorized destination only | W1.1-W1.4 | Confirm proposal; send via fake adapter; verify occurrence/destination identity. | Planned |
| A02 | No destination stays local; changes need consent | W1.1/W1.2/W1.6 | Legacy/create/edit/duplicate cases; stale confirmation rejected; zero default sends. | Planned |
| A03 | Delivery retry never reruns task | W1.3-W1.5 | Reject send then retry; assert identical output and no new model/tool run. | Planned |
| A04 | Durable dispatch and uncertain sends | W1.3-W1.5 | Concurrent workers, restart after send, multipart partial success. | Planned |
| A05 | Honest transport/offline/output limits | W1.4-W1.6 | Revocation, blocked bot, oversize/empty output and missed-run cases. | Planned |
| A06 | Operator can answer and approve by text | W2.1-W2.6 | Telegram vertical slice plus per-adapter fixture/mode support matrix. | Planned |
| A07 | Actor/replay/parser boundaries hold | W2.1/W2.3-W2.6 | Wrong person/chat, malformed/edited/quoted commands, revoked pairing, duplicate events. | Planned |
| A08 | One decision across surfaces/races | W2.4/W2.5 | Dashboard versus channel, deadline, Stop, restart and dead waiter. | Planned |
| A09 | Answers/consent/policy remain distinct | W2.2-W2.4 | Clarification grants nothing; exact schedule proposal; existing channel policies unchanged. | Planned |
| A10 | Embedded memory UI explains real scopes | W3.1/W3.2/W3.5/W3.6 | Browser settings/session views; foreign IDs and frozen active snapshot. | Planned |
| A11 | Corrections/revocation have honest effects | W3.3 | New-run recall/search excludes revoked; conflicts/citations/history limits verified. | Planned |
| A12 | Session learning is source-backed | W3.4-W3.6 | Persisted versus proposed, no-change/failure/legacy/multi-source cases. | Planned |
| A13 | Bump/check rejects version/lock drift | W4.1-W4.3 | Temp fixtures: successful bump, stale/missing/malformed lock, absent tool. | Planned |
| A14 | Genuine baseline upgrades without egress | W4.4-W4.8 | Tagged fixture, WAL snapshot, state invariants and packaged reads. | Planned |
| A15 | Integrated UX and docs match candidate | W4.9, W5.1-W5.9 | Full stories, hourly desktop update checks with startup/web behavior preserved, EN/VI docs, source/website/package gates and artifact checks. | Planned |

For each row, append evidence links and candidate identity when run. Allowed
states: planned, in progress, pass, fail, blocked, explicitly deferred. Never
mark pass based only on code inspection, unit totals or unrelated prior smoke.
