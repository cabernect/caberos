# W1 - Scheduled Result Delivery

Status: planned. Depends on W0 D01/D02/D04. Owns A01-A05.

## Experience

Existing schedule form/proposal: optional "Result destination", default
"CaberOS only". Choose a verified configured conversation, not a raw chat ID.
Existing occurrence history shows separate execution and delivery outcomes,
attempt time, bounded error and an authorized delivery-only retry action.
Reuse existing notifications; no new notification dashboard or agent send tool.

Example: a 09:00 report completes at 09:02, but transport fails. The run remains
completed and its report readable. Retry sends the same report, not another
paid model call. No destination means no send attempt or new external effect.

## Tasks

- [ ] W1.1 Extend the canonical schedule config/normalizer and validation with
  optional destination reference/content scope. Include it in revision/proposal
  identity, preview, create/update/read and duplicate semantics. Older absent
  fields normalize to local-only; duplication must not silently activate sends.
- [ ] W1.2 Add authenticated destination selection using D02. Bind task agent
  and connection; fail closed for disabled/foreign/revoked destinations.
  Changing destination requires confirmation, not silent task-text inference.
- [ ] W1.3 Persist the immutable deliverable reference/snapshot and send
  attempts with occurrence/run/revision correlation. Define recovery when
  execution finishes before the delivery record commits, and when the gateway
  exits after sending but before acknowledging it locally.
- [ ] W1.4 Dispatch through existing channel adapters outside the model loop.
  Revalidate authorization, redact output, respect text limits and persist
  multipart/provider acknowledgments. Reuse notification code only where its
  contract actually fits; notification preferences do not silently cancel
  explicitly requested result delivery.
- [ ] W1.5 Implement D04 worker ownership, bounded safe retries and uncertain
  outcomes. Operator retry requires auth, retained payload, current destination
  authorization and an explicit possible-duplicate warning where applicable.
- [ ] W1.6 Extend schedule editor, conversational proposal card and occurrence
  details. Clearly label failed send versus failed run and local-only links.
  Test-run/preview must not send real messages unexpectedly.

## Verification

- No destination: existing execution/notifications unchanged, zero adapter calls.
- Exact confirmed destination: one logical delivery, receipt tied to the actual
  occurrence; stale proposals and foreign destination IDs are rejected.
- Provider rejects, accepts, times out ambiguously, or partially sends chunks:
  correct recorded outcome; retries never invoke `run_agent`.
- Concurrent dispatch/restart cannot silently double-send; expired payloads
  report unavailable rather than regenerate a different report.
- Stopped/failed/empty-output runs do not send a fabricated completed report.
- Pausing a schedule stops future occurrences, not already-requested delivery;
  revoking its destination blocks pending delivery. Explain these separately.

Use fake transports for automated verification; live delivery requires explicit
operator approval. Demonstrate the existing UI with an isolated local fixture.
