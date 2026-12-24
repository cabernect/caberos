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
