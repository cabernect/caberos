# W7 Reliability And Round-Trip Hardening

Status: source/dev evidence including live capture, not packaged acceptance or release approval.
Branch: `feat/w7-computer-use`. Changes remain uncommitted.

## Implemented

- Observation-bound window identity and geometry, screenshot-pixel mapping
  (including Retina scale and origin), point containment and native input checks.
- Full batch reference/coordinate preflight before first delivery. Dispatch
  consumes older observations for its window, including after partial failure.
- Optional `computer_act.observe_after`, separately gated by `computer_observe`
  authority. A follow-up cannot reacquire ownership after Stop/release.
- Identical-observed-state recovery guard and bounded, user-facing recovery
  instructions. An action result explicitly does not prove task success.
- Browser-origin protection for recognized browsers, including parsed local
  CaberOS origins; unverifiable browser identity fails closed.
- Bounded AX traversal and Chromium accessibility reporting. Application roots,
  unrelated auxiliary windows and ambiguous AX/CG matches are not input targets.
- Correct CFBoolean window-visibility parsing. Captured bytes are omitted from
  screenshot object reprs; no screenshot persistence was added.
- Screenshot failure retains the usable AX observation instead of losing refs.
  No automatic window-to-screen capture widening.

## Checks

- Full backend suite: **2556 passed, 4 skipped**, with existing dependency
  warnings (before adding the separately opt-in live-helper test).
- Final focused suite: **54 passed, 1 skipped** (the live test requires opt-in).
- Focused desktop regressions cover coordinate conversion, moved/focused
  targets, invalid later refs preventing early delivery, invalid coordinate
  types, action-and-observe, consumed refs, release during follow-up and
  retaining AX refs after image failure.
- Rust helper: **4 passed**, with **2 explicitly ignored live tests**.
  Both ignored tests were also run manually and passed in the native test
  binary. That binary is not evidence of production-helper capture readiness.
- Python lint/format gates pass. Native helper builds; Cargo retains the
  pre-existing `block v0.1.6` future-incompatibility warning.
- EN/VI website build passes using installed Node 22.23.5. The default local
  Node 22.22.3 is below Astro's minimum; no Node installation was performed.
- Read-only helper observations returned real AX window roots and frames after
  tightening matching. A live full-display capture returned a 2940x1912 PNG in
  memory. No real clicks, keypresses, app activation or Outlook actions occurred.

## Live Capture Root Cause — RESOLVED

Symptom: the helper's window capture hung inside `CGWindowListCreateImage`
or returned null despite Screen Recording preflight reporting granted.

Root cause: **macOS TCC state for the ad-hoc-signed dev binary went stale.**
Every cargo rebuild changes the cdhash of a linker-signed binary, so the
Screen Recording grant made for an earlier build no longer validated — and
the failure mode at that path was not a clean denial but an infinite block
inside the WindowServer call. Proven by experiment: the same binary bits
captured fine from any other path (inheriting valid permission through the
responsible-process chain) while hanging at
`target/debug/caberos-desktop-helper`; AX state, threading, runloop pumping
and capture parameters were all ruled out as causes.

Fix:

- `scripts/build-desktop-helper.sh` signs the helper with the stable
  Apple Development identity (`com.caberos.desktop-helper`) and installs it
  to `~/Library/Application Support/CaberOS/bin/` — a stable identity and
  path, so TCC grants survive rebuilds like normal app updates.
- `helper.py` resolution now prefers that managed install over raw cargo
  output (which cargo re-unsigns on every build).
- Production packaging is unaffected: the helper ships inside the signed
  CaberOS.app, where TCC attributes to the app bundle.

Verified after fix (read-only, no input sent): live opt-in test passes
(3.6s); through `HelperAdapter` — Finder capture 63ms, Dia capture
2940x1846px for the 1470x923pt window (the exact Retina case from the
failed operator session) in ~106ms, correct bounds both cases. Residual:
a stale TCC entry for the old unsigned binary path may still appear in
System Settings; it is unused and can be removed cosmetically.

## Remaining Acceptance

- Production-helper window capture and a supervised synthetic/native task.
- Stop during queued/in-flight input, owner races and broader native contracts.
- Packaged/signing/TCC evidence and real-browser indicator/Stop verification.
- End-to-end provider image accounting, disclosure and persistence/redaction
  acceptance. Current screenshots remain transient; no history was introduced.
- Background input, an independent pointer and live video are not implemented.

No W7 packaged acceptance row is marked Pass by this record. Dev servers were
not restarted with a knowingly blocked capture path.

