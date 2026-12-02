# Selected Room Contracts

## D03 - Shared File Authority

Room shares copy selected bytes into managed app data beside the database.
They never point a recipient at a source workspace or at a mutable live file.
Every share has a server-generated identity, SHA-256, byte size, safe display
name, MIME type, operator attribution and immutable source metadata.

Uploads publish ordinary attachments. Output sharing names a same-room
invocation, not an arbitrary agent or host root. Workspace paths are relative
to that run's recorded workspace; unknown roots, traversal and symlink paths
are rejected. Workspace provenance means "selected from this run's workspace",
not proof that the run produced an otherwise untracked file. Artifact shares
must name an exact revision belonging to that agent and workspace. Copies
survive live-file edits, artifact restore, source deletion and membership
changes. Ordinary files are never silently adopted as tracked artifacts.

The completed-room-run hook can publish the latest artifact revision produced
by that run, attributed to its originating invocation/operator. It reuses these
source, membership and storage checks and skips revisions already published.
It does not scan or publish arbitrary workspace files or private-chat outputs.

Publication requires an authenticated operator, an active room and current
source membership. Existing shares remain readable in archived rooms and
after the source member is removed or deleted. Every list/preview/download
checks the containing room and authenticated operator; a share ID alone grants
nothing. Shares are available to current and later room members only through
an operator-addressed assignment's explicit file selection.

Publishing creates a timeline note and no model run. Assignment admission
validates all selected share IDs/bytes before fan-out. It freezes the selection
and supplies byte-identical copies through the existing attachment pipeline.
Retries retain the original selection. Metadata carries the room-file identity
and hash; prompt context contains provenance, never automatic binary contents.
Recipient workspaces, browser sessions, credentials and tool grants stay
unchanged. A staged copy is not an editable view onto the immutable room share.

Managed snapshots are retained indefinitely in this version: archive, member
removal and agent deletion never clean up shares or source files. No share
replacement, hidden synchronization or automatic garbage collection is added.
Missing or hash-mismatched snapshot bytes return 410; a preview/download never
falls back to live source bytes. The existing bounded preview renderers retain
their unsupported/best-effort labels.

Backups must include `room-files/` beside the database, not just the database.
There is no automatic orphan reaper: a publication interrupted between the
filesystem write and database commit can leave an unreferenced snapshot.
Room quotas count registered shares. Cleanup must not guess that a retained
snapshot or a source file is safe to delete.

## D05 - File Bounds And Compatibility

- 20 MiB per shared file; image uploads additionally retain the 15 MiB limit.
- 100 shares and 100 MiB total retained share bytes per room.
- At most 8 selected shares and 40 MiB of input bytes per assignment.
- Reject before reading/materializing beyond the limit. Uploads use a bounded
  request stream rather than an unbounded multipart body.
- New share and message/share association tables use ordinary SQLAlchemy
  metadata initialization for SQLite/Postgres; no existing message column or
  old attachment representation is rewritten.

These bounds keep snapshot/staging memory finite while allowing typical
documents and images. Larger inputs fail explicitly rather than truncating.

## API Shape

All endpoints require the normal operator session.

- `POST /api/rooms/{room}/files/upload?filename=brief.txt`: raw request bytes.
- `POST /api/rooms/{room}/files/from-output`: `{invocation_id, path}` or
  `{invocation_id, artifact_id, revision_id}`; optional `expected_sha256`
  rejects a changed live source rather than publishing unexpected bytes.
  This is a full 64-character digest. Artifact history's abbreviated display
  hash is not valid input; immutable revision IDs already pin exact bytes,
  whose full stored hash is verified by the server.
- `GET /api/rooms/{room}/files`: retained immutable share metadata.
- `GET /api/rooms/{room}/files/{file}/preview`, `/raw`, `/pdf-page/{page}`:
  existing preview payloads and exact authorized snapshot bytes.
- `POST /api/rooms/{room}/messages` adds ordered `file_ids`; duplicate message
  keys with different files conflict. Explicit retries copy the source links.

Not-found/foreign room/file/invocation IDs return 404; malformed source or
selection returns 422; archived/unavailable source or hash conflicts return
409; missing/corrupt retained bytes return 410; size/count limits return 413.
Source errors expose no host paths. These decisions resolve W4's D03 and file
portion of D05; they do not claim that W0's other release gates are complete.
