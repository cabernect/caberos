# v0.2.8 W6 Channel Media — Test Evidence — 2026-12-08

Scope: W6 channel images/files implementation on `feat/v0.2.8`.
Environment: local backend test suite (`backend/`, uv/pytest, SQLite);
frontend `npm run lint` + `npm run build`; website `npm run build`.
No real Telegram credentials, polling, or sends were used — all provider
interaction is via fakes/mocks per the W6 contract.

## Automated suite

`cd backend && uv run pytest -q` → **2214 passed, 4 skipped**
(includes `tests/test_channel_media.py` — 42 tests covering all four
adapters — plus the full regression suite for channels, scheduler,
approvals, capabilities).

`uv run ruff check src/ tests/` and `uv run ruff format --check src/ tests/` clean.

## A16 — Channel media enters normal attachment handling — PASS (automated)

All four adapters implement the same two-phase contract
(`receive()` stages remote metadata → `materialize_attachments()`
downloads after the allow-list check → `InboundMessage` with staged
attachments):

Telegram (`test_channel_media.py`):

- `test_receive_photo_stages_remote_attachment` — photo payload →
  `InboundMessage` with remote attachment metadata, no bytes yet.
- `test_receive_document_with_caption` — document + caption preserved.
- `test_receive_photo_without_caption_needs_prompt_text` — captionless
  media requires prompt text (placeholder), never an empty run.
- `test_materialize_downloads_bounded_bytes` — deferred download writes
  staged attachment after allow-list check.
- `test_materialize_oversize_rejected_before_download` /
  `test_validate_media_sizes_*` — 15 MiB image / 20 MiB file / 8 files /
  40 MiB aggregate ceilings enforced before dispatch.
- `test_materialize_failure_leaves_visible_notice` /
  `test_receive_video_produces_notice_not_silence` — failures and
  unsupported media produce a visible reply, never silent drops.
- `test_materialize_rejects_unsafe_file_path` — platform file paths are
  contained; traversal rejected.
- Media captions cannot trigger `chatid`/decision commands (pipeline
  treats caption as prompt text only — covered by design + decision tests
  in `test_delivery_decisions.py`).

Inbound allow-list gating reuses the existing `chat_allowed` check on
every ingress path (poll loop and `api/channels.py` webhook); media bytes
are only fetched inside `materialize_attachments()`, which runs after
that check.

Discord:

- `test_discord_receive_stages_attachments` /
  `test_discord_receive_ignores_bot_and_empty` — message attachments
  stage as remote attachments; bot/empty payloads ignored.
- `test_discord_materialize_downloads_and_rejects_bad_host` — CDN-host
  allow-list enforced before download.

Zalo Bot:

- `test_zalo_bot_receive_image_and_file_stage_remote` —
  `message.image.received`/`message.file.received` events stage remote
  attachments.
- `test_zalo_bot_unsupported_media_notice_and_link_as_text` — stickers/
  voice produce a visible notice; shared links remain text.
- `test_zalo_bot_materialize_rejects_oversize_and_bad_host` — size
  ceilings and host allow-list enforced.

Zalo OA:

- `test_zalo_oa_receive_image_and_file_stage_remote` —
  `user_send_image`/`user_send_file` events stage attachments.
- `test_zalo_oa_unsupported_event_notice` — unsupported events reply
  visibly.
- `test_zalo_oa_materialize_verifies_checksum` — payload `md5` checksum
  verified against downloaded bytes.

## A17 — Selected deliverables reach authorized destinations — PASS (automated)

- `test_channel_send_file_is_opt_in_only` — capability absent from the
  `capabilities=None` all-tools grant (`_OPT_IN_CAPABILITY_NAMES`).
- `test_send_file_happy_path_snapshots_bytes` — workspace path →
  sha256 snapshot under `data/channel-outbound/` + durable
  `ChannelOutboundFile` row bound to run/session/chat.
- `test_send_file_rejects_disallowed_chat` /
  `test_send_file_rejects_dashboard_session` /
  `test_send_file_rejects_path_escape` — destination must be the
  originating allowed channel chat; workspace containment enforced.
