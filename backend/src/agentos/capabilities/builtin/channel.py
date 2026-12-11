"""Channel media capabilities (v0.2.8/W6).

``channel_send_file`` is opt-in only: agents with ``capabilities=None``
never receive it — each use requires an explicit CapabilityGrant (see
catalog._OPT_IN_CAPABILITY_NAMES). The grant is the authority boundary;
the tool itself re-validates workspace containment, destination allow-lists
and per-run file ceilings on every call.
"""

from ..registry import CapabilityDef, registry
from ..tools import channel as channel_tools


def register() -> None:
    registry.register(
        CapabilityDef(
            name="channel_send_file",
            kind="tool",
            effects=frozenset({"external_write"}),
            egress=True,
            description=(
                "Deliver a workspace file to the user. REQUIRED whenever the "
                "user should receive a file — on external channels "
                "(Telegram/Discord/Zalo) your reply text cannot attach files "
                "and a workspace path in your reply is NOT delivered; the "
                "user only sees this file if you call this tool. Queues the "
                "file for delivery to this conversation's channel when the "
                "run completes (sends to the originating conversation), or "
                "inside a scheduled run whose result_destination sets "
                "file_policy='selected'. path is workspace-relative; caption "
                "is optional (<=1024 chars). Limits: images 15 MiB, other "
                "files 20 MiB, 8 files / 40 MiB per run. The file is "
                "snapshotted at selection time — later workspace edits do "
                "not change what is sent."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path of the file to send",
                    },
                    "caption": {
                        "type": "string",
                        "description": "Optional caption shown with the file (max 1024 chars)",
                    },
                },
                "required": ["path"],
            },
            execute=channel_tools.channel_send_file,
        )
    )