## Addendum — same day, second incident: in-place overwrite re-poisons

After the first fix, the smoothing rebuild overwrote the installed binary
in place (`cp`). Capture worked for ~40 minutes, then deadlocked again —
full-screen and window capture alike, while Apple's own `screencapture`
CLI worked fine. Experiments proved the corrected model:

- Atomic rename of the same bytes onto the poisoned path does **not** heal
  it — the path itself is permanently corrupted once overwritten in place.
- The same bytes at **any fresh path** capture instantly with **no new
  TCC prompt** — grants evaluate by signing identity, so identity-stable
  installs never re-prompt.
- Operational invariant: **no path is ever reused with different content.**

Fix: `scripts/build-desktop-helper.sh` now installs to
`caberos-desktop-helper-{cdhash}` (identical rebuilds skip, no overwrite
ever occurs), deletes stale builds and the known-poisoned legacy path;
backend resolution picks the newest versioned install. Verified live:
full-screen capture 0.4s, Finder window capture <0.1s through the real
resolution chain.

## Set-of-mark annotation

`desktop/som.py` annotates captures with numbered red boxes at stored
element geometry before the model sees them (box N = element eN). Required
carrying observe-time geometry in the registry's stored elements (it was
previously dropped). Visual verification on a live Finder capture shows
pixel-exact box alignment — which also end-to-end validates the
points→pixels transform the click path relies on. Persisted artifacts
store exactly what the model sees (`artifacts/desktop/`). Unit tests on
the pure layout math plus fixture integration: 6 + 64 passing.

## 2026-12-23 — Chromium tree breakthrough: matcher + traversal fixes verified live

Root causes of the "empty tree" failures on Chromium/Electron apps (Teams, Dia):

1. **App resolution ranking bug (root cause).** `resolve_app` accepted the
   first substring match in window z-order; Chromium helper processes name
   themselves after the host app ("AutoFill (Dia)", "AutoFill (Microsoft
   Teams)"), so observations could bind to a content-less helper process.
   Fixed: exact > prefix > substring ranking in the helper; same fix in the
   backend `activate` match (`helper.py`).
2. **Depth starvation.** AXWebArea starts around depth 7 while default
   max_depth 8 cut exactly where content begins. Fix: entering an AXWebArea
   grants its whole subtree +6 depth allowance, threaded through the walk.
3. **Window pick validation.** main/focused picks are validated as genuine
   sized AX windows before acceptance (Chromium sometimes reports odd roots).

Verified live on Dia (Chromium browser) and Microsoft Teams:
- Dia observe: correct window, 364 elements / 132 pressable, AXWebArea
  content fully populated — previously near-empty.
- Teams observe: 375+ elements incl. rail buttons at depth 14.
- AXPress works on Chromium web elements with NO cursor: Teams
  "Settings and more" menu actually opened (verified by menu items
  appearing in the tree). Dia tab switch via element action succeeded —
  full observe → act → effect roundtrip.
- QUIRK: Chromium AXPress can return kAXErrorAttributeUnsupported yet
  still perform the action (async dispatch). Errors are reported honestly;
  the observe-after loop is the source of truth for effects. Do NOT add
  a CGEvent fallback on AXPress error — risks double-activation.
- Element paths are positional and drift as live trees mutate; backend
  fingerprints (role+title+geometry, 2px tolerance) are forwarded on every
  element act and validated helper-side. Verified the fingerprint chain
  end-to-end (adapter computed property → registry → helper validation).

### Lazy-tree settle + DOM-id naming (2026-12-23, helper 17c95e054973)

- Observe now retries once after 250ms when the first walk reads thin
  (<10 elements) — Chromium populates lazily on first contact; rich reads
  never pay for the retry.
- Elements with no aria-label fall back to AXDOMIdentifier serialized as
  `#id` ("send-button" style). AXDOMClassList deliberately NOT used —
  css-in-js classes are noise. fingerprint_matches uses the same display
  title so DOM-named elements validate consistently.

### First end-to-end live agent run + context economics (2026-12-23)

Operator live-tested a real agent session driving Outlook (calendar task)
on deepseek-v4.1-flash — a weak/cheap model, the economics target.

**Worked end-to-end:** skill self-load unprompted → `computer_apps` →
`computer_observe` (Outlook "Lịch — Calendar" window, rich tree) →
multiple successful `computer_act` rounds → re-observe. First complete
observe → act → verify loop driven by a real model on a real app.

