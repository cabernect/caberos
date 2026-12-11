# v0.2.8 W5 Integrated Verification — Candidate Freeze

Date: 2026-12-09. Candidate: `feat/v0.2.8` @ `e9ef5f6` (clean tree at freeze).

## Environment

- macOS arm64 (Darwin 27.2.0), Python 3.12.11, Node v22.23.5 (nvm — website
  Astro requires >=22.23.4; default shell Node v22.22.3 fails the check).
- Live dev instance: backend `:8081`, frontend `:5173`, real
  `backend/data/agentos.db`. Isolated fixture runs use separate ports/DBs —
  the dev DB is never replaced for QA.

## Commits on candidate (since v0.2.7 baseline `66c2fb0`)

- `4cf5fec` feat(channels): media send/receive across all adapters (W6)
- `75b49d1` fix(observability): reconcile spend totals to the call ledger
- `7203657` feat(harness): tell channel runs their delivery context
- `e9ef5f6` feat(conversation): compact button for channel sessions

Earlier W1–W3 work was committed previously on this branch.

## Supported adapter / mode matrix (frozen)

| Adapter | Inbound | Outbound text | Outbound files | Channel HITL | Notes |
|---|---|---|---|---|---|
| telegram | polling + webhook | yes | yes (photo/doc, 15/20 MiB) | yes | media captions never trigger commands |
| discord | webhook only (no gateway polling) | yes | yes (multipart, ~25 MiB/file) | yes (shared webhook receiver) | platform limitation: no gateway polling |
| zalo_bot | polling | yes | yes (sendPhoto/sendFile) | yes | stickers/voice → visible notice |
| zalo_oa | webhook | yes | yes (upload→cs-message; img ≤1 MB, docs ≤5 MB, md5 verified) | yes (shared webhook receiver) | platform limitation: tighter file caps |

File delivery requires the opt-in `channel_send_file` capability per agent;
schedules require `result_destination.file_policy: "selected"`.

## Deferred scope (explicit)

- Discord gateway polling (webhook-only inbound); Zalo OA oversized-media
  auto-conversion; Telegram albums as one message.
- Live platform round-trips remain operator-run checks (fake transports
  cover deterministic behavior in tests).
- Per-run `max_cost_per_run` ceiling still counts reasoning-loop cost only
  (media calls not metered against it) — flagged follow-up, not a gate.

## Fixture provenance

- Unit/integration fixtures: in-repo `backend/tests/` (fake adapters, fake
  models) — see per-suite evidence.
- Upgrade fixture: **not yet generated** — W4.4 requires a synthetic
  v0.2.7 DB built from the released tag; pending (W5.6).

## Gate results (W5.8 partial — run during freeze)

- Backend `ruff check` + `ruff format --check`: clean.
- Frontend `npm run lint`: warnings only (pre-existing fast-refresh /
  require-yield warnings, no errors). `npm run build`: pass.
- Website `npm run build` (Node 22.23.5): 65 pages built, pass.
- `backend pytest -q` full suite: **2215 passed, 4 skipped** (367s),
  warnings only (pre-existing deprecations).
