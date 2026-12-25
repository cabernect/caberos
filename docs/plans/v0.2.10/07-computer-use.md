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

- [x] W7.1 Audit capability grants, sandbox modes, model image input, governed
  skill seeding and packaged native integration. Set support matrix, backend
  location/IPC, OS APIs or dependencies and permission requirements in D10.
  Screen Recording and Accessibility permissions are required as applicable
  on macOS; denial/revocation must produce actionable status.
  **Done:** audit mapped grants (`_OPT_IN_CAPABILITY_NAMES`), modes
  (`sandbox_mode`/`yolo_mode`), mediation, `_model_content` vision path,
  skill seeding (`BUILTIN_SKILLS`/`reconcile_skills`), Tauri/PyInstaller
  packaging (`CABEROS_MXC_EXE_PATH` precedent) and run-lifecycle hooks.
  D10 settled in `contracts.md` — macOS-only, Rust JSON-RPC sidecar.
- [x] W7.2 Define bounded observations, element lifetimes, desktop ownership
  and action schemas. Reject foreign/stale references and changed targets;
  re-observe instead of guessing. Set display coordinates/scaling explicitly,
  including how unsupported multiple-display arrangements fail.
  **Done:** frozen in the D10 Resolution — `computer_apps`/`computer_observe`/
  `computer_act`/`computer_release` schemas, `eN` element refs scoped to
  `observation_id` + owning run, fingerprint re-validation at act time,
  8 observations/run + 5-min TTL, window-scoped capture, whole-CaberOS-app
  protected surfaces enforced for element/coordinate/keyboard paths.
- [x] W7.3 Implement native observation and action adapters for the agreed
  platforms. Prefer supported accessibility actions, with explicit screenshot
  and coordinate fallback. Missing labels/actions, secure controls, hidden
  windows and permission failures remain visible limitations.
  **Done:** `caberos-desktop-helper` (Rust, `frontend/src-tauri/src/bin/`,
  JSON-RPC over stdio) implements observe/act/apps/screenshot/permissions/
  release_input on macOS — AXUIElement tree walk with window-scoped element
  paths + fingerprints, CGEvent input, CGWindowList+ImageIO capture,
  NSRunningApplication activation, TCC status, protected bundle-id refusal
  on element/coordinate/keyboard paths (fail-closed). Non-macOS stub
  reports `unavailable`. Verified live on macOS end-to-end through
  `HelperAdapter` (real AX tree, PNG screenshots, error paths).
  **Remaining:** packaged-resource bundling + signed-build evidence (W7.9).
- [x] W7.4 Register mediated tools with validation, redacted audit records
  and explicit desktop-access grants. Upgrades, omitted legacy grants and
  skill assignment must not silently enable desktop access. Show that host
  desktop access is outside the workspace sandbox; define permitted modes
  before implementation rather than claiming strict workspace containment.
  Enforce D10's protection against agent-operated CaberOS consent/grant
  controls in native and browser clients, across element, coordinate and
  keyboard paths. A prompt-only prohibition does not satisfy this requirement.
  **Done (backend):** four `CapabilityDef`s in `capabilities/builtin/computer.py`,
  all names in `_OPT_IN_CAPABILITY_NAMES` (legacy `capabilities=None` can
  never grant them), `_DESKTOP_CAPS` trigger guard denies schedule/heartbeat/
  reflection/sub-agent runs, `computer_act` + `activate` force approval in
  Standard mode, `desktop_control` effect class added, audit records carry
  args/results without pixels or AX dumps. Protected-surface enforcement
  lives in the adapter layer (fixture implements it; helper must match).
- [x] W7.5 Add operator-enabled control, visible target/ownership indicator
  and immediate Stop. Serialize desktop control across agents/runs; reject
  competing owners. Ownership is run-bound: release, Stop, completed/failed/
  interrupted runs, session-close, controller disconnect and shutdown revoke
  ownership and queued input, release held keys/buttons and invalidate
  references. A later run reacquires ownership and observes afresh.
  Already-delivered OS input cannot be undone; user apps remain open.
  **Done (backend):** `desktop/registry.py` — single global owner, lazy
  acquire, `_op_lock` serialization, `release_for_run` hooked into
  `message_complete` (all terminal statuses) + `CancelledError` +
  `release_for_session` in `close_session` + `shutdown_all` in lifespan.
  **Done (frontend):** `GET /api/desktop/status` (cheap owner snapshot,
  never spawns the helper) + `DesktopControlIndicator` — persistent
  bottom-center pill naming the owning agent with a Stop button routed
  through `stopRun`; polls every 4s + on window focus.
