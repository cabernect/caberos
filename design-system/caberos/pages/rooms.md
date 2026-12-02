# Page: Rooms

Routes: `/rooms`, `/rooms/:roomId`

Uses the canonical tokens, Geist typography and shared components from
`design-system/caberos/MASTER.md`.

## Directory

- Standard `PageHeader`: Workspace / Rooms, title, description and New room.
- Openable room cards show the room name, agent count and archived state.
- New room opens an inline, labelled form. Errors remain visible on the page.
- Empty state explains how to start; no permanently empty conversation pane.

## Conversation

- Desktop: app sidebar, compact room navigation, conversation column.
- Below 1024px, room navigation gives way to an All rooms back button.
- Compact conversation header: room name, activity and Members toggle.
- Centred, 768px reading rail. Operator messages use the existing ink bubble
  with the dark-theme accent-tint override. Agent responses use the shared
  Markdown renderer without enclosing cards.
- Agent identity and shape/word/colour status stay attached to every response.
  Reply remains available; active runs retain their Stop control.
- Floating surface composer with recipient toggles, reply context and a
  Note/Assign action. Explicit selection, not typed mention text, assigns work.
- Polling follows the conversation only while the reader is near the bottom.

## Members And Mobile

- Member management lives in a toggleable side panel, not above the timeline.
- Below 1280px, the panel overlays the conversation and dismisses with its
  close control, backdrop or Escape. Closing returns focus to Members.
- The sharing/provider disclosure appears beside the Add to room control.
- Busy members cannot be removed; active work disables archiving.
- Archived rooms preserve readable history without composer or mutation
  controls.
- Dynamic viewport height and wrapping recipient chips keep the mobile
  composer within the screen. Colours and statuses use theme tokens.
