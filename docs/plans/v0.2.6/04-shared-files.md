# W4 - Explicit Shared Files And Previews

Status: implemented and verified locally; [evidence](results/2026-11-27-w4-local.md).
Final integrated/platform acceptance remains W5. Dependencies: [W0](00-contracts-fixtures.md),
[W1](01-rooms-vertical-slice.md), [W2](02-context-handoffs.md).
Acceptance: A15-A16; contributes file hydration/provenance to A17-A19.

## Operator Outcome

Upload a room input or explicitly share a selected agent output, then let another
addressed member use those exact bytes without opening the source agent's
workspace to every participant. Preview/download shows what was actually shared.

## Source Targets

Room references/services from W1; `api/agent_files.py`, attachment normalization/
persistence in `pipeline.py`, `sandbox/workspace.py`, `artifacts/service.py`,
artifact/revision models and `previews.py`. Frontend upload/preview helpers,
`components/previews/PreviewPanel.tsx`, output actions and room shared-files UI.

Follow D03 for the storage/staging design. New room-share endpoints must verify
operator/source/room authority; never treat a caller-supplied host path as a grant.

## Implementation Slices

1. **Explicit publication.** Add room upload and "share selected output" actions.
   Disclose that room members, including later additions, can receive shared
   inputs. Agent final text is shared; ordinary workspace files are not
   auto-published. Eligible tracked artifact revisions produced by a completed
   room run are published idempotently under the same source/membership and
   storage checks. Unrelated workspace/private-chat outputs are excluded.
2. **Freeze and attribute.** Capture selected authorized bytes or an immutable
   artifact revision under D03. Record source, producing run, type/name and
   revision/hash where available. Ordinary files stay ordinary attachments.
3. **Scoped recipient access.** Supply selected inputs to the addressed run
   through contained snapshots/staging or the approved scoped read interface.
   Keep the member's pinned workspace, browser and credentials unchanged.
4. **Shared-files surface.** List authorized room references, open existing
   previews and download the exact shared version. Preserve visible unsupported/
   best-effort preview limitations. Link to source/revision when authorized.
5. **Lifecycle and containment.** Implement retention/missing-source/cleanup
   behavior chosen in W0 without deleting source workspace files. Room archive,
   member removal or agent deletion cannot silently mutate frozen shares.
   Apply existing size/type limits plus D05 bounds before materializing bytes.

Do not build a shared writeable workspace, synchronization engine or bulk
cross-agent file browser. A later share can reference a newer revision, but it
cannot overwrite the meaning of an older timeline reference.

## Verification

Use F02, F03 and F05. Suggested suite:
`backend/tests/test_room_files.py`, existing preview regressions and room
share/preview frontend tests.

- A produces an output; operator shares one file/revision; B reads precisely
  that content and cannot read sibling/private source paths.
- Modify/delete the live source and create/restore later artifact revisions;
  old references retain exact bytes or explicitly documented unavailable state,
  never a silent substitution. W0 must select which storage guarantee applies.
- Reject traversal, symlink escape, forged cross-room/agent/revision IDs,
  over-limit uploads and unauthorized previews/downloads.
- Membership and source authorization are checked at the documented operation
  boundary, not only when rendering the Share button.
- Ensure previews/downloads cannot leak server paths or credentials and ordinary
  attachments are not mislabeled as tracked artifacts.
- Browser-test upload, explicit share, second-agent consumption, preview,
  unsupported format state and room reload. Use isolated data.

## Exit

- [x] Explicit cross-member sharing works without broad workspace permissions.
- [x] Immutable identity/provenance and retention rules are tested locally.
- [x] No automatic directory publication, hidden sync or source cleanup.
- [x] Existing attachment/artifact/preview regression suite passes.
- [x] A15-A16 and file-related A17-A19 local evidence recorded; complete A18-A20 acceptance remains W5.
