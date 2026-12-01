# v0.2.6 documentation validation

Date: 2026-12-01.
Baseline: `5c7697c`.
Validated source tree: `6869a65b8d82425e4b5b1cae2be0e389e7ce0ff7`.
Validated website subtree: `299d3a845b61f9db725a511c00ff44d249d044d5`.
Subsequent changes wrap a plan line, clarify the technical recent-window budget
and add non-website status notes. The website subtree is unchanged.

## Scope

- Replace the stale README preparation/roadmap text with v0.2.6 development
  status, implemented Rooms behavior and usage links.
- Add unreleased changelog entries and room modules/models/API/lifecycle,
  frontend helpers and retained-data backup details to the technical reference.
- Add matching English/Vietnamese guides and discovery links for room editing,
  notes/assignments, manual handoffs, provider disclosure, controls and files.
- Align plans/contracts with operator-selected `@Everyone`, the ordinary
  channel lifecycle and eligible completed-run artifact publication.
- Keep version manifests unchanged and the unrelated memory/post-run changes
  outside the staged documentation snapshot.

## Environment And Method

Exported the Git index to a temporary directory. Selected an existing cached
Node **22.23.4** binary through this command's PATH only; downloaded nothing
and did not change the user's default Node installation.

The initial export used an external `node_modules` symlink: Astro diagnostics
passed, but the static build failed because virtual style compilation resolved
components outside the project root. A copy-on-write copy of the installed
dependencies kept them inside the export and the final build passed. Dependency
versions and lockfiles are unchanged.

## Results

- `npm run build` in the exported `website/`: passed.
- Locale coverage: 30 documentation pages per locale.
- Astro diagnostics: 0 errors, 0 warnings, 0 hints.
- Static generation: 65 pages, including both Rooms guides, search and sitemap.
- HTML link check: 529 local documentation links/anchors across the two
  landing pages, agent concept pages and Rooms guides resolve.
- README, changelog and technical-reference Markdown file links exist.
- `git diff --cached --check`: passed.

External URLs and GitHub host-relative navigation were not network-tested.
These are documentation/source checks, not packaged/platform runtime evidence.
W5 integrated acceptance, including complete A18-A20 scenarios, remains open.
