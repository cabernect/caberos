"""Canonical channel ingress modes.

Mode support is platform-specific even when the streaming transport itself is
still being built (Discord gateway/Slack socket): configuration must validate
against the platform vocabulary instead of accepting meaningless strings.
"""

PLATFORM_MODES: dict[str, tuple[str, ...]] = {
    "telegram": ("polling", "webhook"),
    "zalo_bot": ("polling", "webhook"),
    "zalo_oa": ("webhook",),
    "discord": ("webhook", "gateway"),
    "slack": ("socket",),
}

DEFAULT_MODE = {
    "telegram": "polling",
    "zalo_bot": "polling",
    "zalo_oa": "webhook",
    "discord": "webhook",
    "slack": "socket",
}


def supported_modes(platform: str) -> tuple[str, ...]:
    return PLATFORM_MODES.get(platform, ("polling", "webhook"))


def default_mode(platform: str) -> str:
    return DEFAULT_MODE.get(platform, "polling")


def valid_mode(platform: str, mode: str) -> bool:
    return mode in supported_modes(platform)
