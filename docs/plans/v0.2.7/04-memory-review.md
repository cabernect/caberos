# W4 - Review And Finish The Memory Refactor

Status: planned; substantial candidate code already exists uncommitted.
Depends on W0 inventory/D06, not W1-W3 implementation.
Owns A13-A16.

## Operator Outcome

"I can understand what the agent remembers, correct it, and trust that new work
uses my changes without rewriting the context of work already running."

## Review Before Adoption

- [ ] W4.1 Inventory each dirty hunk and its originating behavior/test; classify
  keep, revise or exclude. Separate memory core/recall, trace receipts, UI/docs
  and unrelated file/settings/room changes. Preserve excluded work locally.
- [ ] W4.2 Review identity/notebook separation against actual prompt assembly.
  Configured soul/persona/task appears once; MEMORY.md holds curated knowledge.
  Update glossary only when this behavior is settled.
- [ ] W4.3 Review legacy identity-wrapper migration and historical restores:
  retain original revision evidence, validate ownership/hash, reject corrupt
  pins, preserve oversized bytes and avoid paid startup cleanup/truncation.
- [ ] W4.4 Verify notebook refresh once per admitted run, frozen throughout
  reasoning/tools; later runs in the same session see the latest valid revision.
  Per-run manifests remain accurate after newer notebook edits.
- [ ] W4.5 Review relevance inputs/bounds for durable entry recall: follow-up
  messages use bounded permitted context; summary fallback cannot import a
  different contact's transcripts. Retrieval is evidence, never authority.
- [ ] W4.6 Preserve incremental coverage: learn only new evidence, covered
  context is not new evidence, successful publication advances coverage;
  failure/conflict/rejection retains required evidence for an honest retry.
- [ ] W4.7 Keep episodic summaries/history independently searchable and
  attributed. Distinguish active conversation compaction from session-close
  episodic summary and distinguish both from curated notebook changes.
- [ ] W4.8 Review Traces Messages receipt output for strict redaction/bounds
  and accurate labels: extraction proposal, not proof of saves; old receipts
  say output unavailable. No separate learning runs/table/results card.
- [ ] W4.9 Explain agent-wide notebook use across channels in Memory settings
  and bilingual docs. Rooms have the ordinary lifecycle; private transcript
  and contact-entry retrieval rules remain enforced.

## Candidate Files

`memory/{core,recall,auto_extract,episodic}.py`,
`harness/{base_prompt,context,loop,memory_prompts}.py`, `pipeline.py`,
`models/{core,session,execution_manifest}.py`, memory capabilities,
`services/model_ledger.py`, `api/observability.py`,
`frontend/src/components/{RunMessages,SettingsOverlay}.tsx`,
memory docs and `docs/run-flow.html`.
These are review targets, not authorization to stage every change in them.

## Verification

- Rerun/extend `test_core_memory.py`, `test_memory_layers.py`,
  `test_session_close_learning.py`, `test_memory.py` and
  `test_skill_reflection.py` against the isolated accepted patch.
- F06: two runs/one session, mid-run edit, legacy migration/restore, corrupt or
  foreign revision, over-budget notebook, CAS conflict and duplicate close.
- F06/F08: direct chat, Rooms, external channel contacts, private sentinels,
  a no-new-evidence close and a failed publication followed by retry.
- Assert persisted notebook/entry IDs/revisions separately from raw extraction
  text. Credential-like proposals never leak through receipts or errors.
- Frontend Memory settings and RunMessages tests plus real-browser inspection
  of current/historical output and corrections.

## Exit

- [ ] Review decisions are recorded and no unrelated dirty hunk is adopted.
- [ ] Incremental and episodic behavior is demonstrated, not just documented.
- [ ] Snapshot/migration/restore guarantees and contact isolation pass.
- [ ] UI, glossary, prompt assembly and bilingual docs use the settled terms.
- [ ] Receipt visibility does not imply a new learning/reporting subsystem.
