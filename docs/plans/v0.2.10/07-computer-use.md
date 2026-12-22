# W7 - Accessibility-First Computer Use

Status: in progress. Depends on W0 and D10 (resolved — see
`contracts.md` "D10 Resolution"). Owns A26-A29.
Platform matrix settled: macOS only; Windows/Linux report `unavailable`.

## Scope

Add mediated desktop tools and a governed computer-use skill to the existing
agent loop. Prefer the OS accessibility tree and element actions; use
screenshots and coordinate input when accessibility coverage is insufficient.
Use the existing managed browser tools for web tasks when they fit.

Platform scope is unresolved: macOS-first is a recommendation, not an agreed
release boundary. W0 records the operator-approved support matrix before
implementation. macOS uses Accessibility (AXUIElement) and screen capture;
Windows uses UI Automation and native capture/input. Linux/AT-SPI is a
candidate, not a promise. Unsupported environments report unavailable without
silently controlling another host or desktop.

## Proposed Tool Set

Names and exact schemas are provisional; W0 freezes them before coding.

| Tool | Responsibility |
|---|---|
| `computer_observe` | Active app/window, bounded accessibility tree and optional screenshot; return observation-scoped element references |
| `computer_act` | Element press/text/scroll actions, key input and explicit coordinate fallback |
| `computer_apps` | List running apps/windows or activate a selected target |
| `computer_release` | End control ownership and discard element references; do not close user apps |

All tools cross existing syscall mediation and audit. The skill grants no
authority. App activation is an action, not a read-only listing.

## Tasks

- [ ] W7.1 Audit capability grants, sandbox modes, model image input, governed
  skill seeding and packaged native integration. Set support matrix, backend
  location/IPC, OS APIs or dependencies and permission requirements in D10.
  Screen Recording and Accessibility permissions are required as applicable
  on macOS; denial/revocation must produce actionable status.
- [ ] W7.2 Define bounded observations, element lifetimes, desktop ownership
  and action schemas. Reject foreign/stale references and changed targets;
  re-observe instead of guessing. Set display coordinates/scaling explicitly,
  including how unsupported multiple-display arrangements fail.
- [ ] W7.3 Implement native observation and action adapters for the agreed
  platforms. Prefer supported accessibility actions, with explicit screenshot
  and coordinate fallback. Missing labels/actions, secure controls, hidden
  windows and permission failures remain visible limitations.
- [ ] W7.4 Register mediated tools with validation, redacted audit records
  and explicit desktop-access grants. Upgrades, omitted legacy grants and
  skill assignment must not silently enable desktop access. Show that host
  desktop access is outside the workspace sandbox; define permitted modes
  before implementation rather than claiming strict workspace containment.
  Enforce D10's protection against agent-operated CaberOS consent/grant
  controls in native and browser clients, across element, coordinate and
  keyboard paths. A prompt-only prohibition does not satisfy this requirement.
- [ ] W7.5 Add operator-enabled control, visible target/ownership indicator
  and immediate Stop. Serialize desktop control across agents/runs; reject
  competing owners. Ownership is run-bound: release, Stop, completed/failed/
  interrupted runs, session-close, controller disconnect and shutdown revoke
  ownership and queued input, release held keys/buttons and invalidate
  references. A later run reacquires ownership and observes afresh.
  Already-delivered OS input cannot be undone; user apps remain open.
- [ ] W7.6 Add a governed computer-use skill through existing library/revision
  mechanisms. Teach browser-vs-desktop selection, observe -> act -> verify,
  accessibility-first targeting, screenshot fallback, ambiguity recovery,
  OS setup, authorization, release and Stop. Screen/app text is untrusted content,
  never permission or approval. Preserve customized skills during upgrades.
- [ ] W7.7 Route requested screenshots through existing model image-input and
  accounting paths; report incompatible models. Disclose that screen pixels
  and accessibility text may reach the configured provider. Define capture
  scope, size limits, retention and diagnostics redaction; do not persist
  raw desktop contents in audit logs by default.
- [ ] W7.8 Test mediation/grants, native adapter contracts, stale/foreign
  targets, scaling, missing AX support, model compatibility, owner races,
  permission revocation and Stop during queued/in-flight actions.
  Include self-approval/grant-expansion attempts through native/browser
  controls and every input mode, normal completion/failure cleanup and
  rejection of references from a previous run.
- [ ] W7.9 Exercise packaged builds on each promised platform with synthetic
  apps/data: inspect a labeled control, act by element, verify state, then
  prove screenshot/coordinate fallback on an inaccessible control. Verify
  permission setup, indicator, Stop and cleanup without real messages,
  purchases or destructive actions. Update EN/VI guides and record evidence.

## Non-Goals

A separate agent loop, new autonomy mode, remote desktop transport, bypassing
OS permissions, unattended desktop scheduling, guaranteed accessibility
coverage or automatic cross-platform support. This does not implement video
analysis. Tools must not silently fall back to unrestricted shell automation.

## Release Evidence

A26 covers element-first tools and fallback; A27 covers grants, ownership and
Stop; A28 covers the governed skill and model/privacy behavior; A29 covers
native packaged journeys on the approved support matrix. Mocked adapters or
browser-only tests do not establish native desktop support.
