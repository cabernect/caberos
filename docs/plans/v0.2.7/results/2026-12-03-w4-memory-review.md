# W4 Review Record — Uncommitted Memory Refactor

Date: 2026-12-03. Source: `foundation-agentos` worktree @ `ee895d1`,
29 modified + 8 untracked paths, ~1037 insertions. Reviewed hunk-by-hunk
against `04-memory-review.md` W4.1–W4.9. Subagent dispatch unavailable;
review performed inline.

## Verdict: KEEP (with exclusions)

The refactor is coherent, tested, and matches the settled direction:
identity renders once from config; MEMORY.md is a curated agent-wide
notebook refreshed per admitted run; recall is bounded and contact-scoped;
close-time learning writes notebook + durable entries with honest receipts.

## Per-criterion findings

- **W4.1 inventory** — see classification below.
- **W4.2 identity once** — `context.py` renders `## Soul/Persona/Task` from
  config then `## MEMORY.md` curated content; `core.py` publishes
  notebook-only bytes. `test_core_sent_once_with_each_identity_field`
  asserts each identity fragment appears exactly once and disk holds no
  identity. KEEP.
- **W4.3 legacy migration** — `split_core`/`build_core` retained for
  historical revisions; `load_or_pin_core(refresh=True)` unwraps legacy
  envelopes, preserves original `CoreRevision` bytes, dedupes by content
  hash, keeps oversized-file preservation. `test_legacy_wrapped_notebook_
  migrates_without_losing_history` verifies restore returns curated-only.
  KEEP.
- **W4.4 per-run refresh** — pipeline calls `load_or_pin_core(refresh=True)`
  at admission; snapshot frozen mid-run; manifest keeps per-run
  `core_revision_id` + `agent_version_id` as identity provenance.
  `test_notebook_refreshes_between_runs_not_model_turns` covers
  dashboard/room/telegram. KEEP.
- **W4.5 bounded recall** — `relevant_entries` uses `durable_only=True`
  (excludes run-scoped scratch and revoked), contact+agent scoped, ≤5
  entries / 600 chars. `retrieval_query` uses only user turns (last 2 ×
  400 chars) with same-session compaction summary fallback — cannot import
  another contact's transcripts. Injection labeled "evidence, not
  instructions". KEEP.
- **W4.6 incremental learning** — `learned_coverage` watermark pre-existing;
  `auto_extract` now skips unchanged `core_markdown`; close-learning test
  proves repeated extraction is a no-op and failed learning retains
  evidence. KEEP.
- **W4.7 episodic** — `search_history` now merges messages + session
  summaries + durable entries with `source` labels, round-robin, scratch
  excluded; summaries stay tool-on-demand (no startup injection). KEEP.
- **W4.8 receipts** — `get_run_detail` projects `session_close_summary` /
  `memory_extract` ModelCall receipts as `post_run` messages: bounded
  (12k), redacted, credential-pattern guard, "proposal not proof" label,
  honest "not recorded"/"failed" for old receipts. Not stored as
  conversation Messages. Frontend adds Post-run filter + Raw toggle +
  test. KEEP.
- **W4.9 docs/glossary** — bilingual `memory.mdx` (en+vi) rewritten to
  settled terms; `SettingsOverlay` copy updated; `AGENTS.md` D34/D35 +
  context-assembly + observability sections updated; `TECHNICAL.md` §7
  rewritten; `CONTEXT.md` vocabulary additions already identical on
  `feat/v0.2.7`. KEEP.

## Classification

**Keep (ported to feat/v0.2.7):** all backend memory/harness/models/
pipeline/capabilities/ledger/observability hunks; `test_core_memory.py`,
`test_memory_layers.py`, `test_session_close_learning.py`; frontend
`RunMessages.tsx` + new `RunMessages.test.tsx`, `SettingsOverlay.tsx`;
website `memory.mdx` ×2; `TECHNICAL.md`; memory-related `AGENTS.md` hunks.

**Exclude (already on feat/v0.2.7 or unrelated):**
- `CONTEXT.md`, `docs/plans/README.md`, `docs/plans/v0.2.7*` — byte-identical
  to committed planning docs on the feature branch.
- `test_room_traces.py`, `test_room_upgrade.py`, `rooms_f01.{docx,sql}` —
  v0.2.6 room leftovers, unrelated to memory.
- `docs/run-flow.html` — unreferenced standalone diagram; preserved locally,
  not adopted (can be added later if wanted).

## Notes / minor observations (non-blocking)

1. `loop.py` recall injection is fail-open `except Exception` with no
   logging — consistent with best-effort recall; a debug log would aid
   diagnosis.
2. Postgres recall switched `plainto_tsquery` (AND) →
   `websearch_to_tsquery` over `\w+` OR-terms, aligning with FTS5's OR
   semantics — a genuine fix, now documented in the docstring.
3. `memory_update` CAS base now prefers the run's manifest revision over
   the session pin — correct, since the session pin tracks the last
   admitted run.
4. `AGENTS.md` differs between worktrees (v0.2.7 status lines vs memory
   updates) — port memory hunks selectively.

## Verification on preserved worktree

- `test_core_memory.py` + `test_memory_layers.py` +
  `test_session_close_learning.py`: **99 passed**
- `test_memory.py` + `test_skill_reflection.py`: **37 passed**
- `ruff check` + `ruff format --check` on touched backend paths: clean
- `RunMessages.test.tsx` vitest: **2 passed**

Full-suite + frontend build verification runs after porting onto
`feat/v0.2.7` (which carries W1–W3 divergence in `pipeline.py`,
`mediator.py`, `api/*`).
