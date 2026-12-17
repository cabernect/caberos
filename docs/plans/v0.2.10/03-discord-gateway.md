# W3 - Discord Gateway

Status: in progress on `feat/channels-w2`. W3.1-W3.6 are implemented in the
uncommitted working tree; W3.7 live operator-authorized validation remains open.
Depends on W2; D03-D06. Owns A11-A13.
Progress evidence: `test_result/2026-12-17-w3-progress.md`.

## Supported First Slice

Normal human messages and attachments in explicitly configured guild
channels, one-to-one DMs and authorized native threads. Use the existing
Discord HTTP outbound adapter and snapshot receipts. No public callback,
slash-command registration or Interactions Endpoint support is required.

## Tasks

- [x] W3.1 Implement the selected async Gateway client: discovery/connection,
  HELLO, heartbeat/ACK health, IDENTIFY, READY, sequence tracking, RESUME,
  reconnect and INVALID_SESSION handling. Respect session-start/rate limits
  with capped backoff/jitter; avoid identify storms. Prefer SDK handling where
  audited; no sharding or multiple backend processes in the first slice.
- [x] W3.2 Validate bot identity and required intents/permissions. Request only
  needed intents; guild-wide normal text may require Message Content intent,
  while DM/mention exceptions must be documented accurately. Surface revoked
  tokens, disallowed intents and inaccessible channels as actionable errors.
- [x] W3.3 Normalize actual Gateway dispatch payloads through W2. Current
  parser fixtures use a Gateway-style `type=0` shape, while real dispatches
  use opcode/event fields; prove real event decoding, not only old fixtures.
  Drop own/bot/webhook-authored messages, edits/deletes and unsupported events.
- [x] W3.4 Apply allow-list and thread-parent checks before deferred CDN
  downloads, run admission or decision resolution. Reuse two-phase attachments
  with current per-file/count/total limits and visible unsupported outcomes.
- [x] W3.5 Preserve reply references/native thread routing for text, approval
  prompts and selected files. Suppress accidental mass mentions in generated
  output. Respect Discord response/rate limits; distinguish rejected requests
  from ambiguous accepted sends without blind retries.
- [x] W3.6 Expose Gateway configuration/status in Channels. Replace misleading
  "configure a webhook in the portal to receive normal messages" guidance.
  Existing Discord polling/webhook configs show unsupported/manual migration,
  never silently activate a listener.
- [ ] W3.7 Add protocol/replay/heartbeat/malformed-event fixtures and execute a
  live operator-authorized DM + allowed guild-channel + thread story: text,
  attachment in, selected image/file out, decision resolution and reconnect.
  Record exact intent/permission setup and platform version/limits.

## Official References

Re-check these in W0; protocol limits are not permanent constants in this plan.

- https://docs.discord.com/developers/events/gateway
- https://docs.discord.com/developers/events/gateway-events
- https://docs.discord.com/developers/topics/opcodes-and-status-codes
- https://docs.discord.com/developers/gateway/you-might-not-need-a-privileged-intent

## Exit

A11-A13: real Gateway messages reach the normal mediated pipeline once,
resume/replay does not duplicate work, and visible state matches transport
readiness. No claim that slash commands work as a side effect.