**Weak-model schema noise found and fixed (lenient validation):**
deepseek fills every optional field regardless of XOR semantics —
strictness caused fatal retry loops, error feedback did not teach it.
The runtime now absorbs the three observed noise forms:
- element+coords both passed → element wins, coords dropped (flagged
  `coordinates_ignored` in result — exercised 3× in production the
  first hour)
- `"element": ""` → reads as absent, coordinate path proceeds
- strict validation remains for genuinely malformed input

**Context economics measured in production** (same Outlook window):
- `computer_observe`: 72,889 → ~13,000 chars (~82% reduction) via
  merged single encoding (elements array dropped, value/actions inline
  in tree lines) + noise filtering (32% of elements were untitled
  no-action containers / webkit-hidden junk) — scroll areas exempted
- `computer_apps`: 11,350 → 4,461 chars (invisible untitled windows dropped)
- Remaining known cost driver: superseded observations accumulate in
  the transcript — a harness-level optimization, deliberately deferred.

**Known gaps surfaced by live use:** no drag action exists (agents
approximate with click sequences); approval-per-act fatigue is real —
mitigated today by the existing Always-allow capability scope, which is
confirmed to bypass the hardwired computer_act gate within a session.

**Adapter contract evidence:** `tests/test_desktop_helper_contract.py`
(8 tests) runs against the real signed helper binary — protocol-2
handshake, real Finder observation shape, PNG capture, honest error
mapping, in-flight death surfaces `unavailable` (never hangs) and the
adapter self-heals on the next call. Read-only surface only: no input
injection on the operator's live desktop.

### Run-scoped desktop approval (2026-12-23, design change)

Per-act approval was wrong-granularity security theater: operators cannot
evaluate individual clicks without screen context, and fatigue at 10-30
prompts per task guarantees rubber-stamping. The hardwired gate is now
**run-scoped**: the first desktop-gated call in a run prompts;
subsequent calls in the same run proceed with
`gate_reason="run_desktop_approval"`. Implementation is a flag on the
per-run SyscallHandler instance — no persistence, no cleanup surface,
sub-agent runs prompt independently. YOLO and session always-allow are
unchanged. The settings UI now shows computer_act's approval as a locked
checkbox ("approval / run") with the rationale — the gate was previously
invisible because the approval toggle only rendered for egress
capabilities. Regression tests: one prompt per run, no leakage across
runs (fresh handler per run in production).

### Drag action (2026-12-23)

New `drag` input primitive end-to-end: hold at start (`element` or `x,y`),
glide posting real `LeftMouseDragged` events (apps read a genuine drag
gesture — drop targets get highlight time), release at end (`to_element`
or `to_x/to_y`). Deliberate asymmetry: the grab point stays live-validated
helper-side (element path + fingerprint — grabbing the wrong thing is
unrecoverable), while `to_element` resolves to center coordinates
server-side (a slightly stale drop point is harmless). Both endpoints pass
`check_point_target` — protected surfaces refuse drops as much as grabs.
End-point XOR noise (`to_element` + `to_x/to_y` both passed) gets the same
element-wins leniency as start points. Helper rebuilt + signed
(`6e3e98b5b9cb`); contract suite re-verified against the new binary.
Fixture coverage: end-point validation, center resolution, coordinate
pass-through, leniency. Live gesture evidence still owed by the next real
agent task that drags something.

### computer_apps launch action (2026-12-23)

New `computer_apps(action="launch", app=...)` — starts a closed app by its
macOS name. Uses `/usr/bin/open -a` (canonical mechanism; NSWorkspace's
async completion is a poor fit for a synchronous RPC loop), polls up to 5s
for the process to appear, honest error if nothing shows. Already-running
degrades to activate with `already_running: true`. Same ownership +
hardwired approval semantics as activate (the desktop gate now covers
both). Input validation refuses anything but a plain app name (no path
separators — open(1) arguments are never shell-interpolated). Verified
live: cold-launched Calculator through the real signed helper
(`e8f2057a3627`), pid returned, then quit. Skill updated: agents should
launch instead of hunting Dock icons.

### Operational lesson: AX resolution degrades under system load (2026-12-23)

During parallel cargo builds, window_id-only observe failed on EVERY window
("window match is missing, changed or ambiguous") across two different
helper binaries — a systemic-looking failure that was purely environmental.
AX is IPC to the target apps; the helper's 0.2s messaging timeout expires
under CPU contention, geometry reads fail, no window matches. Minutes later
on a quiet machine the same binaries observe the same windows cleanly.
Failure mode is honest (explicit error, no hang) and self-healing — but
agents mid-run on a loaded machine will see re-observe errors that are not
their fault. Contract tests iterate candidate windows for this reason.
Also found: Activity Monitor consistently fails geometry matching even
idle — per-app quirk, undocumented, not chased.

