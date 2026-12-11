# W0 - Source Audit, Contracts And Fixtures

Status: planned. Depends on latest main and released baseline.
Output: source-grounded implementation map, settled contracts and isolated
fixtures. This work does not itself pass product acceptance.

## Tasks

- [ ] W0.1 Record latest main/tag commit, dirty patch identity and scope of all
  existing edits. Preserve them; no resets/stashes as an unannounced shortcut.
- [ ] W0.2 Trace schedule API and tool config through proposal hashing,
  revision persistence, occurrence execution, final output and notifications.
  Identify completion/recovery hooks, not just the in-memory done callback.
- [ ] W0.3 Trace channel ingress, platform person versus conversation identity,
  polling/webhooks, delivery results and output splitting. Fill a capability
  table for Telegram, Discord, Zalo Bot and Zalo OA: receive text, send text,
  sender authenticity, reply/thread identity, transport errors and size limits.
- [ ] W0.4 Trace dashboard decision resolution through atomic lifecycle,
  waiter notification, expiry, Stop and restart. Identify the shared service
  seam for channels without duplicating route-specific authorization.
- [ ] W0.5 Trace notebook revisions, durable-entry listing/undo/search,
  source_refs, session summaries and post-run receipts. Record exactly which
  session-to-memory links exist and which need future provenance.
- [ ] W0.6 Settle D01-D05 details: pairing UX/expiry, reference grammar/entropy,
  delivery limits/retention, retry caps/uncertainty, correction version checks
  and supported adapter scope. Record decisions here or in a linked audit.
- [ ] W0.7 Prepare fake model/channel transports and synthetic users/contacts
  with cross-agent/wrong-actor cases. Establish an egress-blocked upgrade runner
  before booting any imported database.

## Starting Points

- `backend/src/agentos/api/schedules.py`, `scheduler.py`,
  `capabilities/tools/schedule.py`, `models/schedule.py`
- `backend/src/agentos/channels/{base,registry,telegram,discord,zalo_bot,zalo_oa}.py`,
  `api/channels.py`, `models/channel_config.py`
- `backend/src/agentos/api/{approvals,elicitation}.py`,
  `syscall/decision_lifecycle.py`, `syscall/mediator.py`
- `backend/src/agentos/api/agent_files.py`, `api/observability.py`,
  `memory/{core,recall,episodic}.py`, `models/memory.py`

Source findings so far: outbound base messages have text/chat identity; the
schedule config request has no result destination; durable entry APIs already
list a capped 50 rows and support soft-revocation. Build on these rather than
claiming those features are missing entirely.

## Exit

Record exact symbols/call paths and gaps, adapter support table and reviewed
contracts. Each owner can implement its vertical slice without inventing a
different identity, consent, retry or provenance model.
