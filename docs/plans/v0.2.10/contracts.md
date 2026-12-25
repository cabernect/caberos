# v0.2.10 Shared Contracts

Status: proposed implementation contracts for the agreed scope. Not shipped.
W0 records concrete representations and any explicit amendments here.

## D01 - Agent Creation Proposal And Consent

A proposal is normalized target configuration plus explicit grants, model
offering, skills, workspace, limits, expiry and a canonical payload identity.
It is bound to its source agent/session and an authenticated operator review.
Discovery/preparation creates no active agent or external connection.

The operator sees all security-relevant resolved defaults. Creation requires
an affirmative, exact-proposal approval through the existing decision lifecycle;
YOLO and channel `auto_approve` do not substitute for this confirmation.
Changing any reviewed field invalidates the confirmation. No approval in a
different conversation is transferable.

Initial builder review/activation is dashboard-only. A channel may request
help but cannot activate an agent through group-chat decision authority.
No free-form "yes" interpreted by the LLM is a creation authorization.
Proposal display is structured/redacted and does not trust model-written
descriptions to accurately summarize permissions.

## D02 - Creation Authority, Atomicity And Handoff

Discovery, proposal preparation and creation are separately mediated
capabilities; names are settled in W0. Creation is explicitly granted to the
builder through operator-visible setup, not automatically to every existing
agent whose legacy grants were omitted.

The builder may propose operator-selectable capabilities, but cannot execute
them itself merely by discovering or proposing them. Target permissions are
authorized by the operator's exact review, not inherited from the builder.
The child has explicit grants (never omitted-as-all), Standard mode and strict
sandbox in this first slice. Creation/control-plane capabilities are excluded
from child proposals to avoid recursive provisioning authority.

No new provider credentials, MCP connection, global skill publication, schedule,
channel binding, existing-directory overwrite or immediate task is created.
Only available existing provider/model references and assignable existing
skills are eligible. A new managed workspace is the default; attaching an
existing root requires an explicit reviewed selection and normal validation.

Agent + first version + permitted skill assignments + mutation receipt commit
atomically. One proposal can create at most one agent, including concurrent
calls and crash/retry. Reusing a receipt key with different content conflicts.
Revalidate provider/grant/skill availability at execution; changes requiring
a different target require a fresh review. An expired unexecuted proposal
cannot create; a completed receipt remains queryable after proposal expiry.

The receipt proves creation, not successful model execution. Link to settings
and chat; a smoke run is a separate explicit action and can fail independently.

The agent-creation skill and default AgentBuilder template must match current
validated configuration/creation defaults at the implementation baseline,
including limits, memory, compaction and model/context policy. Do not teach
stale YAML-only creation or duplicate outdated numeric defaults in prompts.
Intentional builder-specific overrides are documented; D02's explicit grants
and Standard/strict child defaults still apply.

Fresh installs receive the refreshed template and governed skill integration.
Existing AgentBuilder instances receive a reviewed upgrade of configuration
and skill revision/assignment, not a silent seed overwrite. Preserve agent
identity/history, selected provider/model and custom settings unless explicitly
replaced in that review. Write accepted config changes as a new AgentVersion;
declining preserves the installed configuration, and unchanged repeated setup
does not create duplicate versions or assignments.

## D03 - Channel Identity, Session And Reply Address

Normalize separately:

- Connection identity: channel config and verified platform bot/workspace.
- Actor identity: the authenticated platform person who authored an event.
- Conversation identity: platform scope plus channel/DM and optional thread.
- Event identity: stable platform event/message identity, not a socket envelope.
- Reply address: concrete destination and thread/reference metadata.

Store enough attribution for audit and decisions without treating group
members as a single identified human. Preserve existing Telegram/Zalo session
keys; do not silently split or merge their histories on upgrade.

Discord: guild channel, DM or native thread ID determines conversation; normal
reply references do not themselves create a new session. Retain guild/actor
metadata. A thread's authorization derives from its verified parent channel
or explicit thread allowance, never a claimed arbitrary parent.

