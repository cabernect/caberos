"""Image generation/editing capabilities.

Registration order within this module matches the original
single-file builtin.py ordering.
"""

from ..registry import CapabilityDef, registry
from ..tools.media import image_edit, image_generate

# Optional per-call overrides shared by image_generate/image_edit — the
# normalized enums OpenRouter's /images API accepts. Providers clamp to
# their own supported subset, so no per-model mapping is needed. Pinned
# binding options (size/resolution/quality) remain operator policy and win.
_ASPECT_RATIO_PROP = {
    "type": "string",
    "enum": [
        "1:1",
        "1:2",
        "1:3",
        "1:4",
        "1:8",
        "2:1",
        "2:3",
        "3:1",
        "2.35:1",
        "3:2",
        "3:4",
        "4:1",
        "4:3",
        "4:5",
        "5:2",
        "5:4",
        "5:7",
        "7:5",
        "8:1",
        "9:16",
        "16:9",
        "9:19.5",
        "19.5:9",
        "9:20",
        "20:9",
        "9:21",
        "21:9",
        "auto",
    ],
    "description": "Desired composition ratio — forwarded to providers that "
    "accept it (providers clamp to their supported subset). Combines with "
    "resolution; ignored when the binding pins a pixel size.",
}
_RESOLUTION_PROP = {
    "type": "string",
    "enum": ["512", "768", "1K", "1.5K", "2K", "2.5K", "3.5K", "4K", "8K"],
    "description": "Output resolution tier — forwarded to providers that "
    "accept it. Combines with aspect_ratio; ignored when the binding pins "
    "a resolution or pixel size.",
}
_SIZE_PROP = {
    "type": "string",
    "enum": ["1024x1024", "1536x1024", "1024x1536"],
    "description": "Exact output pixels — authoritative upstream, so it "
    "cannot be combined with resolution or aspect_ratio in the same call. "
    "Ignored when the binding pins a size or resolution.",
}
_QUALITY_PROP = {
    "type": "string",
    "enum": ["low", "medium", "high", "xhigh", "max"],
    "description": "Rendering quality tier — forwarded to providers that "
    "accept it. Ignored when the binding pins a quality.",
}

_OPTIONAL_MEDIA_PROPS = {
    "aspect_ratio": _ASPECT_RATIO_PROP,
    "resolution": _RESOLUTION_PROP,
    "size": _SIZE_PROP,
    "quality": _QUALITY_PROP,
}


def register() -> None:
    registry.register(
        CapabilityDef(
            name="image_generate",
            effects=frozenset({"workspace_write"}),
            kind="tool",
            description="Generate one image from a text prompt and save it as a "
            "tracked workspace artifact. To edit an existing workspace image, "
            "use image_edit instead. Requires a configured image binding "
            "(Settings → Tools) — provider, model and format are "
            "operator-set; aspect_ratio, resolution, size and quality may be "
            "passed per call unless the operator pinned them.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Image prompt (max 4000 chars)",
                    },
                    **_OPTIONAL_MEDIA_PROPS,
                },
                "required": ["prompt"],
            },
            egress=True,
            require_approval=True,
            subject_scoped=False,
            # Billable provider call — gated + reserved against the run's
            # cost envelope before dispatch (W5.12/D09). 0.25 is a
            # conservative per-image reservation ceiling; actual cost
            # settles through the ledger.
            cost_bearing=True,
            estimated_cost_usd=0.25,
            execute=image_generate,
        )
    )

    registry.register(
        CapabilityDef(
            name="image_edit",
            effects=frozenset({"workspace_write"}),
            kind="tool",
            description="Edit a workspace image (e.g. an attachment or prior "
            "artifact) following an instruction, and save the result as a "
            "tracked workspace artifact. For fresh generation without a source "
            "image, use image_generate instead. Requires a configured image "
            "binding (Settings → Tools).",
            parameters_schema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Edit instruction (max 4000 chars)",
                    },
                    "source_image": {
                        "type": "string",
                        "description": "Workspace-relative path to the image to edit",
                    },
                    **_OPTIONAL_MEDIA_PROPS,
                },
                "required": ["prompt", "source_image"],
            },
            egress=True,
            require_approval=True,
            subject_scoped=False,
            cost_bearing=True,
            estimated_cost_usd=0.25,
            execute=image_edit,
        )
    )
