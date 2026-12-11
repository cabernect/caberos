# W6 - Channel Images And Files

Status: implemented on `feat/v0.2.8`. Automated verification recorded in
[test_result/2026-12-08-channel-media.md](test_result/2026-12-08-channel-media.md);
live Telegram round-trip remains operator-run per W6.8. Depends on W0
transport audit and W1/D04 delivery semantics. Owns A16-A19; W5 integrated
verification must include this workstream.

## Operator Outcomes

- Send a photo or document to the Telegram bot, with or without a caption.
  The agent receives an attachment through the normal workspace/tool path.
- Ask the agent to create an image or file and receive the selected deliverable
  in the same Telegram conversation, not just a local path in a text reply.
- Explicitly configure a scheduled result to include selected files; retries
  resend the recorded bytes without rerunning the task.
- Other existing adapters advertise verified per-direction capabilities and
  explain unsupported media instead of silently dropping it.

Telegram inbound photos/documents and outbound photos/documents are the
required first vertical slice. Discord, Zalo Bot and Zalo OA require an API
audit and support matrix; parity is not assumed from platform marketing.
Any adapter/direction deferred after audit must be explicit in release docs.

## Contract

- Reuse `InboundMessage.attachments`, attachment staging and existing
  vision/document read tools. Attachment contents are untrusted evidence, not
  instructions or permission. Receiving an image does not require a vision
  model until an image-reading operation actually needs one.
- Parse metadata first; check channel access before downloading bytes. Verify
  webhook authenticity on webhook ingress. Keep `chatid` and reserved decision
  commands deterministic; captions or file contents cannot authorize a tool.
- Bound file count, declared and streamed size, timeouts and aggregate bytes.
  Use the existing application ceilings as an upper bound (15 MiB images,
  20 MiB other files, 8 files / 40 MiB per message), lowered where a platform
  requires it. Reject visibly before model dispatch; do not silently run on
  an incomplete attachment set. Verify these limits against current code.
- Treat platform download links as untrusted: restrict hosts/redirects,
  prevent SSRF, sanitize filenames and keep bot-token URLs out of logs,
  persisted metadata and prompts. Never fetch an arbitrary caption URL as
  an attachment implicitly.
- Outbound files require a structured selection bound to the current
  run/session, authorized destination and workspace/artifact revision.
  Markdown links, absolute paths and incidental tool outputs are not sends.
  Validate containment and source authority before reading; snapshot selected
  bytes and record full hashes, MIME, filename and size before dispatch.
- Settle the agent-facing selection interface before implementation: a
  structured final-result manifest versus a mediated selection capability.
  If a capability is needed, it crosses the existing syscall boundary.
  No ad-hoc path scraping or unmediated file-send tool.
- A channel reply targets its originating conversation only. Schedules use
  their confirmed destination and an explicit file-content policy; existing
  text-only schedules never gain automatic workspace uploads on upgrade.
  External delivery does not grant tools or bypass approval policies.
- Extend D01/D04 receipts to text and file parts: provider identity, confirmed,
  failed and uncertain outcomes. A successful text part does not imply every
  file arrived. No blind resend after ambiguous acceptance; explicit resend
  uses retained bytes, not a mutable path, and warns of duplicate risk.
- Missing, changed, unsupported or oversized output fails visibly without
  substituting another file, silently uploading elsewhere or generating a
  public URL. Retention/expiry follows installation policy; expired snapshots
  are unavailable for resend, not regenerated.

## Tasks

- [x] W6.1 Audit polling/webhook ingress, access checks, attachment limits,
  run completion, scheduler delivery and provider media APIs. Record a
  photo/document x inbound/outbound x adapter/mode support matrix.
- [x] W6.2 Finalize D06: safe download boundary, exact size ceilings,
  structured output selection, snapshot storage/retention, migration and
  multipart receipt/retry contract. Resolve the selection interface above.
- [x] W6.3 Telegram inbound: resolve platform file IDs, bounded download,
  caption/no-caption handling, staging and history metadata. Handle duplicate
  events and document/photo payloads; define album behavior explicitly.
- [x] W6.4 Telegram outbound: selected images via photo delivery, documents
  via file delivery, captions/limits, authenticated upload and useful errors.
  Preserve original-file delivery when photo encoding is unsuitable.
- [x] W6.5 Integrate interactive replies and scheduled results with immutable
  file selections, current destination checks and durable per-part outcomes.
  Delivery-only retry must not invoke models/tools or reread changed bytes.
- [x] W6.6 Implement audited support on remaining adapters where feasible;
  document explicit unsupported combinations and user-facing fallback errors.
- [x] W6.7 Add fake-provider tests for ingress/egress, containment, SSRF,
  token redaction, policy boundaries, duplicates, missing bytes, limits,
  multipart failures, ambiguous sends and restart/resend.
- [x] W6.8 Update EN/VI channels/scheduler/attachment docs and technical
  reference. Verify local UI/history using isolated fixtures; real Telegram
  receive/send checks remain operator-run unless separately authorized.

## Exit

Telegram photo/document round trips and scheduled file delivery pass A16-A19
on the candidate. Existing text, decisions and local-only schedules retain
their behavior. Unsupported transport combinations and live-test limitations
are recorded explicitly; no real credentials, channel polling or sends are
used merely to execute the automated tests.
