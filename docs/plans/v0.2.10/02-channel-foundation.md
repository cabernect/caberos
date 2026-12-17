# W2 - Shared Channel Admission, Identity And Lifecycle

Status: in progress on `feat/channels-w2` (on main; PR #132 merged).
W2.1, W2.3 and W2.4 are implemented and verified in commit `1bf5807`;
W2.5 is implemented and verified in commit `7d1980d`; W2.6 is implemented
and verified in commit `a291a77`; W2.7 is implemented and verified in commit
`df4d699`; W2.8 is implemented and verified in commit `4b490db`;
W2.9 is implemented and verified in commit `a4c15be`. All W2 implementation
tasks are complete in PR #134; review hardening is in the working tree.
Depends on W0; D03-D06. Owns A06-A10.
Mid-implementation state lives in `HANDOFF.md` at the repo root, not here.
Progress evidence: `test_result/2026-12-16-w2.1-w2.4-progress.md`,
`test_result/2026-12-16-w2.5-progress.md`,
`test_result/2026-12-16-w2.6-progress.md`,
`test_result/2026-12-16-w2.7-progress.md`,
`test_result/2026-12-16-w2.8-progress.md` and
`test_result/2026-12-17-w2.9-progress.md`.

## Outcome

One shared admission/lifecycle seam supports two real adapters without
spreading reconnect, dedup and thread semantics into the agent loop.
This is not a generalized message broker or another execution engine.

## Tasks

- [x] W2.1 Add normalized connection/actor/conversation/event/reply-address
  metadata. Carry it through run admission, persisted session provenance,
  decision prompts, chat history and selected-file delivery. Preserve legacy
  Telegram/Zalo keys and routes; add only necessary additive DB patches.
- [x] W2.2 Implement durable bounded admission and stable uniqueness keys.
  Persist before supported Slack event ACK, atomically link to a run and
  recover accepted-but-unlinked work. Use owner-bound claims/leases so a
  cancelled loser cannot settle another worker's admission or delivery.
- [x] W2.3 Serialize ordinary run execution and final-result dispatch per conversation,
  independent of adapter callback scheduling. Exercise a slow first reply/file,
  a fast second run, queued latest messages and duplicate replays. Pending runs
  must not cause the dashboard to attach only to the newest run and hide the
  currently active one. Keep unrelated conversations concurrent.
  Exempt decision/Stop handling and in-run approval/question prompts from
  these barriers as specified in D05; a waiting run must remain resolvable.
- [x] W2.4 Add explicit start/stop/status lifecycle for streaming adapters;
  bridge existing polling adapters without rewriting their transports.
  Registry reload must await old ownership release, settle workers correctly
  and never report ready solely because an instance exists.
- [x] W2.5 Extend channel config/API/UI for platform-specific `gateway`/`socket`
  modes, readiness and token presence/update/clear semantics. Encrypt the
  separate Slack app token; prevent secrets in read projections, generic JSON,
  audit payloads, logs, diagnostics or crash reports. Verify bot/workspace
  identity before accepting events; detect duplicate listener ownership.
- [x] W2.6 Reuse allow-list and deterministic decision services with thread-aware
  matching and current-config revalidation. Disclose group decision authority
  and require explicit access selection for new Discord/Slack setups. Preserve
  old policy semantics and test deny/open/restricted behavior separately.
- [x] W2.7 Extend reply-address handling to decision notifications, text/files,
  scheduler destinations and chat-picker responses. Do not put a composite
  session key into an adapter's channel ID. Existing schedules remain unchanged;
  Slack channel-level schedule delivery requires an explicit allowed target.
- [x] W2.8 Implement bounded admission cleanup/overload handling and visible
  failure outcomes. Recover on restart without replaying a linked agent run or
  auto-resending an uncertain result. Document event loss outside platform
  replay guarantees rather than claiming exactly once.
- [x] W2.9 Verify old polling/webhook paths, shutdown, token rotation, revoked
  access, same-bot duplicate config and cross-agent/thread isolation.

## Verification

Use the same fake adapter seam for Discord and Slack, with a fake clock and
barriers at commit/ACK/run-link/send phases. Test restart from each phase,
local queue saturation, replay after completion and lease-owner cancellation.
Assert no media fetch/model call occurs for denied input.
With ordinary messages queued behind an awaiting-approval/question run,
deliver its prompt, resolve approve/reject/answer or Stop immediately through
the existing lifecycle, and prove no duplicate decision or new run results.

Browser-check Channels readiness/errors and dashboard history under consecutive
messages. Cover source-to-stream-to-persisted transitions and session switches;
the v0.2.8 poll merge is not proof that multiple in-flight messages render.

## Exit

A06-A10 plus regression evidence. W3/W4 consume the shared seam and must not
each implement a second admission queue, decision resolver or worker lifecycle.
