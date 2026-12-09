# Interactive Landing Page - Local Evidence

Candidate: dirty `feat/v0.2.8` at `3c75a41`. Not committed, deployed or released.
Supersedes the visual direction in `2026-12-08-landing-page-polish.md`.

## Source Identity

- Tracked `website/src/pages/index.astro` diff (`git hash-object --stdin`):
  `3eca1aab65b18d96384a2f5e26cddc7391019450`.
- New `website/src/components/InteractiveDemo.astro` SHA-256:
  `44551abeb0e51098b6583bd97600c0624d31d27a6c5d69cb1019a0f9a6e55127`.
- New `website/src/components/product-demo-content.ts` SHA-256:
  `0ae932c4ec1c4d7e9a6906d4eb0dd51958dda8de11febd17c010bfeecf65f87b`.
- The previous untracked `ProductScene.astro` implementation was replaced.
  Existing unrelated dirty work was preserved.

## Implemented Interaction

- Research/document/brief example selectors reset the shared decision state.
- Allow reveals a prepared sample; Deny stops the example without a result.
- A native dialog opens the sample, labels its prepared content, traps focus,
  closes on Escape and returns focus to its trigger.
- Boundary explanation responds to hover, focus and tap/pin; Escape dismisses
  it even while focus remains on the trigger.
- Desktop scrolling changes the inspected chapter, not the permission state.
  Step buttons also work. Mobile uses an unpinned visual and stacked chapters.
- Activity details show the same selected task and actual local choice.
- No model calls, file access, tool execution, uploads or schedules.
  Prepared content is explicitly illustrative, not live execution evidence.
- No old screenshot or film remains in the landing markup. Their asset files
  are not deleted.

## Executed Checks

Environment: macOS, Node 22.23.4, Astro 7.4.13, Chrome for Testing
154.0.8037.92. Development URL `http://127.0.0.1:4321/`; final static preview
`http://127.0.0.1:4322/`.

Build command in `website`, with the existing Node cache directory prepended
to PATH: `npm run build`.

- Locale documentation coverage: 30 pairs.
- Astro check: 14 files, zero errors/warnings/hints.
- Static build: 65 pages, pass.
- Non-fatal Starlight warnings remain: empty i18n collection, missing docs/404
  entry. These were also present in the previous first-pass build.
- `git diff --check`: pass.

Agent-browser initially verified all three EN allow/deny paths, modal
open/Escape, reset, cross-surface state and focus placement. Later CLI session
instability was diagnosed with `agent-browser doctor --offline --quick`
(8 passes, zero warnings/failures); no repairs were performed.

The project Playwright MCP invocation was attempted but its existing browser
profile remained locked. No existing browser was killed to acquire it.
Final checks instead used an isolated Playwright Chromium process with the
already installed module at
`~/.npm/_npx/86170c4cd1c5da32/node_modules/playwright/index.mjs`.
The one-off assertion runner was executed via `node --input-type=module`
against the final static build; it added no dependency or test runner.

Observed assertions:

1. EN and VI, all three tasks: task selection resets all three surfaces;
   keyboard Allow produces the matching three-point sample; Escape closes it
   and restores trigger focus; reset restores pending; Deny leaves every
   result branch hidden.
2. Both locales: hover/focus tooltip visible; Escape dismisses it; pin/unpin
   state works. Scrolling through action/result chapters leaves pending
   decisions unchanged. A story decision updates all surfaces; the inspector
   opens the matching selected sample.
3. After initial page/fonts load, task/decision/report/reset interactions
   initiate zero new network requests.
4. EN/VI at 320, 390 and 768px: no horizontal overflow; touch task selection,
   Allow, sample open/close and reset pass. Modal fits the viewport.
5. Reduced-motion context: task change and result show zero running hero
   animations.
6. A genuinely JavaScript-disabled context shows the fallback, leaves demo
   controls disabled, keeps scroll-reveal content visible and supports native
   mobile navigation.
7. Zero uncaught page errors across the assertion run.

Visual captures inspected locally:

- `/tmp/caberos-playable-hero-light.png`
- `/tmp/caberos-playable-hero-dark.png`
- `/tmp/caberos-playable-mobile-en.png`
- `/tmp/caberos-playable-inspector.png`
- `/tmp/caberos-interactive-story.png`

## Limits

Chromium verification only; no Safari/Firefox, screen-reader audit, deployed
site check or release artifact gate. Sample outputs are intentionally
prepared illustrations, not an embedded working agent or a screenshot of the
current application. No commit, paid call, external channel send or
publication was performed.

## Follow-up: Restore the Product Film

The operator expected the existing demo video to remain alongside the new
interactive example. Removing it was over-scoped. Restored the original
58-second film directly below the hero, before the scroll narrative, with a
hero "Watch the demo" link, native controls and no autoplay/loop. EN/VI copy
labels it a recorded demo whose interface details may differ.

The new `index.astro` diff identity is
`d484286534af8bb66cdb7c369486c55c5776ebf3`; interactive component hashes above
are unchanged. Re-ran `npm run build` successfully (zero Astro diagnostics,
same non-fatal Starlight warnings) and `git diff --check`.