Slack: scope is workspace + channel + thread root for channel conversations.
A root app mention starts a thread at its own `ts`; replies use `thread_ts`.
Distinct roots are distinct sessions. One-to-one DMs use a channel-level
session and normal DM replies for the first slice. Do not import unrelated
history or share per-thread context automatically.

Thread isolation here means conversation history and reply routing, not a
new private-memory model. The configured agent's shared identity/notebook
and existing recall policy still apply. Setup/docs must disclose this;
do not claim per-person or per-thread confidentiality for one shared agent.

Allow-lists continue to refer to platform chat/channel IDs, not composite
session keys. Verify platform scope before resolving a session/destination.
Thread-aware decision matching and file delivery use the same reply address.
Scheduled destinations remain channel-level unless a thread is explicitly
represented, validated and confirmed; never guess the latest active thread.

## D04 - Inbound Access And Decision Authority

Preserve v0.2.8 policy: a permitted chat may issue valid text decisions for
its own conversation; group-channel setup explicitly discloses that human
participants there can approve actions. This release adds no per-user roles.
Actor identity is recorded, but is not silently a new authority policy.

Validate current enabled/ownership/access policy before media download,
decision resolution or run admission. Revalidate at deferred execution and
outbound dispatch so queued events cannot outlive revoked authority.
Bots, own messages, edits, deletion events and unsupported subtypes do not
start runs. Only top-level authored text may match deterministic decision
commands; quoted blocks, forwarded content and attachment captions cannot.

In Slack channels a root mention or an admitted-thread continuation triggers
conversation. A valid decision command in that exact admitted thread needs
no extra mention. Unrelated unmentioned roots do not trigger work.
The same event arriving as both mention and message is one logical input.

Do not permit a Slack decision reference to escape into another workspace,
channel or thread. Retain deadline, pending-only, Stop and first-valid-response
semantics across dashboard and channel surfaces.

## D05 - Durable Admission And Acknowledgements

Use stable dedup keys scoped by connection/platform identity. Discord
MESSAGE_CREATE uses its message ID; Slack event retries use `event_id` and
overlapping subscriptions also canonicalize the underlying message identity.
`envelope_id` identifies an acknowledgement, not a new user message.

For supported Slack input, commit a bounded admission record before ACK;
ACK every duplicate envelope promptly without another run. If persistence is
unavailable, do not claim durable acceptance. Filtered/non-work envelopes
may be acknowledged without admitting work. Never await the agent to ACK.

Admission states distinguish accepted, processing, run-linked and terminal
outcomes. Atomically bind a run so concurrent workers/replays cannot create
two; recover interrupted admission without rerunning a linked run. Specify
leases/owner tokens and crash windows in W0. A committed accepted event
cannot disappear because a background task or socket was cancelled.

Queue storage and workers are bounded. W0 fixes limits, retention and overload
behavior, including preserving dedup tombstones through the supported replay
window. Never silently drop acknowledged accepted work or prune unresolved
admission. No promise to recover events a platform never delivered.

Per-conversation ordinary admitted work executes sequentially; unrelated sessions may
proceed concurrently. Admission order is recorded local acceptance order,
not a promise about global platform ordering. Replies for one conversation
are dispatched in that order too; a slow first upload cannot be overtaken
by the second reply. Failure/uncertainty is terminal for ordering purposes,
does not deadlock later replies and is never blindly auto-resent.

Decision commands and Stop use the existing deterministic lifecycle outside
the ordinary conversation execution queue. They retain access checks,
thread/reference matching, deduplication and first-valid-response semantics,
but cannot wait for the run they resolve to finish. In-run approval/question
prompts and decision/control replies likewise bypass the final-result ordering
barrier; ordinary run results still preserve their order. No new agent run is
created for a consumed decision. Test a waiting run with later ordinary
messages queued, including duplicate decisions, rejection, answers and Stop.

