# W4 - Slack Socket Mode

Status: in progress on `feat/channels-w4`. W4.1-W4.8 are implemented in the
working tree; W4.9 live operator-authorized validation remains open.
Depends on W2; D03-D06. Owns A14-A17.
Progress evidence: `test_result/2026-12-18-w4-progress.md`.

## Supported First Slice

One manually configured workspace per Slack connection; existing
`(platform, agent)` uniqueness remains. Receive app mentions in allowed
public/private channels where the bot is a member, replies in admitted
threads, and human messages in allowed one-to-one DMs. No public callback.
Bot membership and scopes do not override CaberOS access checks.

No group DMs, Slack Connect/shared channels, workspace-wide ambient ingestion,
OAuth installation flow, slash commands or interactive buttons. Reject or
ignore unsupported conversation types visibly in setup/support guidance.

## Tasks

^- [x] W4.1 Add `slack` adapter registration and encrypted credentials through
  W2: bot token for Web API, app-level token with `connections:write` for
  Socket Mode. Validate expected workspace/app/bot identity without exposing
  token values. Setup explains app installation, event subscriptions and
  reinstallation after scope changes.
^- [x] W4.2 Establish/refresh socket URLs through `apps.connections.open`.
  Handle hello/disconnect/reconnect, ACK each envelope promptly after W2
  durable admission for supported work, and never block socket processing on
  model execution or file downloads. Redact socket URLs and tickets.
^- [x] W4.3 Subscribe to the minimum necessary events/scopes. Audit
  `app_mentions:read`, `chat:write`, `im:history`, applicable channel/group
  history scopes for thread continuations, and `files:read`/`files:write`.
  Metadata scopes are added only if required for identity/channel validation;
  no user-token or admin-wide access is assumed.
^- [x] W4.4 Normalize workspace/channel/actor/message/thread identity. A channel
  root mention creates a thread-scoped session; another root stays isolated.
  Reply to the root in that thread, stripping only the app's addressing
  mention. Ignore unrelated roots, bot/edit/deletion/system events and
  duplicate mention/message subscriptions. DM handling remains channel-scoped.
^- [x] W4.5 Support thread continuations and deterministic text decisions in
  that admitted thread without another mention. Preserve reference/deadline/
  Stop/first-valid semantics; reject cross-workspace/thread/agent references.
  Show the existing group-channel decision-authority warning during setup.
^- [x] W4.6 Implement deferred private-file downloads after access checks,
  bounded bytes, safe names and verified Slack hosts/redirects. Never forward
  Authorization to a foreign redirect. Handle unavailable/scanning/external
  remote files with a visible unsupported/pending/failure outcome, not empty
  content. Reuse normal attachment metadata and workspace storage.
^- [x] W4.7 Send text via `chat.postMessage` with correct `thread_ts`, safe
  Slack formatting/escaping and platform length/rate handling. Send selected
  snapshots using `files.getUploadURLExternal`, byte upload and
  `files.completeUploadExternal`; do not use retired `files.upload`.
  Include the correct channel/thread on completion. Track external file IDs
  and per-stage/per-part receipts so cancellation or ambiguity is not called
  sent, and unsafe completion is not blindly repeated.
^- [x] W4.8 Integrate channel-level scheduled destinations, connection testing,
  Channels status/credentials, agent channel labels, decision notifications
  and history. Outbound files must work through `channel_send_file`, not
  direct one-off diagnostics bypassing delivery bookkeeping.
- [ ] W4.9 Verify fake envelopes, duplicate/retry, rate-limit and private-file
  cases, then run an operator-authorized workspace story: mention + continued
  thread + second isolated thread + DM, media both ways, text decision and
  reconnect. Record scopes, channel membership and limitations.

## Official References

W0 revalidates scopes, event schemas, deadlines, limits and file-flow behavior.

- https://docs.slack.dev/apis/events-api/using-socket-mode/
- https://docs.slack.dev/tools/python-slack-sdk/socket-mode/
- https://docs.slack.dev/reference/methods/apps.connections.open/
- https://docs.slack.dev/reference/methods/chat.postMessage/
- https://docs.slack.dev/reference/methods/files.getUploadURLExternal/
- https://docs.slack.dev/reference/methods/files.completeUploadExternal/
- https://docs.slack.dev/messaging/working-with-files/

## Exit

A14-A17: no public URL, durable ACK/admission, isolated thread context, scoped
decisions, private attachments and honest outbound receipts. Live Slack
evidence is required; a Discord pass does not establish Slack support.
