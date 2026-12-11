# Shared v0.2.8 Contracts

Status: proposed implementation contracts; no new behavior is shipped.
Definitions live in [CONTEXT](../../../CONTEXT.md). Owners and evidence are in
the [work index](README.md) and [matrix](acceptance-matrix.md).

## D01 - Execution Is Not Delivery

An occurrence identifies a schedule revision and run. Delivery identifies the
recorded result, authorized destination and send attempts. A transport retry
never creates another agent run. Existing no-destination schedules remain local.
Do not overload execution success/failure with delivery success/failure.

Proposed receipt vocabulary: not requested, pending, sending, sent, failed,
uncertain. Final enum/schema is a W0 decision. A restart during sending can
mean uncertain, not automatically failed or safe-to-resend.
For chunked text, retain part-level outcomes so a later-part failure cannot
cause automatic resend of already-confirmed parts.

## D02 - Destination And Actor Are Different

A destination is a configured connection/conversation authorized to receive
specific output. A decision actor is a verified platform user linked to the
operator. Receiving messages, owning an allow-listed chat or knowing a decision
reference is not sufficient approval authority.

Bind identity to installation, connection, platform user and conversation;
separate group/chat IDs from person IDs. Use revocable operator setup with
short-lived single-use pairing proof, completed through the authenticated
dashboard and verified channel event. W0 chooses exact UX/token lifetime.
Never send pairing secrets to the model or grant authority from display names.

Changing/revoking a connection invalidates affected authorization. Recheck
before external sends and decision resolution. No cross-agent/channel fallback
or automatic external destination selection from the request's origin.

## D03 - Text Is A Decision Protocol, Not Model Input

Proposed canonical syntax:

```text
approve A7
reject A7
answer Q3 Vietnam
```

References shown here are examples, not a required identifier length.
Real references must be unambiguous within their bound installation/connection
and not easily enumerable. They are correlation aids, never bearer authority.

Parse reserved commands before model dispatch, normalize command case and
whitespace, preserve answer content, and validate structured question options.
For multiline answers, the remainder after the question reference is the body.
Do not accept `yes`, quoted commands, edited messages or unsolicited bare
numbers as permission. Invalid reserved commands receive deterministic help,
not model execution; ordinary non-command messages retain normal chat routing.

Use existing atomic pending-only decision transitions plus current waiter,
deadline and authorization checks. First valid resolution wins. Return recorded
status for duplicates/conflicts. Do not weaken channel `deny`, configured
auto-approval behavior, per-agent policy or mandatory gates to enable replies.

## D04 - External Effects And Recovery

Confirmation binds exact task/destination/content scope. Task authorization
and output-delivery authorization are distinct. The initial slice delivers
bounded final text; required W6/D06 extends this to explicitly selected files.
Neither forwards internal thoughts, transcripts or arbitrary raw tool output.
No generic send-message agent tool is required.

Use durable dispatch identity and ownership so concurrent workers cannot both
send the same pending attempt. Do not hold a DB transaction across network I/O.
Provider acknowledgments/message IDs are evidence of acceptance, not reading.
If acceptance is ambiguous, show uncertainty; explicit operator resend warns
about possible duplicates. W0 defines transient/definitive failure classes,
bounded backoff and retry lifetime per adapter.

No final answer or failed/stopped execution must not manufacture a successful
report. Keep local run outcome and normal notifications; W0 defines any
separately consented external failure notice, excluded from final-result
delivery unless explicitly implemented.

## D05 - Current Memory Is Not Session-Owned Memory

Agent notebook is shared across that agent's channels; durable entries retain
contact/agent scope. Session learning is a projection of recorded summaries,
source-backed contributions and persisted changes, not all memory currently
visible to the agent and not an extra notebook.

Use explicit source-message/revision/receipt evidence for attribution, not
time proximity. Label uncertain/incomplete legacy attribution and distinguish
"no changes", "not recorded", "still learning" and "failed".
Editing affects future runs, never already-frozen input or historical receipts.

Entry revocation removes future entry recall/search eligibility, not underlying
history, triples, notebook revisions or the possibility of later relearning.
An operator correction must not retain old citations as if they support the
new claim; record correction attribution and concurrency semantics.

## D06 - Channel Media Is Explicit Scoped File Transfer

Status: planned; implementation choices are gated by W6.1/W6.2.
See [W6](06-channel-media.md) for tasks and acceptance boundaries.

Inbound media uses existing attachment staging after channel access checks,
with bounded platform downloads, safe filenames and no implicit content
injection into prompts. File metadata/content never grants decision authority.

Outbound media uses structured, authorized file selections, not paths scraped
from model prose. Bind selections to the source run/session and destination;
validate source containment and pin immutable bytes/hash before sending.
The selection interface (final-result manifest or mediated capability) must be
settled before coding. Existing schedules remain text-only unless their file
content policy is explicitly configured and confirmed.

Apply D01/D04 to each text/file part. Retry uses retained original bytes, never
another model run or whatever now exists at the old path. Unsupported/expired
files and uncertain acceptance remain visible. Audit each adapter/direction;
Telegram photos/documents are required, other platform parity is not assumed.