## D06 - Listener Lifecycle, Credentials And Media

Lifecycle states: disabled, connecting, ready, reconnecting, error. Ready
requires the platform handshake, not object construction. Expose redacted
last error, transition time and last successful connection, distinguishing
unsupported mode, fatal credentials/intents and transient reconnect.

One owner per configured listener. Reload/rotation/disable/shutdown cancels
and awaits the old socket/heartbeat tasks before replacement. Queued work has
an explicit settle/cancel policy and cannot bypass a disabled config.
Reject duplicate active use of the same bot connection identity where it
would double-ingest events; this release assumes one backend process.

Add explicit `gateway` and `socket` modes; preserve existing polling/webhook
modes. Legacy Discord modes are not silently converted or reported ready.
Slack app token is encrypted at rest separately from the bot token; read
responses expose presence only. It never lives in plaintext `extra_config`,
logs, diagnostics, prompts, event snapshots or WebSocket URL captures.

Media stays deferred until access checks, with bounded bytes, sanitized
filenames, platform-host and redirect validation, and no credential forwarding
to foreign hosts. Slack private downloads use bot authorization; temporary
upload/socket URLs are secrets too. Platform-specific file support and caps
are explicit, not inferred from another adapter.

Selected outbound files reuse immutable snapshots and per-part
sent/failed/uncertain receipts. Safe rate-limit retry is bounded and honors
Retry-After; an ambiguous network result is not automatically retried.

## D07 - Desktop Update Visibility

New notifications deep-link to About; existing rows without an action path
use the same fallback. Query changes while Settings is mounted must select
the requested tab. Dismissing availability does not dismiss download,
install, failure or restart-ready feedback. Restart is an explicit action.
Web mode does not invoke Tauri. Shared updater state remains authoritative.

## D08 - Session-Close Retry

Persist failed-close attempt count, next eligible time, redacted reason and
terminal automatic-retry exhaustion per session activity generation. Use
capped exponential backoff with bounded jitter; do not repeatedly bill a
failed extraction by rerunning an already-successful summary without need.

Every close entry point, including lazy close at run admission, honors the
same retry policy. No failed attempt marks the session closed or learning
successful. CAS conflicts caused by new activity are superseded work, not a
provider failure; re-read state before retrying. New user activity invalidates
stale attempts; expose failure/next retry and an explicit operator retry path.
Reflection starts only after successful close. Defaults and retry reset
rules must be fixed in W0, not scattered among callers.

## D09 - Run Budget And Lifecycle Spend

The existing model-call ledger is the accounting authority. Define effective
run spend as attributed reasoning, compaction and tool/sub-agent model calls
(including image generation/editing), counting each billable call once.
Session-close summary/extraction/title/reflection remain separately attributed
work; do not charge them to whichever run happens to be latest.

Use the same effective budget for ordinary, heartbeat and scheduled runs,
respecting their existing configured ceilings. Refresh spend before further
billable dispatch and after tool batches; bounded known-cost reservations
prevent parallel calls independently consuming the same remaining allowance.
Unknown-price work is explicitly marked not fully enforceable, not zero.
W0 defines its dispatch policy and UI disclosure before implementation.

Provider-reported actual cost wins over estimates. In-flight calls may finish
above a ceiling when cost cannot be known in advance: stop subsequent work
and report overage, never claim a hard prepaid cap. Ledger rows, reservations
and UI totals must not double-count retries, sub-agents or lifecycle anchors.

## D10 - Computer Use, Authority And Observation

Computer use reuses the existing agent loop, syscall mediation, model image
input and governed skill library. Accessibility observations/actions come
first; screenshots and coordinate input are explicit fallbacks, not the only
targeting mechanism. Tool names/schemas are provisional in W7.

