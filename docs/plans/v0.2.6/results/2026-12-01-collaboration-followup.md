# Collaboration follow-up validation

Date: 2026-12-01.
Baseline: `1c401c9`.
Tested source tree: `02900c7c01c46954b76a0e8d077001756ad08a82`.
This record is the only addition after that tested tree.

## Scope

- Resolve matching pending approvals under an explicit session grant, including
  approvals registered while that grant is being remembered.
- Retain approval-scope UI choices without retaining permission grants.
- Record concurrent notification-delivery reports atomically.
- Reuse the dictation hook and jump-to-latest control in direct chat.
- Include approval/session-isolation and notification-delivery regression tests.

The separate memory refactor and post-run trace output remain excluded.

## Verification

Validated an isolated Git-index export with installed dependencies; backend
imports and frontend aliases resolve from the export, not the dirty worktree.

- Backend Ruff lint: passed.
- Backend Ruff formatting: 384 files already formatted.
- Backend focused tests: 67 passed across approval registry, channel approvals,
  notifications, parallel approval persistence, rooms and room lifecycle.
- Frontend lint: passed with existing warnings.
- Frontend production build and TypeScript compilation: passed.
- Frontend tests: 376 passed across 45 files.

This focused follow-up does not replace the baseline's full backend validation
or complete W5 packaged/platform, website and integrated acceptance gates.
