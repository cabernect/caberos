"""Shared media limits and helpers for channel adapters (v0.2.8/W6).

One ceiling set for both directions, matching the application-wide
attachment limits: 15 MiB images, 20 MiB other files, 8 files / 40 MiB per
message. Platform APIs may impose lower ceilings — adapters tighten, never
loosen.
"""

import re
from pathlib import Path
from urllib.parse import urlparse

import httpx

from ..ssl_utils import SSL_CERT_PATH

MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_FILES_PER_MESSAGE = 8
MAX_TOTAL_BYTES = 40 * 1024 * 1024

# Telegram sendPhoto accepts photos up to 10 MB; larger images keep their
# original bytes via sendDocument instead of being recompressed.
PHOTO_SEND_MAX_BYTES = 10 * 1024 * 1024

# Media captions are capped well below message text on every platform.
CAPTION_MAX_CHARS = 1024

_UNSAFE_FILENAME_CHARS = re.compile(r"[^\w.\- ()\[\]]", re.UNICODE)


class MediaError(Exception):
    """A user-visible media failure — safe to show in chat, never carries
    transport details (tokens, URLs) that must stay out of logs and replies."""


def max_bytes_for(mime_type: str) -> int:
    return MAX_IMAGE_BYTES if mime_type.startswith("image/") else MAX_FILE_BYTES


def validate_media_sizes(items: list[tuple[str, int]]) -> None:
    """Enforce count/per-file/aggregate ceilings before any bytes move.

    ``items`` is ``(mime_type, declared_size)`` pairs. Raises MediaError with
    a user-safe message on the first violation.
    """
    if len(items) > MAX_FILES_PER_MESSAGE:
        raise MediaError(
            f"Too many attachments — this channel accepts at most "
            f"{MAX_FILES_PER_MESSAGE} files per message."
        )
    total = 0
    for mime_type, size in items:
        limit = max_bytes_for(mime_type)
        if size > limit:
            kind = "image" if mime_type.startswith("image/") else "file"
            raise MediaError(
                f"Attachment is too large — {kind}s are limited to "
                f"{limit // (1024 * 1024)} MiB on this channel."
            )
        total += size
    if total > MAX_TOTAL_BYTES:
        raise MediaError(
            f"Attachments exceed the {MAX_TOTAL_BYTES // (1024 * 1024)} MiB "
            "per-message limit — send fewer or smaller files."
        )


def allowed_media_url(url: str, host_suffixes: tuple[str, ...]) -> bool:
    """True when ``url`` is a plain http(s) URL on an allow-listed host.

    Platform-supplied media links are untrusted input: only known CDN
    suffixes may be fetched, and only over http/https. ``host_suffixes``
    entries match the host itself or any subdomain (``cdn.example.com``
    matches ``example.com``).
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == s or host.endswith(f".{s}") for s in host_suffixes)


async def download_bounded(
    url: str,
    limit: int,
    host_suffixes: tuple[str, ...],
) -> bytes:
    """Stream-download ``url`` with a hard byte ceiling and host allow-list.

    Never buffers past ``limit``; raises MediaError with a user-safe message.
    """
    if not allowed_media_url(url, host_suffixes):
        raise MediaError("attachment URL is not on an allowed host")
    chunks: list[bytes] = []
    total = 0
    async with httpx.AsyncClient(timeout=60, verify=SSL_CERT_PATH) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise MediaError("file download failed")
            async for chunk in resp.aiter_bytes(1024 * 256):
                total += len(chunk)
                if total > limit:
                    raise MediaError(f"file exceeds the {limit // (1024 * 1024)} MiB channel limit")
                chunks.append(chunk)
    return b"".join(chunks)


def sanitize_filename(name: str | None, fallback: str = "file") -> str:
    """Reduce a platform-supplied filename to a safe display/storage name.

    Keeps the basename only, strips control characters and path separators,
    and caps length. Never returns an empty or dot-leading name.
    """
    base = Path(name or "").name.strip()
    base = _UNSAFE_FILENAME_CHARS.sub("_", base).strip(" .")
    if not base or base in (".", ".."):
        base = fallback
    if len(base) > 120:
        stem, suffix = Path(base).stem, Path(base).suffix
        base = (stem[: 120 - len(suffix)] or fallback) + suffix
    return base
