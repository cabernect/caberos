# Rooms-only staged validation

Date: 2026-12-01.
Baseline: `bd92744` on `feat/v0.2.6`.
Tested source tree: `b729d35f5c39443165ea7b488e0aeb513aaabb25`.
This record is the only addition after that tested tree.

## Scope

Persistent rooms, membership, operator-selected recipients and manual handoffs;
normal isolated runs, streaming, approval/input, stop/retry and recovery;
immutable shared files and previews; room avatars/descriptions, notifications
and attributed costs; related tests, fixtures and documentation.

The staged snapshot excludes the separate memory-layer refactor, automatic
memory-retrieval changes, post-run trace output, generic approval/notification
enhancements and direct-chat component refactors.

## Method And Results

Exported the Git index into a temporary directory with `git checkout-index`.
Reused installed dependencies, but resolved backend imports and frontend aliases
from the export. Unstaged source, development credentials and the development
database were not copied into the export.

- Backend `ruff check src/ tests/`: passed.
- Backend `ruff format --check src/ tests/`: 383 files already formatted.
- Backend `python -m pytest -q --tb=short`: 2,068 passed, 4 skipped.
- Frontend `npm run lint`: passed with existing warnings.
- Frontend `npm run build`: passed, including TypeScript compilation.
- Frontend `npm run test`: 376 passed across 45 test files.

The backend used the existing virtual environment with `PYTHONPATH` pointing
to the exported `backend/src`; frontend dependencies were symlinked into the
export. Room-preview callback names and a room-test query typing error were
corrected before the successful validation.

## Limits

This is source-mode commit validation, not completion of W5 acceptance.
Packaged/platform checks, the website build and complete integrated scenarios
A18-A20 remain separate gates. The four skipped backend cases do not establish
live sandbox enforcement. No release version, tag or publication is included.
