# Expanded W3 UI Local Evidence - 2026-11-27

Status: local pass for the deferred operator requests: `@` member picker,
`@Everyone` fan-out and composer parity items. Supplements
[W3 completion](2026-11-26-w3-complete-local.md); W5 acceptance remains open.
Branch: `feat/v0.2.6`, uncommitted working tree.

## Changes

- `frontend/src/pages/rooms/mention.ts`: caret-aware `@` trigger detection
  (rejects email-like `a@b` and mid-word `@`), member/Everyone filtering with
  prefix-before-substring ranking.
- `frontend/src/pages/Rooms.tsx`: listbox picker above the composer with
  ArrowUp/ArrowDown/Enter/Tab/Escape, mouse selection, IME-safe key handling,
  auto-growing textarea (matches `ChatInputBar` cap), and a Jump-to-latest
  pill mirroring the conversation view.
- Picking an option inserts `@Label ` and selects the recipient chip;
  `@Everyone` selects all current members. Chips remain the routing
  authority — the text mention is readable addressing, not a second router.
- Picker hides when the query no longer matches, so typing past a name does
  not leave a stale popup.

## Checks

```text
frontend: npm run test
360 passed (includes 4 new Rooms composer tests + 6 mention unit tests)
frontend: npm run build   pass
frontend: npm run lint    pass (existing warnings only)
```

## Browser

Isolated QA stack (gateway 127.0.0.1:18081, frontend 127.0.0.1:15173,
synthetic W3/W4 fixture DB — normal dev services untouched):

- Typing `@` opened the picker with `@Everyone`, `@W3 Researcher`,
  `@W3 Writer`.
- Selecting `@Everyone` produced `@Everyone ` text with both member chips
  pressed; sending created one room message with two independent invocation
  cards. Both runs failed with provider connection errors — the QA agents
  are configured for a real provider endpoint, not the scripted fixture —
  but routing/fan-out/hydration are confirmed independent per member.
- QA stack shut down after verification.

## Composer File Attach

Same session added composer file input on top of W4 sharing:

- Paperclip button opens a multi-file picker; drag-and-drop works across the
  whole room chat column with a "Drop files to share with the room" overlay.
- Each file uploads through `api.uploadRoomFile` (20 MiB / 15 MiB image
  client checks mirroring the backend), then is pre-selected in the
  "Selected shared files" chips so the next Assign carries its `file_ids`.
- Upload still creates only a timeline note — no run starts on attach.
- 362 frontend tests pass; build/lint clean. Browser drop of
  `dragtest.txt` onto the timeline produced the share note and the
  selected-file chip in the composer.

## Mention/Chip Sync Fix

Reported bug: tagging two agents then deleting one `@tag` still ran both.
Root cause: the `@Label` text was cosmetic while recipient chips were the
routing state. Fix: the draft now records which recipients were added via
mentions (`mentions: agentId -> "@token"` in `view-state`). Every text edit
prunes recipients whose token no longer appears at a word boundary; manual
chip toggles, member removal and successful submits clear bindings. Chip-only
selections (no `@text`) are unaffected. 366 frontend tests pass, including
regressions for tag deletion and chip-only persistence.

## Notes

- `@` mentions inserted by the picker are bound to their text token;
  recipients are still sent explicitly as `recipient_ids`. Manually typing
  `@Name` without using the picker does not select a recipient.
- No workflow/sequence execution added; each recipient still runs through
  the existing `start_run` pipeline.
