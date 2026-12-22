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