- `test_send_file_rejects_oversize`, per-run count/byte ceilings.
- `test_deliver_small_image_uses_sendphoto` /
  `test_deliver_large_image_and_document_use_senddocument` — Telegram
  photo vs document routing with captions.
- `test_discord_deliver_files_multipart_per_part` /
  `test_discord_deliver_file_oversize_fails_visibly` — Discord multipart
  upload, one message per file, per-part outcomes.
- `test_zalo_bot_deliver_photo_and_file` — `sendPhoto` vs `sendFile`
  routing.
- `test_zalo_oa_deliver_file_upload_then_send` /
  `test_zalo_oa_deliver_rejects_unsupported_format_and_size` — OA upload
  → cs-message flow; 1 MB image / 5 MB file limits and extension allow-list
  enforced per part.
- `test_deliver_result_sends_selected_files` — scheduled occurrence with
  `file_policy: "selected"` delivers text + selected files.
- `test_deliver_result_without_file_policy_ignores_files` — text-only
  schedules never gain uploads (upgrade-safe default).
- `test_send_file_in_schedule_requires_file_policy` /
  `test_send_file_in_schedule_with_file_policy` /
  `test_validate_file_policy_*` — schedule-side gating and validation,
  including rejection on channels without outbound file support.

## A18 — Media transport boundaries and limits hold — PASS (automated)

- Denied/unauthorized chats never reach `materialize_attachments`
  (two-phase contract; webhook + poll paths share `chat_allowed`).
- SSRF/path containment: `test_materialize_rejects_unsafe_file_path`;
  Telegram `file_path` validated before download; bot-token URLs are not
  persisted into prompts/metadata.
- Size/count/aggregate limits: `test_validate_media_sizes_*`,
  oversize tests above.
- Support matrix is explicit in docs: all four adapters carry media both
  ways with platform-specific limits (Zalo OA: images ≤1 MB, PDF/DOC/
  DOCX/CSV ≤5 MB; Discord ~25 MiB/file; Telegram 15/20 MiB media caps;
  Zalo Bot platform limits). Unsupported kinds fail visibly per part.
- Token redaction: download/upload URLs carry the bot token only inside
  request scope; snapshot rows store sha256 + sanitized filename, not URLs.

## A19 — File delivery recovery preserves output identity — PASS (automated)

- `test_deliver_file_failure_is_per_part_not_silent` — one file failing
  does not mark the whole delivery sent; per-part `parts` outcomes.
- `test_deliver_file_transport_error_is_uncertain` — ambiguous transport
  → `uncertain`, never blind resend.
- `load_payload` re-verifies sha256 + size before every send; changed or
  deleted snapshot bytes fail integrity, resends reuse snapshot bytes
  only (no model/tool rerun — delivery path never invokes the harness).
- `delivery_receipt` JSON on `schedule_occurrences` records per-part
  outcomes; `apply_delivery_result` only mutates rows reported in `parts`.
- Concurrent dispatch is serialized by the existing occurrence delivery
  guard; restart/resend re-reads durable `ChannelOutboundFile` rows.

## Not covered here (explicit limitations)

- **Live platform round-trips** (real `sendPhoto`/`sendDocument`,
  Discord multipart, Zalo OA upload→send, real `getFile`/CDN downloads)
  remain operator-run per W6.8 — requires real credentials and is out of
  scope for automated tests.
- **Album grouping**: Telegram albums arrive as separate updates; each
  media item is handled independently (no grouping UX promised).
- **Discord inbound** remains webhook-only (no gateway polling) — a
  Discord platform limitation unrelated to media; outbound files work
  over REST regardless.
- **Zalo media link expiry**: Zalo notes inbound `photo_url`/`file_url`
  links can expire; materialization happens promptly after the
  allow-list check, and expired links surface as visible download
  failures.
- Video/voice/sticker/location inbound: visible "unsupported" notice.

## Verification commands

```bash
cd backend && uv run ruff check src/ tests/ && uv run ruff format --check src/ tests/ && uv run pytest -q
cd frontend && npm run lint && npm run build
cd website && npm run build
```
