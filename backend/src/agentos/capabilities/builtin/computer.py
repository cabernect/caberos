"""Computer-use capabilities (v0.2.10/W7).

All four are opt-in only: agents with ``capabilities=None`` never receive
them — each requires an explicit CapabilityGrant (see
catalog._OPT_IN_CAPABILITY_NAMES). The grant is the authority boundary;
the governed computer-use skill teaches usage but grants nothing.

Desktop access operates the host machine's GUI — outside workspace
sandbox containment. ``computer_act`` and ``computer_apps`` activation
require approval by default; observation, listing and release do not.
"""

from ..registry import CapabilityDef, registry
from ..tools import computer as computer_tools

_ACTION_ITEM = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "enum": ["press", "set_text", "scroll", "key", "click", "drag"],
            "description": (
                "press: activate element (or click at x,y); set_text: replace "
                "an element's text; scroll: scroll at element or x,y; "
                "key: chord e.g. ['cmd','c']; click: element or x,y point; "
                "drag: hold at element or x,y, move to to_element or to_x/to_y, release"
            ),
        },
        "element": {
            "type": "string",
            "description": "Element ref from computer_observe (e.g. 'e3')",
        },
        "x": {"type": "number", "description": "Display x coordinate"},
        "y": {"type": "number", "description": "Display y coordinate"},
        "to_element": {
            "type": "string",
            "description": "Drag drop target element ref — resolves to its center",
        },
        "to_x": {"type": "number", "description": "Drag end x coordinate"},
        "to_y": {"type": "number", "description": "Drag end y coordinate"},
        "coordinate_space": {
            "type": "string",
            "enum": ["display", "screenshot"],
            "description": "display: global desktop points (default); screenshot: pixels from this observation's image, mapped automatically",
        },
        "text": {"type": "string", "description": "Text for set_text"},
        "keys": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Key chord for key actions, e.g. ['cmd','c']",
        },
        "direction": {
            "type": "string",
            "enum": ["up", "down", "left", "right"],
            "description": "Scroll direction",
        },
        "amount": {"type": "integer", "description": "Scroll amount (default 3)"},
    },
    "required": ["type"],
}


def register() -> None:
    registry.register(
        CapabilityDef(
            name="computer_apps",
            kind="tool",
            effects=frozenset({"read", "desktop_control"}),
            egress=False,
            require_approval=False,
            description=(
                "List running applications and their windows, activate "
                "(focus) one, or launch one by its macOS name. action='list' "
                "is read-only and needs no ownership; 'activate' and "
                "'launch' take desktop ownership and are actions — they "
                "require approval by default. Launch accepts the exact app "
                "name (e.g. 'Microsoft Outlook') and foregrounds the app. "
                "Returns app names, pids, bundle ids and window ids/titles "
                "usable as computer_observe targets."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "activate", "launch"],
                        "description": "list (default), activate a running app, or launch one by name",
                    },
                    "app": {
                        "type": "string",
                        "description": "App name, bundle id or pid to activate",
                    },
                },
            },
            execute=computer_tools.computer_apps,
        )
    )
    registry.register(
        CapabilityDef(
            name="computer_observe",
            kind="tool",
            effects=frozenset({"read"}),
            egress=False,
            require_approval=False,
            description=(
                "Observe a macOS app/window through the accessibility tree: "
                "returns an observation_id, a bounded element list with "
                "stable refs (e1, e2, …) and a serialized tree. Pass 'app' "
                "(name/bundle id) or 'window_id' (from computer_apps); "
                "defaults to the frontmost app's first window. Set "
                "screenshot=true for a window/screen capture — included "
                "only when the model supports images. Element refs expire "
                "with the observation; re-observe after any UI change. "
                "Takes desktop ownership on first use."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": "App name or bundle id to observe",
                    },
                    "window_id": {
                        "type": "integer",
                        "description": "Specific window id from computer_apps",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "AX tree depth, 1-12 (default 8)",
                    },
                    "max_elements": {
                        "type": "integer",
                        "description": "Element cap, 1-500 (default 500)",
                    },
                    "screenshot": {
                        "type": "boolean",
                        "description": (
                            "Also capture a screenshot. Costly: images occupy context on every "
                            "later turn. Use when the tree lacks the target (unlabeled canvas "
                            "content) or you must verify visual state — not needed when the "
                            "element tree already answers your question."
                        ),
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["window", "screen"],
                        "description": "Screenshot scope (default window)",
                    },
                },
            },
            execute=computer_tools.computer_observe,
        )
    )
    registry.register(
        CapabilityDef(
            name="computer_act",
            kind="tool",
            effects=frozenset({"desktop_control", "read"}),
            egress=False,
            require_approval=True,
            description=(
                "Act on the desktop using an observation_id from "
                "computer_observe. Each action is {type, element?, x?, y?, "
                "text?, keys?, direction?, amount?} with type one of "
                "press, set_text, scroll, key, click, drag. Example: "
                '{"type": "press", "element": "e7"}. Prefer element refs '
                "(accessibility-first); use x/y coordinates only when no "
                "element covers the target — never pass both (the element "
                "wins and coordinates are ignored). Stale or foreign refs are "
                "rejected — re-observe instead of guessing. Actions on "
                "CaberOS's own windows are refused. Requires approval by "
                "default and desktop ownership. Set observe_after={} (or "
                "{screenshot:true}) to get a fresh observation in this same "
                "call, avoiding another model round trip. This also needs "
                "computer_observe permission. Input uses the shared cursor/focus."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "observation_id": {
                        "type": "string",
                        "description": "observation_id from computer_observe",
                    },
                    "actions": {
                        "type": "array",
                        "items": _ACTION_ITEM,
                        "description": "Ordered actions, max 10 per call",
                    },
                    "observe_after": {
                        "type": "object",
                        "description": "Read back the SAME window after input; returned state is evidence, not automatic success",
                        "properties": {
                            "screenshot": {"type": "boolean"},
                            "max_depth": {"type": "integer", "minimum": 1, "maximum": 12},
                            "max_elements": {"type": "integer", "minimum": 1, "maximum": 500},
                            "settle_ms": {"type": "integer", "minimum": 0, "maximum": 1000},
                        },
                        "additionalProperties": False,
                    },
                },
                "required": ["observation_id", "actions"],
            },
            execute=computer_tools.computer_act,
        )
    )
    registry.register(
        CapabilityDef(
            name="computer_release",
            kind="tool",
            effects=frozenset({"desktop_control"}),
            egress=False,
            require_approval=False,
            description=(
                "Release desktop ownership and discard all element "
                "references for this run. Held keys/buttons are released; "
                "user apps are never closed. Ownership also ends "
                "automatically when the run finishes or is stopped."
            ),
            parameters_schema={"type": "object", "properties": {}},
            execute=computer_tools.computer_release,
        )
    )
