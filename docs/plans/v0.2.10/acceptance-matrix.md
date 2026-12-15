# v0.2.10 Acceptance Matrix

Status: all planned. No implementation or verification is claimed.
Source: [release plan](../v0.2.10-release-plan.md).
Evidence format: [W8](08-integration-release.md#evidence-format).

| ID | Requirement | Owner / tasks | Required evidence | Status |
|---|---|---|---|---|
| A01 | Builder discovers real selectable resources without secrets | W1.1-W1.2 | Fake catalog/model/provider/skill cases, unavailable/unknown references, metadata redaction | Planned |
| A02 | Exact proposal requires explicit operator confirmation | W1.2-W1.4 | Browser review; tamper/stale/foreign/expired/reject/Stop and Standard/YOLO tests | Planned |
| A03 | Creation is atomic and idempotent | W1.4-W1.5 | Concurrent calls and crash windows yield one child, first version, assignments and receipt | Planned |
| A04 | Creation does not expand execution authority silently | W1.2/W1.4/W1.7 | Explicit grants, no recursive provisioning, no automatic run/channel/schedule; customized upgrade consent | Planned |
| A05 | Builder journey uses refreshed skill/defaults and preserves manual paths | W1.5-W1.9 | Browser creation/handoff; current-default template and skill resolution; fresh/stock/customized accepted/declined upgrades, preserved settings/history, no-op repeat setup and form/import regressions | Planned |
| A06 | Actor, conversation, thread and reply identity stay distinct | W2.1/W2.6-W2.7 | Multi-person/workspace/thread isolation; old Telegram/Zalo keys retained | Planned |
| A07 | Accepted events survive replay/crash without duplicate runs | W2.2/W2.8 | Atomic uniqueness/run link, owner cancellation, restart at commit/ACK/link, bounded overload/retention | Planned |
| A08 | Conversation execution, streaming and reply order are coherent | W2.3/W2.9 | Two rapid messages, slow first file send, pending newer run, different-session concurrency, browser history; in-run prompts and decision/Stop handling bypass ordinary queue/result barriers | Planned |
| A09 | Listener status and ownership match actual transport | W2.4-W2.5/W2.9 | Handshake, disconnect/fatal auth, rotation/reload/disable/shutdown, duplicate-bot prevention | Planned |
| A10 | Access/decision/media boundaries hold on new transports | W2.5-W2.9 | Current-policy revalidation, denied input has no fetch/run, thread decisions, token/URL redaction and SSRF tests | Planned |
| A11 | Real Discord Gateway messages enter existing pipeline | W3.1-W3.4/W3.7 | Live allowed DM/guild/thread, text and attachment input, intent errors and bot/edit filtering | Planned |
| A12 | Discord reconnect/resume and rate handling are bounded | W3.1-W3.3/W3.5/W3.7 | Fake heartbeat loss/invalid session/replay/429; live reconnect without duplicate run | Planned |
| A13 | Discord replies/files/decisions return to correct conversation | W3.4-W3.7 | Live text + selected image/file, approval/question, denied/wrong thread, honest partial outcomes | Planned |
| A14 | Slack Socket Mode accepts/ACKs without public callback | W4.1-W4.3/W4.9 | Token encryption, verified workspace, envelope retry/durable ACK timing, reconnect/error UI | Planned |
| A15 | Slack mentions, thread continuations and DMs have correct context | W4.4-W4.5/W4.9 | Live root mention/thread/second isolated root/DM; duplicate subscriptions and unrelated traffic tests | Planned |
| A16 | Slack files and replies use supported safe transport | W4.6-W4.9 | Live private attachment in, selected snapshot out, thread routing, external-upload completion and ambiguity tests | Planned |
| A17 | Slack decisions and scheduled delivery reuse existing contracts | W4.5/W4.8-W4.9 | Live text decisions, cross-thread rejection, explicit scheduled channel destination, no model-interpreted consent | Planned |
| A18 | Released update deep-link behavior remains correct | W5.1-W5.2/W5.4 | v0.2.9 baseline regression: legacy/new notification routing and mounted-Settings query changes | Planned |
| A19 | Released dismissal/progress/restart behavior remains correct | W5.3-W5.4 | v0.2.9 baseline plugin-event regression + navigate-away browser story + packaged explicit restart/error checks | Planned |
| A20 | Failed session learning has bounded durable retries | W5.5-W5.8 | Fake-clock restart/backoff/exhaustion, lazy-close parity, CAS/new activity, operator retry and no duplicate learning | Planned |
| A21 | Run budget includes attributable image/tool/sub-agent model spend | W5.9-W5.12 | Parallel reservations, ordinary/heartbeat/schedule cases, unknown prices, overage disclosure, lifecycle exclusion and ledger reconciliation | Planned |
| A22 | v0.2.9 upgrade preserves data and authority without egress | W0.8/W8.5 | Tagged v0.2.9 synthetic fixture; secrets/config/session/memory/schedule/decision invariants and no new creation/desktop authority | Planned |
| A23 | Integrated source/browser/package/platform checks pass | W8.1-W8.7 | Full gates, actual new-channel live stories, desktop packages/Docker, dependency/security review | Planned |
| A24 | Docs and release artifacts describe verified behavior only | W8.8-W8.9 | EN/VI docs, candidate evidence, reviewed/merged release PR, approved tag, artifact/updater verification | Planned |
| A25 | Workspace file drag inserts a path reference in chat | W6.1-W6.4 | Browser/Tauri drag onto composer and conversation view; caret insertion, malformed/cross-agent/workspace rejection, session switches and unchanged OS-file attachment drops | Planned |
| A26 | Desktop tools prefer accessibility elements with explicit visual fallback | W7.1-W7.3/W7.8 | Bounded observations, stale/foreign references, supported element actions, scaling and inaccessible-control fallback | Planned |
| A27 | Desktop authority and operator Stop are enforced in code | W7.4-W7.5/W7.8 | No upgrade/legacy-grant expansion; native/browser self-authorization blocked for all input modes; mediation, OS revocation, competing owners, Stop, terminal-run cleanup and stale-owner rejection | Planned |
| A28 | Governed computer-use skill guides verified actions without granting authority | W7.6-W7.8 | Skill revision/customization safety, observe-act-verify, untrusted screen content, image-model compatibility, capture disclosure and redaction | Planned |
| A29 | Computer use works in native packages on the agreed support matrix | W7.9/W8.7-W8.8 | Operator-approved platform matrix; synthetic native element/fallback journeys, permission setup, indicator, Stop and EN/VI limitations | Planned |

Do not mark Pass merely because a task is implemented, an old suite passed or
another adapter works. Blocked live/platform gates remain visible until evidence
exists or the operator explicitly changes scope before release.