Isolated Playwright checks against the rebuilt static preview passed for EN
at 1440px and VI at 390px: one video, native controls, paused initially, no
autoplay/loop, hero anchor reaches the 90px header offset, keyboard Space
starts real playback, current time advances, duration is 58.005 seconds,
no media error and no horizontal overflow. Captured and visually inspected
`/tmp/caberos-restored-film.png`. The existing media files were reused.

## Follow-up: Architecture Explorer and Autoplay

Added `ArchitectureExplorer.astro` before the privacy section: inspectable
nodes/connections, a local/cloud toggle that moves the illustrative model
across the machine boundary, responsive measured SVG edges and a finite
scroll-entry reveal. It makes no configuration changes or service calls.

Restored muted, looping film playback when at least 40% visible, pausing on
exit or hidden document. Manual pauses persist across re-entry; reduced-motion
preferences disable automatic playback.

Rebuilt all 65 pages successfully and verified the static preview using the
isolated Playwright browser described above. EN 1440px, VI 390px and EN 320px
passed model relocation, highlighted capability connections, no horizontal
overflow, real muted/looping playback, viewport pause/resume and preservation
of manual pause. Reduced-motion autoplay remained disabled. No uncaught page
errors. Visually inspected `/tmp/caberos-architecture.png`. No commit or
publication; these checks supersede the earlier no-autoplay assertion.

## Follow-up: Restore Scroll Reveals

Connected the film, story heading/visual/chapters, activity inspector and
architecture heading/controls to the shared scroll reveal. Shared selectors
are global so Astro component boundaries do not prevent the effect. Restored
the existing per-card delay variables, with a 600ms fade/24px entrance.
Each part reveals once; no scroll hijacking or replay on every re-entry.

Build passes (65 pages). Isolated Chromium checks passed EN at 1440px and VI
at 390px: initially unseen parts transition to revealed as they enter view,
including child components; card delays resolve to 0/100/200ms; video
autoplay still works. Switching to reduced motion exposes all content, and
a JavaScript-disabled context leaves all reveal content visible. No page
errors. The first timing assertion sampled the initial fade before it
settled; rerunning with explicit visual-state waits passed.

## Follow-up: Livelier Architecture Flows

Added moving SVG packets along the actual measured connections, stronger
connected-node/edge highlights, a gentle connected-node signal and a smooth
local/cloud model relocation with its path following the moving node.
The motion is labeled illustrative, not a live agent run. It adds no service
calls or dependencies. Existing video autoplay and section reveals remain.

The graph now has a separate Pause/Resume motion control. SVG time and
ambient motion stop offscreen or when the document is hidden. User pause
persists across re-entry. Reduced-motion settings disable moving packets and
model relocation animation; the static diagram remains interactive.
This replaces the previous finite-only graph animation direction.

Build passes (65 pages). Agent-browser verified connection selection and
paused SVG state; inspected its desktop capture. Isolated Chromium assertions
passed EN 1440px/320px and VI 390px/768px in light/dark contexts:

- Packet transforms actually change over time.
- Capability selection highlights both mediated edges and three nodes.
- Local/cloud relocation keeps the model in the correct slot and the final
  measured edge endpoint aligned.
- Pause freezes SVG time; manual pause persists after scrolling away/back.
  Resume and automatic offscreen suspension work.
- No horizontal overflow; existing film still autoplays when visible.
- Reduced motion disables the tween, keeps SVG time paused and responds to
  live preference changes. No-JavaScript fallback remains visible/static.
- No uncaught page errors in the assertion matrix.

Inspected `/tmp/caberos-lively-mobile.png` and the agent-browser desktop
capture. Chromium only; Safari/Firefox remain untested. Nothing committed
or published.

## Follow-up: Coherent Hero Entrance on Refresh

Reproduced fragmented load-time animation with a deterministic browser
assertion: pause the hero subtree animations at 150ms and inspect computed
styles. Before the fix, frame/approval opacity was 1, request opacity
0.513315 and action opacity 0.0947963, with separate translated subpanels.
Disabling only the two inner load animations made that assertion pass;
ancestors had visible overflow, excluding clipping as the cause.

Removed those inner CSS load animations and the unused keyframes. The hero
now opts into the shared reveal as one surface, including when above the
fold. User-triggered task/output animations remain. The reveal observer
checks its actual visibility threshold, and transition properties are only
applied to the revealed state, avoiding a fade-out while arming a reveal.
Reduced-motion styles also override a running whole-card transition.

Rebuilt 65 pages successfully. Re-ran the original assertion against the
static preview: at the same sampled time only the hero container fades/moves
(opacity 0.408511), while frame, request, action and approval all have own
opacity 1 and no own transform. The failing reproduction is now green.

Additional isolated Chromium assertions passed EN 1440x900, VI 390x700 and EN
320x640: refresh with the card partially above the viewport restores a fully
revealed card; task/dialog interaction, video autoplay, graph motion and no
horizontal overflow pass. A mobile refresh with less than the reveal
threshold visible waits until further scrolling. Initial reduced motion,
switching preference mid-transition and JavaScript-disabled visibility all
pass. No page errors. Temporary probes ran only in closed browser contexts;
no debug instrumentation or dependencies were added.

Prevention: use the shared whole-surface entrance for product previews;
reserve inner sequences for intentional user interactions, and inspect an
intermediate animation frame rather than only the settled screenshot.