## 2026-12-24 — W7.9 packaged signing pipeline (in progress)

**Decision:** self-signed stable code-signing identity, no Apple Developer
Program. Mechanism: macOS TCC anchors grants on the signing certificate (via
the binary's designated requirement), not on byte hashes — so any stable cert
(self-signed included) preserves Accessibility/Screen Recording grants across
updates. The $99 Developer ID tier buys only Gatekeeper first-open UX and
notarization; upgrading later costs exactly one permission re-prompt per user
at the transition, machinery unchanged.

**Identity:** `CaberOS Code Signing` — RSA 2048 self-signed root, created
2026-12-24, valid 10 years (to 2036). Lives in the operator login keychain;
exported `.p12` (password-protected) is the backup + CI copy. If the cert is
lost, all users re-grant once — backup is load-bearing.

**Pipeline pieces:**
- `scripts/prepare-desktop-helper.sh` — builds `caberos-desktop-helper`
  (release), stages it at `src-tauri/resources/helper/`, signs it with the
  stable identity when available (ad-hoc fallback). Handles the bootstrap
  problem: the Tauri build script validates bundle resources at compile
  time, so the resource must exist before the first cargo build (uses a
  prior binary or placeholder seed, overwritten by the real copy).
- `frontend/src-tauri/tauri.macos.conf.json` — platform config override
  adding the helper to bundle resources (mirrors `tauri.windows.conf.json`
  for mxc; base config stays platform-neutral so Windows builds don't
  require a missing file).
- `scripts/sign-app.sh` — rewritten: signs nested binaries inside-out
  (helper, gateway) then the `.app` bundle, all with the same identity
  (auto-detect: `$CABEROS_SIGN_IDENTITY` → `CaberOS Code Signing` → ad-hoc).
  Retains the explicit `--identifier com.caberos.desktop` fix from B41
  (notification entitlement check) regardless of identity.
- `gateway.rs` — injects `CABEROS_DESKTOP_HELPER_PATH` pointing at the
  bundled helper when present (same pattern as `CABEROS_MXC_EXE_PATH`).
- `release.yml` — macOS-only step imports the `.p12` from secrets into an
  ephemeral keychain (random per-run password, partition-list for headless
  codesign, deleted with the runner). Missing secret = ad-hoc degradation,
  not failure.

**Cert chain verified locally:** `codesign` produces `Authority=CaberOS Code
Signing`, `valid on disk`, `satisfies its Designated Requirement`, signed
binary executes. One-time GUI approvals: trust-root prompt + keychain key-
access prompt (Always Allow).

**First evidence build caught a release-blocking bug — exactly what W7.9 is
for.** Adding `src/bin/caberos-desktop-helper` created a second cargo bin
target; Tauri's main-binary resolution picked it over `caberos`, producing a
bundle whose `CFBundleExecutable` was the helper and whose `Contents/MacOS/`
contained no app binary at all. The app silently could not launch — and the
failure was masked locally because an old `/Applications` install (v0.2.9,
pre-computer-use) was already running and holding the gateway port, so
everything *looked* alive while serving the old binary. Every prior release
predated the helper target, so this regression would have shipped in v0.2.10
undetected. Fix: explicit `"mainBinaryName": "caberos"` in `tauri.conf.json`.
Lesson recorded: packaged-launch verification must check *which* binary is
actually serving (compare gateway process path), not just port health.

**Second catch — launch robustness gap, FIXED:** when the gateway cannot
start (port held by a stray process, spawn failure), setup used to propagate
the error and the whole app exited silently — no window, no message.
Diagnosis required stderr instrumentation. Fix: setup no longer propagates
gateway start failure; the error is recorded in `last_error` (now including
spawn-time failures, not just post-spawn exits), the app opens, and the
frontend's existing `GatewayStatus` screen — designed for exactly this —
names the cause and retries. `retry_gateway` command added so retry actually
re-attempts startup (previously it only re-polled health, useless when the
gateway never spawned). Regression test: port squatted + launch → app stays
alive instead of instant silent exit.

**THIRD catch — the deep one: `tauri build` shipped the wrong binary as the
app.** With two autodiscovered bin targets in the app crate (`caberos` +
`caberos-desktop-helper`), tauri build "renames cargo's output binary" to
mainBinaryName (per official docs) — and with multiple bins it picks wrong,
copying the *helper* over the app binary path. Symptoms were maximally
misleading: the "app" exited cleanly in 50ms with code 0 because a stdio
JSON-RPC service hits stdin EOF and shuts down correctly — no crash, no
output, no crash report. Neither `mainBinaryName` nor explicit `[[bin]]`
pinning fixes the selection (both tested). Correct fix: the helper is now
its own standalone crate at `frontend/desktop-helper/` — no shared target
resolution, no ambiguity, ever. Detection lesson that finally cracked it:
binary size (1.1MB vs 15.9MB) + piping a JSON-RPC probe into the "app" and
getting a protocol answer. Hours of flailing traceable to one bad habit:
trusting launch evidence without verifying WHICH binary is running.

**Evidence results (2026-12-24):**
- All three binaries (app `com.caberos.desktop`, helper
  `com.caberos.desktop-helper`, gateway `com.caberos.gateway`) signed with
  `CaberOS Code Signing`; `codesign --verify --deep --strict` passes.
- Clean-slate launch: app runs, gateway process path confirmed inside the
  bundle, `/health` ok, OpenAPI shows desktop routes (224 total = dev
  parity — the packaged backend is current source, not stale).
- `CABEROS_DESKTOP_HELPER_PATH` verified in the packaged gateway's
  environment, pointing inside the bundle at the signed helper.
- First-run confusion lesson recorded: verify *which binary* serves a port
  (`ps` path), never trust port health alone — an old `/Applications`
  install masqueraded as the new build for the first test round.

**FINAL EVIDENCE (2026-12-24, after the crate-separation fix):**
- Packaged app binary verified real: 16.9MB, no JSON-RPC response, correct
  CFBundleExecutable. `codesign --verify --deep --strict` passes; all three
  binaries carry `Authority=CaberOS Code Signing`.
- Normal launch: app alive, gateway process path confirmed inside
  `CaberOS.app/Contents/Resources/`, `/health` ok, OpenAPI desktop routes
  present (224 total = dev parity).
- `CABEROS_DESKTOP_HELPER_PATH` verified in packaged gateway env, pointing
  at the bundled signed helper.
- REGRESSION PASS: port 51718 squatted + launch → app stays alive (was:
  instant silent death). The GatewayStatus screen can now surface the
  recorded error with working retry.

Remaining for full closure: one interactive pass — user grants Accessibility
+ Screen Recording to the packaged instance (new TCC identity vs the dev
helper, expected) and runs one live computer-use task.

## 2026-12-25 - Permission requests and PR preflight

Candidate: `3dbd2b3` plus the pending native permission-request patch,
computer-use skill recovery guidance, and AGENTS/EN/VI documentation changes.
These results are local macOS evidence, not a release or clean CI signing run.

- Missing Accessibility access now calls `AXIsProcessTrustedWithOptions`
  with the prompt option when a tool first requires it. Screenshot capture
  similarly requests missing Screen Recording access before capture.
- Requests are limited to once per permission per helper lifetime. Status
  reads never prompt, already-granted access does not prompt, and a request
  is not treated as a grant. Pending access returns `permission_denied`;
  input is not queued to run later after human approval.
- The attempted manual Settings UI/API was removed; it is not part of this
  candidate. No OS grants were reset and the installed release was not replaced.

Commands and outcomes:

- Backend `uv run ruff check src/ tests/`: exit 0.
- Backend `uv run ruff format --check src/ tests/`: exit 0, 430 files formatted.
- Backend `uv run pytest -q`: exit 1, **2,599 passed, 1 failed, 5 skipped,
  42 warnings**. The failure is
  `TestRealDesktopReads::test_observe_real_window_contract`: all six sampled
  windows returned missing/changed/ambiguous window matches. This remains
  an unresolved live-desktop acceptance gap, not a passing test or a skipped
  assertion. It was also observed during earlier packaged verification.
- Frontend `npm run lint`, `npm run build`, `npm run test`: exit 0;
  **50 test files / 422 tests passed**. Lint and chunk/config warnings remain.
- Helper `cargo test`: exit 0, **12 passed, 2 ignored** live-desktop tests.
  `cargo build --release`: exit 0.
- Tauri app `cargo test`: exit 0, **4 passed**.
- Website `npm run build`: initially exit 1 under default Node 22.22.3
  (unsupported by Astro); rerun with the already-installed Node 22.23.5:
  exit 0, complete 31-page Vietnamese coverage, Astro check with 0 errors
  and 0 warnings, and 67 pages built. Static generation still warns about
  the empty i18n collection and missing docs 404 entry.
- `./scripts/check-version.sh`: exit 0; versions remain 0.2.9. No release
  version or tag was created.

Local TCC diagnosis:

- New observations in the self-signed packaged test app still returned
  `permission_denied` after the operator changed the visible CaberOS toggle.
- macOS `tccd` logs at 11:11:14-15 local time reference the older
  `/Applications/CaberOS.app` during permission changes. The running helper
  is attributed to the newer self-signed test app elsewhere.
- The logs explicitly report `Failed to match existing code requirement`
  for `com.caberos.desktop` for Accessibility and Screen Capture, comparing
  a prior cdhash requirement with the new certificate-based requirement.
- The installed v0.2.9 app is ad-hoc signed; the test app uses
  `CaberOS Code Signing`. A terminal-launched helper reporting granted
  permissions does not establish access in the app-launched context.
- The updated local test app's deep signature verification and gateway
  health passed, but this does not close interactive TCC acceptance.

Release follow-ups remain explicit: isolate dev/test and release bundle
identities (not implemented here), exercise clean-runner certificate trust,
verify final installer/updater artifact signing parity after post-build
signing, and prove permission persistence across two packaged builds.

## 2026-12-25 review-fix round: protection, interruption, audit, containment

Four review findings were reproduced red before fixing; no live desktop input
was attempted at any point.

### Finding evidence and fixes

1. **Protected-dashboard checks failed open in unrecognised browsers (P1).**
   Brave/Opera/Vivaldi matched no classifier fragment, and both the CaberOS
   title rejection and the document-origin scan sat inside that conditional.
   Fixed: title protection is now decided by the pure, unit-tested
   `window_protection` classifier independently of browser classification —
   any window titled `CaberOS`/`CaberOS — …`/`CaberOS - …` refuses input in
   any application — and the browser classifier covers Brave, Opera and
   Vivaldi, whose content then passes through the existing fail-closed
   document-origin scan. Residual honesty: a browser whose title is hidden
   or customised away from the document title still relies on the classifier
   recognising it; scan-based verification cannot run on every app without
   refusing Electron apps whose web areas expose no verifiable URL.
2. **Stop cancelled the Python wait, not pending native work (P1).**
   Reproduced first: `test_release_does_not_queue_behind_inflight_input`
   timed out — release queued behind the in-flight input it was meant to
   stop. Fixed in two layers. Python: `release_for_run`/`release_for_session`
   clear ownership synchronously and call `release_held_input` without the
   op lock; batches re-validate ownership before every item, so input not
   yet started is never delivered after release. Native: the helper now
   reads stdin on the main thread and executes on one worker thread;
   `release_input`/`shutdown` are handled immediately on the reader thread,
   bumping an input generation every request is stamped with at arrival.
   Input loops (glides, drags, scrolls, key chords) check their stamp
   between steps and abort with `cancelled`; queued pre-Stop requests are
   generation-invalidated even if never started. The left mouse button is
   tracked while held during drags and released by the control path — a
   stuck button is worse than a double mouse-up. Worker panics convert to
   `helper_error` instead of silently hanging later requests (catch_unwind).
   Protocol proof against the real binary: with a 4s test-only slow-input
   hook in flight, `release_input` answered in well under 1.5s and the
   in-flight request ended `cancelled` instead of completing. No real input
   events were posted — the seam shares the production interruption
   machinery. Timeout note: input gestures are bounded at ~1-2s, far below
   the 30s request timeout, so a timeout means stuck validation/AX work,
   not input still delivering; generation invalidation deliberately covers
   Stop/release only.
3. **Raw accessibility contents persisted in audit rows (P2).**
   Reproduced with a synthetic private element value verbatim in
   `AuditRecord.result`. Fixed: desktop results pass through
   `_desktop_audit_projection` before serialization — the rendered tree is
   replaced by character counts, recursively for `observe_after` follow-up
   observations. The model output is unchanged (tree intact); window titles
   and action details remain audit metadata. D10's metadata-only audit
   contract now holds for desktop contents.
4. **Screenshot writes bypassed workspace containment (standards P2).**
   Reproduced: a symlinked `artifacts/` escaping the workspace received PNG
   bytes outside. Fixed: writes resolve through `sandbox.resolve_within`
   before creation; escaping destinations refuse the write (observation
   still succeeds — persistence is evidence, never a failure reason).

### Validation this round

- Red-first: all four findings reproduced failing before implementation.
- Backend `pytest tests/test_desktop.py`: 78 passed.
- Backend contract tests with the restructured helper binary: 8 passed,
  1 environmental failure (`test_observe_real_window_contract` — the
  documented live window-matching flake class; the unchanged old binary
  fails identically on the same desktop state, so it is not a threading
  regression).
- Helper `cargo test`: 15 passed, 2 ignored live tests.
- Full backend suite: **2,602 passed, 5 skipped, 1 failed**. The one failure
  is `TestInputInterruption` resolving the *stale previously-installed*
  helper binary (no CABEROS_DESKTOP_HELPER_PATH override): the old binary
  answers `_test_slow_input` with unknown-method, correctly reporting that
  the installed dev helper predates this fix. With the fixed binary the same
  test passes; the dev install must be refreshed for the fix to reach live
  use. Notably the live window-matching contract test passed in this run.
- Backend Ruff lint: clean. Ruff format: clean.
- The helper crate is not rustfmt-gated in CI and was not rustfmt-clean at
  baseline; new code follows the surrounding style without reformatting
  unrelated lines.

## Round 2 — review follow-up (same day)

Two further findings arrived after the round-1 push; both were verified
against source, reproduced red, and fixed.

1. **Stop missed native AX mutations and queued non-input work (P1).**
   Verified: `ax_press_or_click` performed `AXPress` and `set_ax_text`
   performed `AXUIElementSetAttributeValue` with no interruption check
   anywhere, after blocking validation (AX resolution, fingerprint) —
   exactly the window in which Stop lands. The worker loop also dispatched
   every queued request regardless of generation, so stale `activate`/
   `launch` mutations reached their handlers. Red test
   `test_stale_queued_work_never_executes`: queued `permissions` executed
   normally after release. Fixed in three places:
   - the worker rejects any item whose arrival generation is stale with
     `cancelled` BEFORE dispatch — uniform across methods, so queued
     activate/launch/observe never execute for dead ownership;
   - `ax_press_or_click` rechecks immediately before `AXPress`;
   - `set_ax_text` rechecks immediately before `AXUIElementSetAttributeValue`.
   CGEvent paths already rechecked inside their loops/posting functions;
   the irreducible microsecond window between a final check and its single
   native call is inherent to any pre-mutation check design. Verification
   boundary: the AX rechecks are structural (same machinery the protocol
   tests exercise) — exercising them end-to-end needs inert OS doubles,
   which the reviewer used; no live input was posted here either.
2. **Parent disconnect bypassed held-input cleanup (P2).** Verified: the
   reader loop's EOF/read-error exits returned from `main` without
   invalidating input or releasing held state — a drag in progress would
   leave the mouse button down in the window server past process death.
   Fixed: every exit from the reader loop now runs `interrupt_input()`
   before return — generation invalidation plus a synchronous held-button
   release on the reader thread (idempotent; an extra mouse-up is harmless,
   a missing one is a stuck cursor). `test_eof_exits_promptly_with_inflight_input`
   pins prompt termination on disconnect; the release itself shares
   `release_held_input_now`, already exercised by the release-path tests.

### Validation this round

- Red-first: stale-queue test failed exactly as the reviewer demonstrated
  (queued work executed post-release); green after the fix.
- Backend contract tests against the freshly signed/installed helper
  (`b99f3a57983c`): 12 passed — including the new
  `test_stale_queued_work_never_executes`, `test_post_release_work_executes_normally`
  (generation reset must not poison later work) and EOF regression pins.
- Helper `cargo test`: 15 passed, 2 ignored.
- Backend `pytest tests/test_desktop.py`: 78 passed. Ruff lint/format clean.
- No Python source changed this round (native + tests only); the full
  backend suite is unaffected beyond the contract tests above.
- Also included: a test-robustness fix from round 1 — interruption tests
  now spawn/initialize before the race, because first-exec signature
  verification of the signed binary made pipe ordering nondeterministic.
  Pipe order, not wall-clock, defines submission order: a request whose
  write lands after `release_input` is legitimately post-release input.

## Round 3 — review follow-up (same day)

Two further P2 findings, both verified against source and fixed.

1. **In-flight activate/launch mutated after Stop (P2).** Verified:
   worker-level stale rejection covers queued requests, but once dispatch
   begins, `activate` resolved the app (blocking) and activated with no
   recheck; `launch` had the same unchecked resolve → activate shape in
   its already-running branch, invoked `open(1)` without a check, and
   polled up to 5s for the process with no interruption awareness. Fixed:
   both functions recheck immediately before `activateWithOptions` and
   before invoking `open`, and the poll loop aborts for dead ownership.
   Verification boundary: structural placement of the same machinery the
   protocol tests exercise — the reviewer's OS-double reproduction
   confirmed the hole; no live activation/launch was performed here.
2. **EOF cleanup mouse-down ordering race (P2).** Verified: `mouse_drag`
   posted `LeftMouseDown` BEFORE setting `LEFT_MOUSE_HELD`; disconnect
   cleanup in that window saw nothing held and exited without the
   recovery mouse-up — stuck button past process death. Fixed: the held
   flag is now set BEFORE the down post, so the flag is never false while
   the button is physically down; the reverse ordering costs at most a
   harmless extra mouse-up. Note: `CGEvent.post` is fire-and-forget in
   core-graphics (no failure return), so allocation failure is the only
   pre-post error path and already errors out before the flag is set.

### Validation this round

- Helper `cargo test`: 15 passed, 2 ignored.
- Backend contract + desktop tests against the freshly signed/installed
  helper (`5a15cbeb45a8`): 90 passed (12 contract including the round-2
  interruption suite, 78 desktop).
- No Python source changed; native-only round.

## Round 4 — review follow-up (same day)

Two further P2 findings, both verified against source and fixed.

1. **Accepted launch misreported as cancelled (P2).** Verified: the
   round-3 poll-loop check propagated `cancelled` even when `open(1)` had
   already succeeded — but an accepted launch is undispatchable, so
   `cancelled` lied about desktop state. What Stop actually cut short is
   verification. Fixed: interruption during the poll now returns
   `{"ok": true, "accepted": true, "verified": false}` with an honest
   detail string. The pre-open recheck remains truthful cancellation —
   nothing has happened yet at that point.
2. **No happens-before between down-post and cleanup up-post (P2).**
   Verified: the round-3 flag ordering fixed the false-flag window, but
   the worker's down post and cleanup's recovery up are on different
   threads with no serialization — preempted between flag-store and post,
   the down can reach the window server AFTER the recovery up. Fixed with
   `INPUT_POST_MUTEX` serializing every down/up pair across threads, plus
   an interruption re-check INSIDE the lock: entering the critical section
   after cleanup already ran means the down never posts at all. Either
   ordering is now correct — cleanup-first suppresses the down,
   worker-first guarantees the up follows it. The same serialization now
   wraps the click down/up pair and key-chord pair (same stuck-input
   failure shape, microseconds wide). Residual boundary, inherent: a
   SIGKILL landing mid-post is outside any userspace design; the graceful
   EOF/shutdown paths are covered. Verification boundary: structural —
   the reviewer's controlled-preemption doubles demonstrated the hole;
   the fix's correctness argument is the mutex discipline above, and no
   live input was posted here.

### Validation this round

- Helper `cargo test`: 15 passed, 2 ignored.
- Backend contract + desktop tests against the freshly signed/installed
  helper (`88211e7bdc03`): 90 passed.
- No Python source changed; native-only round.

## Round 5 — review follow-up (2026-12-28)

One P2 finding, verified against source, reproduced red, fixed.

1. **Unverified launch triggered post-release activate and lost its
   uncertainty (P2).** Verified: `HelperAdapter.launch` ignored the
   helper's `accepted`/`verified` fields and unconditionally chained into
   `activate` — a fresh desktop mutation written AFTER `release_input`,
   so pipe-order semantics stamp it with the new generation and the
   native interruption machinery cannot stop it. Only never sending it
   can. It also erased the accepted-but-unverified state the round-4
   native fix existed to preserve, reporting an ordinary successful
   launch with a fabricated-resolution pid. Red tests: scripted-call
   adapter repro (the reviewer's shape — `launch` then forbidden
   `activate`) plus tool-level propagation. Fixed end to end:
   - `LaunchOutcome` in the adapter contract — typed honesty: `verified`
     plus `app=None` when resolution was deliberately never attempted;
   - `HelperAdapter.launch` returns the uncertain outcome WITHOUT
     activating or even listing apps when `verified` is false;
   - `computer_apps` propagates `{ok, launched, accepted, verified:
     false, detail}` — never fabricating a pid, because the mutation IS
     accepted (reporting failure would lie in the other direction);
   - control test: verified launches still activate+resolve as before.

### Validation this round

- Red-first: all three new tests failed before the fix (LaunchOutcome
  absent, adapter still activating).
- Backend `pytest tests/test_desktop.py` + contract tests: 93 passed.
- Ruff lint/format clean. No native changes this round — Python-only.