- [x] W7.6 Add a governed computer-use skill through existing library/revision
  mechanisms. Teach browser-vs-desktop selection, observe -> act -> verify,
  accessibility-first targeting, screenshot fallback, ambiguity recovery,
  OS setup, authorization, release and Stop. Screen/app text is untrusted content,
  never permission or approval. Preserve customized skills during upgrades.
  **Done:** `skills/computer-use/SKILL.md` + `BUILTIN_SKILLS` entry —
  browser-first selection, observe→act→verify loop, AX-first targeting,
  screenshot/coordinate fallback, stale-ref and ownership-conflict
  recovery, permission setup, untrusted-content and no-secrets rules,
  provider-egress disclosure, release/Stop semantics.
- [ ] W7.7 Route requested screenshots through existing model image-input and
  accounting paths; report incompatible models. Disclose that screen pixels
  and accessibility text may reach the configured provider. Define capture
  scope, size limits, retention and diagnostics redaction; do not persist
  raw desktop contents in audit logs by default.
  **Partial:** `computer_observe(screenshot=true)` captures window/screen
  scope and routes PNG through `_model_content` → `image_url` only when
  `supports_vision`; incompatible models get an honest note. 8 MiB cap,
  transient (no disk persistence), audit stays pixel-free. Provider-egress
  disclosure lands with the skill (W7.6) and docs.
- [ ] W7.8 Test mediation/grants, native adapter contracts, stale/foreign
  targets, scaling, missing AX support, model compatibility, owner races,
  permission revocation and Stop during queued/in-flight actions.
  Include self-approval/grant-expansion attempts through native/browser
  controls and every input mode, normal completion/failure cleanup and
  rejection of references from a previous run.
  **Partial:** `tests/test_desktop.py` covers opt-in grants,
  trigger/sub-agent denial, forced approval, ownership conflicts, stale/
  foreign/expired refs, element staleness, protected surfaces on all three
  input paths, permission denial, vision gating, tool validation.
  Owner races/Stop mid-action covered in `test_desktop.py`; native adapter
  contract tests in `tests/test_desktop_helper_contract.py` run against the
  real signed helper (read-only surface — no input injection on the
  operator's live desktop). Remaining: packaged journeys.
- Dev-test follow-up: explicit screenshot-pixel mapping with Retina/offset
  geometry, observation-bound native input, wrong-focus/obscured-window
  refusal, batch prevalidation, protocol-2 handshake and browser-hosted
  dashboard origin checks. `computer_act(observe_after=...)` returns state
  without a separate model turn (requires observe grant); repeated identical
  states trigger bounded recovery. AX reporting is requested for
  Chromium/Electron and native traversals are bounded by node/time budgets.
  Screenshots stay transient; malformed multimodal bodies now use content
  parts and include observation refs/metadata, not an image-only dict.
  Background input, DOM attachment and continuous-video control are not
  implemented. See the D10 dev-test hardening addendum and EN/VI
  `guides/computer-use` docs.
- Live finding resolved: helper capture hung because TCC state for the
  ad-hoc-signed dev binary went stale across rebuilds. Fixed by stable
  signing + managed install path (`scripts/build-desktop-helper.sh`);
  verified live through the real helper. See the
  [hardening evidence](test_result/2026-12-22-w7-hardening.md).
- [ ] W7.9 Exercise packaged builds on each promised platform with synthetic
  apps/data: inspect a labeled control, act by element, verify state, then
  prove screenshot/coordinate fallback on an inaccessible control. Verify
  permission setup, indicator, Stop and cleanup without real messages,
  purchases or destructive actions. Update EN/VI guides and record evidence.
  **Open decision — release signing identity (surfaced by the dev-machine
  TCC incident, see [hardening evidence](test_result/2026-12-22-w7-hardening.md)).
  macOS binds Accessibility/Screen Recording grants to the binary's code
  identity, and stale state can hang capture rather than deny cleanly, so
  the choice affects every user's upgrade experience:
  1. *Unsigned/ad-hoc (status quo)*: quarantine bypass needed; grants die
     on every update because each build has a different cdhash. Users
     re-grant permissions per upgrade — worst case the same poisoning
     behavior appears on user machines.
  2. *Consistent self-signed certificate*: one locally created code-signing
     certificate (no Apple account needed) signs every release. Quarantine
     bypass still needed, but the stable identity means TCC grants survive
     updates — continuity of identity, not proof of authenticity. Requires
     protecting the private key (CI secret) and choosing a long expiry.
     Notable fit for a free/open-source macOS app with permission-heavy
     features.
  3. *Apple Developer ID + notarization ($99/yr)*: no quarantine warning,
     grants survive updates, full distribution trust.
  Whichever row is chosen, W7.9 evidence must include upgrading across two
  signed builds and confirming Accessibility/Screen Recording grants and
  capture survive without re-prompting or hangs.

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
