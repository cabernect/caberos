#!/usr/bin/env bash
# Build, sign and install caberos-desktop-helper for development.
#
# WHY SIGNING IS REQUIRED (macOS TCC):
# Screen Recording/Accessibility permissions are evaluated per binary.
# An ad-hoc linker-signed binary gets a new cdhash on every rebuild, so a
# TCC grant made for one build goes stale after the next — and the stale
# state does not fail cleanly: CGWindowListCreateImage blocks forever
# instead of returning null. Signing with a stable identity keeps the
# grant valid across rebuilds (same mechanism as normal app updates).
#
# The helper is installed to a stable path outside target/ because cargo
# rebuilds replace (and re-unsign) the build output; the backend prefers
# this installed copy over the raw build output.
set -euo pipefail

PROFILE="${1:-debug}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC_TAURI="$ROOT/frontend/src-tauri"
INSTALL_DIR="$HOME/Library/Application Support/CaberOS/bin"
TARGET_BIN="$SRC_TAURI/target/$PROFILE/caberos-desktop-helper"

if [ "$PROFILE" = "release" ]; then
    (cd "$SRC_TAURI" && cargo build --release --bin caberos-desktop-helper)
else
    (cd "$SRC_TAURI" && cargo build --bin caberos-desktop-helper)
fi

IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(.*\)"/\1/p' | head -1)"
if [ -n "$IDENTITY" ]; then
    codesign --force --sign "$IDENTITY" --identifier com.caberos.desktop-helper "$TARGET_BIN"
    echo "signed with: $IDENTITY"
else
    echo "WARNING: no codesigning identity found; the helper stays ad-hoc signed and" >&2
    echo "TCC permissions will go stale on every rebuild." >&2
fi

mkdir -p "$INSTALL_DIR"
cp "$TARGET_BIN" "$INSTALL_DIR/caberos-desktop-helper"
chmod 755 "$INSTALL_DIR/caberos-desktop-helper"
echo "installed: $INSTALL_DIR/caberos-desktop-helper"
