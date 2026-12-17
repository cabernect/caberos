# W2 PR review hardening evidence

Date: 2026-12-17. Branch `feat/channels-w2`, PR #134 plus this review-fix
working tree. This records targeted hardening after review of the completed
W2 implementation; it is not a release claim.

## Review findings covered

1. Disabling or delisting a channel while its linked run was still executing
   no longer permits the cached adapter to deliver the result. The drain now
   revalidates the admission's exact owning `ChannelConfig`, enabled state,
   registry ownership and current chat access immediately before execution
   and again immediately before reply/notice dispatch.
2. Deleted-connection admissions cannot execute through a replacement
   connection for the same `(platform, agent_id)`: the recorded
   `channel_config_id` must still match both the live config and the active
   registry object.
3. The global admission cap now counts every nonterminal admission state
   (`accepted`, `processing`, `run_linked`, `delivering`), so linking a run
   does not free worker capacity while its worker remains active.
4. Selected-file snapshot failures and failed/uncertain file delivery parts
   are included in the terminal admission outcome even when text delivery
   succeeded.
5. Dedup-key lookup happens before capacity checks, so replaying an already
   admitted event at a full backlog remains an ACKable duplicate. The unique
   constraint remains the race-closing backstop.
6. File-only replies whose snapshots are all unavailable no longer return
   early as merely skipped "nothing to deliver": snapshot failure statuses are
   committed, `file_errors` is returned, and the result is not marked skipped
   when selection failures exist. The drain settles failed with operator
   visibility.

## Regression evidence

`tests/test_channel_admission.py::TestAdmissionReviewRegressions` adds red-first
coverage for:

- duplicate replay while the per-conversation backlog is full;
- `run_linked` and `delivering` rows counting against the global cap;
- deleted config A not executing through replacement config B;
- disable-during-run and delist-during-run both preventing delivery;
- an unavailable selected-file snapshot turning a file-only delivery into
  terminal `failed` with operator-visible error detail through the real
  `deliver_run_reply()` helper rather than a mocked delivery result.

The initial red run failed the dedup, global-cap, disable/delist-during-run and
file-outcome cases; the replacement-connection test needed a fixture transaction
correction before it could execute cleanly. After the production fix the whole
selection passed (**7 passed**). The follow-up real-helper file-only test was
also red first (`completed` instead of `failed`) before the empty-payload
commit/result fix.

## Gates

| Gate | Command | Result |
|---|---|---|
| Backend lint | `cd backend && uv run ruff check src/ tests/` | Pass |
| Backend format | `cd backend && uv run ruff format --check src/ tests/` | Pass, 411 files |
| Focused channel matrix | `cd backend && uv run pytest -q tests/test_channel_operations.py tests/test_channel_lifecycle.py tests/test_channel_admission.py tests/test_channels.py tests/test_channels_external.py tests/test_delivery_decisions.py tests/test_channel_media.py` | **252 passed** |
| Backend full suite | `cd backend && uv run pytest -q` | **2385 passed, 4 skipped** — rerun after the file-only snapshot follow-up |
| Frontend lint/build | not run | Not applicable — no frontend source or UI copy changed |
| Website build | not run | Not applicable — no website content changed |
| Browser QA | not run | Not applicable — no browser-visible UI behavior changed |

## Isolation and limits

- Tests use disposable in-memory SQLite, fake adapters and controlled run
  completion barriers; no real platform round-trip is claimed.
- The global bound is enforced at admission time through durable nonterminal
  state counts. It bounds admitted active work in the single gateway process;
  D06 still assumes one backend process.
- Revalidation closes the config/replacement/cache race before execution and
  dispatch. It cannot make an already-emitted platform API call atomic with a
  concurrent operator config update.
