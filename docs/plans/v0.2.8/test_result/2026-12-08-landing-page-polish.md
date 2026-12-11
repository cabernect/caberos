# Landing Page Polish - Local Evidence

Historical first-pass evidence. The screenshot/film direction was rejected
after visual review and replaced by the interactive example documented in
`2026-12-08-interactive-landing.md`. The results below describe that earlier
tree, not the current landing page.

Candidate: dirty `feat/v0.2.8` at `3c75a41`, not released.
Tracked website source diff hash (`git hash-object --stdin`):
`89cec55a6c6a7e1292314310a3c46bbd3d0d1c5c`.
New `ProductScene.astro` SHA-256:
`a8a48687f1d5379a142068988771cbf0f2fcde58b8ce50f07382f2dd698527ac`.

## Changes

- Retain ivory/olive branding; replace the ambient diagram with a labeled
  recorded product capture and explanatory framing.
- Compact native mobile navigation with Escape/outside-click/link dismissal.
- Editorial promises/use cases/setup and a screenshot-led feature section.
- User-initiated film playback; no automatic looping or decorative node motion.
- Progressive scroll reveals and reduced-motion support.
- Align EN/VI copy and distinguish local storage from authorized cloud egress.
  Remove the claim that released scheduled results already reach chat channels.

## Checks Executed

- macOS, Node 22.23.4 from the existing local npm cache, Astro 7.4.13.
- In `website`, with that Node directory prepended to PATH: `npm run build`.
  Locale coverage: 30 documentation page pairs; Astro check: zero errors,
  warnings or hints; static build: 65 pages. Build still emits Starlight
  warnings for the empty i18n collection and missing docs/404 entry.
- `git diff --check`: pass.
- Agent-browser Chromium checks against local development (:4321) and static
  preview (:4322): EN/VI, light/dark, desktop 1440px and narrow 320/390px.
- Mobile header measured 66px versus 141px before this pass.
- Mobile menu opens; Escape closes it and returns focus to summary; navigation
  links close the menu. Demo anchor reaches its 90px sticky-header offset.
- Reduced-motion emulation: zero pending reveal markers, zero H1 animations;
  video remains paused until requested.
- Fixed a tablet glow overflow; verified 768px viewport / 768px scroll width
  on the final static VI page. No horizontal overflow on checked narrow views.
- Shared header on VI download page: 66px, no horizontal overflow.
- Agent-browser reported no page errors on checked pages.

## Limitations

Existing recorded assets are reused and explicitly labeled, not represented
as live/current-version captures. The full film is still a desktop recording;
fresh release-specific/mobile footage would be a separate media task.

A JS-file-blocking probe did not disable the inlined production scripts, so it
is not evidence of no-JavaScript behavior. A subsequent Playwright MCP
no-JavaScript-context check was blocked by its browser profile already being
in use. The visible-by-default fallback is source-checked, not claimed as a
completed no-JavaScript browser test. Safari/Firefox, deployment and release
artifact gates were not executed. No downloads, real channel sends, model
calls, commits or publication were performed for this website work.