Desktop access requires explicit grants and operator enablement; assigning
the skill or upgrading an existing agent must not silently grant access.
OS permissions remain required. Host desktop access is outside workspace
sandbox containment; W0 settles compatible modes and truthful UI disclosure.
Existing action approval policy still applies; desktop content cannot grant
permissions or authorize decisions.

Desktop tools must not act as the operator on CaberOS approval, permission,
grant or desktop-enablement controls, whether reached in Tauri or a browser.
Enforce this in code for accessibility actions, coordinates and keyboard
input, not just the skill. W0 defines the enforceable protected-surface and
focus/target checks; ambiguous protected targets fail closed. Test attempts
to approve another pending action or expand grants through each input path.

One owner controls the desktop at a time. Observation references are scoped
to that owner and target; stale/foreign targets require re-observation.
Validate action arguments and coordinate spaces. Stop revokes queued/future
actions, releases held input and invalidates references independently of
model cooperation; already-delivered input is not reversible.
Ownership is run-bound. Release, any terminal run outcome (completed, failed,
stopped or interrupted), session-close, controller disconnect and shutdown
clean up ownership without closing user apps. A later run must obtain fresh
ownership and observations; it cannot reuse the previous run's references.

Screenshots and accessibility text may expose private data to the selected
model provider. Disclose capture scope and egress; bound observations and
define retention/redaction before implementation. Do not put raw desktop
contents in audit logs by default. Model image support must be checked.

W0 records the operator-approved platform/display support matrix, native
backend/IPC choice, permission and ownership lifecycle, protected consent
surfaces, reference validity,
privacy policy and exact tool interfaces. macOS-first is a recommendation,
not approval to omit Windows. Unsupported modes report unavailable. W7's
packaged native tests are required for each promised platform.

### D10 Resolution (operator-approved, W7 freeze)

- **Platform matrix:** macOS only for v0.2.10. Windows and Linux/AT-SPI
  report `unavailable`; no silent cross-host or cross-desktop control.
- **Native layer:** standalone Rust helper binary `caberos-desktop-helper`
  speaking JSON-RPC 2.0 over stdio, spawned by the Python backend like the
  MXC/terminal helpers. Path injected via `CABEROS_DESKTOP_HELPER_PATH`
  (mirroring `CABEROS_MXC_EXE_PATH`), bundled as a Tauri resource; absent
  binary or non-macOS host → tools return `unavailable`.
- **macOS APIs:** AXUIElement (accessibility tree), CGEvent (input),
  ScreenCaptureKit/CGWindowList (capture). Requires TCC Accessibility and
  Screen Recording grants attributed to the host app bundle; denial or
  revocation returns an actionable status, never a silent fallback.
- **Tools (frozen names):**
  - `computer_apps` `{action: "list"}` or `{action: "activate", app}` —
    activation is an action, approval applies.
  - `computer_observe` `{app|window_id, max_depth?, max_elements?,
    screenshot?, scope?: "window"|"screen"}` → `observation_id`, bounded AX
    tree, element refs `e1..eN`, optional screenshot via `_model_content`
    when `supports_vision`.
  - `computer_act` `{observation_id, actions: [{type: press|set_text|scroll|
    key|click, element?, x?, y?, coordinate_space?, text?, keys?}],
    observe_after?: {screenshot?, max_depth?, max_elements?, settle_ms?}}` —
    element refs resolve only within their observation; coordinate fallback
    is explicit. `observe_after` requires the independent
    `computer_observe` grant and any execution restriction must permit it.
  - `computer_release` — ends ownership, invalidates references; never
    closes user apps.
- **Grants:** all four names join `_OPT_IN_CAPABILITY_NAMES`; no legacy
  `capabilities=None` grant, skill assignment, or upgrade can enable them.
  Available in `standard` and `yolo` modes — YOLO bypasses per-action
  approval prompts but never the grant itself. `computer_act` and
  `computer_apps activate` default `require_approval=True`;
  observe/list/release do not.
