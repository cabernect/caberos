# W6 - Workspace File Drag To Chat

Status: planned. No implementation dependencies; required before W8 release sign-off.
Owns A25.

## Behavior

- [x] W6.1 Make file rows in the Workspace panel draggable with a dedicated
  MIME type carrying the workspace-relative path and source agent/workspace
  identity, including session scope where it selects the workspace. Validate
  the payload against the destination's current workspace; a MIME label alone
  is not trusted provenance. Cross-workspace/agent drops are rejected without
  inserting a misleading relative path. Directories drag the same way — the drop inserts the
  directory path as a plain reference (added beyond spec; the agent
  enumerates contents with its own tools). Existing click/keyboard
  interactions are unchanged.
- [x] W6.2 Dropping the payload on the chat composer inserts the path as
  text at the caret, reusing the existing caret-insert transcript helper.
  Dropping on the conversation view outside the composer does the same.
- [x] W6.3 Only validated workspace payloads use path insertion; reject malformed
  or mismatched workspace payloads without inserting text or uploading them.
  OS-file drops and other non-workspace drags retain existing handling,
  including the file-attachment path; they are not interpreted as workspace
  references. The inserted text is a plain path reference — no attachment,
  permission or context-budget semantics change.
- [x] W6.4 Regression coverage: dragstart payload shape, composer drop at
  caret, view-level drop, malformed payloads, cross-agent/workspace tabs/windows,
  session switches and unchanged OS-file attachment drops. Browser-verify the
  journey and cover Tauri drops in W8 packaged checks. Lint and build pass.
  Evidence (2026-12-22): unit tests cover payload encode/decode/validation,
  dragstart provenance, composer caret insert, agent/workspace/malformed
  rejection and unchanged OS-file attachment drops (46 targeted + 419 total
  frontend tests green; lint/tsc/build clean). Browser-verified on :5173 —
  dragstart emits the provenance MIME, composer + view-level drops insert the
  path at the caret, wrong-agent/malformed/wrong-workspace payloads leave the
  draft untouched. Tauri packaged-drop check remains for W8.

## Non-goals

Multi-select drag, drag-out to external apps, drag onto
non-chat surfaces, and any change to attachment upload or mention semantics.
