# W3 - Agent Memory And Session Learning Views

Status: planned, secondary release scope. Depends on W0 D05. Owns A10-A12.
Any deferral must explicitly update the release scope and acceptance matrix.

## UI Placement

- Agent Settings > Memory: retain notebook editing; add scoped durable-entry
  browsing/search and recorded provenance, correction and revoke controls.
- Existing session/conversation details: add "What this session learned" with
  summary, learning state and source-backed memory contributions.
- Reuse existing trace learning receipts for drill-down. No new sidebar app,
  notebook per session or new memory retrieval engine.

Example: open last week's stock-analysis session, see its recorded summary and
the entry it contributed, then follow that entry to its current state. If it
was later corrected/revoked, show both historical contribution and current
status rather than rewriting what happened last week.

## Tasks

- [x] W3.1 Audit/extend existing notebook/revision and entry-list/undo API
  contracts. Add pagination/filtering needed beyond the current capped listing.
  Distinguish durable entries, scratch and revoked entries; do not label all
  listed rows as currently recalled facts.
- [x] W3.2 Add agent/contact and active/revoked filters, bounded readable values
  and explicit provenance states. Verify source links belong to the selected
  agent/contact. Agent-wide notebook scope must remain visibly different.
- [x] W3.3 Reuse notebook hash/conflict handling. For durable corrections choose
  an audited edit or supersede contract in W0, with optimistic concurrency,
  operator attribution and truthful citations. Revoke is idempotent and excludes
  future recall/search, not a hard erase of every related source.
- [x] W3.4 Build a bounded session-learning read projection using recorded
  source_refs, revisions, summaries and extraction/persistence receipts.
  Add minimal future provenance if needed; never infer missing historical
  writes solely from timestamps or extraction text.
- [x] W3.5 Render learning/not-yet-closed, completed-no-change, partial/failed
  and legacy-not-recorded states distinctly. Session-close learning is
  background work; completed chat does not prove learning already finished.
- [x] W3.6 Connect session contributions to current memory records and existing
  trace evidence. Missing/deleted sources show an honest limitation. No raw
  secret-bearing extraction payloads or unbounded transcript duplication.

## Verification

- Agent switch/contact filters and foreign IDs cannot leak another scope.
- Correct/revoke, then start a relevant new run: no obsolete eligible entry;
  an already-admitted run retains its frozen notebook/context snapshot.
- Simultaneous edit versus learning cannot silently overwrite newer state.
- Partial learning shows only confirmed persisted changes as saved; proposals
  remain proposals. Missing legacy evidence displays "not recorded".
- A source-deleted entry and an entry citing several sessions have truthful
  attribution; per-session lists do not imply exclusive ownership.
- UI explicitly says retained history can permit later relearning. No
  "forget everywhere" promise; no change to independent triples/Vault documents.

Browser-check both settings and session views with small and large fixtures,
empty/error/loading states, keyboard access and a narrow viewport.