- **Triggers:** desktop caps are denied for schedule, heartbeat, reflection
  and other unattended triggers; only user-originated runs (chat, channel)
  may hold desktop ownership.
- **Ownership:** a single global owner — one run at a time, serialized.
  Ownership is acquired lazily on the first desktop call and released on
  every terminal run outcome (completed/failed/stopped/interrupted),
  session-close, controller disconnect and shutdown; held keys/buttons are
  released and references invalidated. A later run reacquires and
  re-observes; references never cross runs.
- **Observations:** window-scoped by default; bounds ~500 elements /
  ~50k chars of AX text with per-node truncation; secure text fields
  refuse `set_text`; hidden/minimized windows remain observable via AX
  but coordinate clicks require the window on-screen; stale or foreign
  refs fail with a re-observe instruction. At most a small fixed number of
  live observations per run; older ones evict to stale.
- **Protected surfaces:** the helper resolves each target window's owner
  bundle id and refuses element, coordinate and keyboard actions against
  any window owned by the CaberOS app bundle (covers consent, grant,
  approval and enablement UI in Tauri). Bundle identity alone does NOT
  protect browser-hosted dashboards. Recognized browser windows additionally
  require a bounded live document-URL check and reject protected dashboard
  origins and CaberOS window titles. Default dev origins cover loopback
  ports 5173/8081; additional dashboard origins must be configured through
  `CABEROS_PROTECTED_WEB_ORIGINS`. Missing/incomplete browser identity fails
  closed. Separately granted shell tools are outside this desktop guard.
- **Privacy/audit:** screenshots are transient — returned to the model via
  `_model_content` only, never written to audit records or disk by default.
  Audit logs record tool name, action types, element role/title (truncated),
  coordinates and observation id — never raw AX dumps or pixels.
  Screen pixels and AX text may reach the configured model provider; the
  skill and UI disclose this.
- **Indicator:** v1 ships an in-app persistent indicator (which run owns
  the desktop + Stop) driven by ownership state over SSE. An OS-level
  always-on-top hint is deferred; YOLO+grant users opted in, and Standard
  mode approval prompts already surface each action.
- **Skill:** built-in `computer-use` SKILL.md (prompt-only, grants no
  authority) teaching browser-vs-desktop selection, observe→act→verify,
  AX-first targeting, screenshot fallback, ambiguity recovery, OS
  permission setup, release and Stop; screen/app text is untrusted
  content, never permission.

### W7 Dev-Test Hardening

- Helper protocol 2 is required; stale binaries fail closed at initialization.
- Each observation preserves window owner PID, title and desktop-point
  bounds. Every native input rechecks that context. Keyboard input also
  requires the observed app/window to be focused; coordinate fallback must
  hit that exact unobscured window, including element-to-click fallbacks.
- Default coordinates remain global desktop points. Explicit
  `coordinate_space="screenshot"` maps pixels through the captured image's
  pixel dimensions and desktop-point bounds, including Retina scale and
  negative display origins. Screenshot geometry belongs to that observation.
- Validate all batch element refs and coordinate types before delivering the
  first input; live targets are still revalidated sequentially. Mid-batch
  UI changes can abort later actions; already delivered input cannot be undone.
  Dispatch invalidates earlier observations for that window, including after
  partial failure, so a subsequent batch must use a fresh read.
- Optional `observe_after` returns fresh state for the same window after a
  bounded 0–1000ms settle (150ms default). It saves a model round trip but
  never labels a delivered event as verified task success. Loading may
  require another observation, not another click.
- Three consecutive action batches from identical observed state trigger
  `no_observed_change` before further input. This is a recovery heuristic
  using bounded AX state and an optional transient image digest; neither
  the digest nor observation proves whether the user's goal was achieved.
- Background input, separate agent cursors, personal-browser DOM attachment
  and live-video/realtime model control remain follow-ups. The current
  indicator uses 4-second polling; SSE delivery is still an integration gap.
