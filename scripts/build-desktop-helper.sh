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
# WHY VERSIONED INSTALL PATHS (proven experimentally 2026-12-22):
# overwriting a binary IN PLACE permanently poisons that exact path —
# capture deadlocks even after the file is cleanly replaced or permission
# re-granted, while the same bytes at any fresh path capture instantly
# with no new prompt (the identity-matched grant carries over). The
# invariant: no path is ever reused with different content. Installing
# under the binary's own cdhash enforces it — identical rebuilds skip,
# changed rebuilds get a brand-new path, nothing is ever overwritten.
#
# The helper is installed outside target/ because cargo rebuilds replace
# (and re-unsign) the build output; the backend prefers this installed
# copy over the raw build output.
set -euo pipefail

PROFILE="${1:-debug}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC_TAURI="$ROOT/frontend/src-tauri"
INSTALL_DIR="$HOME/Library/Application Support/CaberOS/bin"
HELPER_CRATE="$ROOT/frontend/desktop-helper"
TARGET_BIN="$HELPER_CRATE/target/$PROFILE/caberos-desktop-helper"

if [ "$PROFILE" = "release" ]; then
    (cd "$HELPER_CRATE" && cargo build --release)
else
    (cd "$HELPER_CRATE" && cargo build)
fi

# Prefer the project's self-signed identity so dev and packaged builds share
# one TCC identity (one grant covers both). Fall back to any identity.
IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(.*\)"/\1/p' | grep -x 'CaberOS Code Signing' | head -1)"
if [ -z "$IDENTITY" ]; then
    IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(.*\)"/\1/p' | head -1)"
fi
if [ -n "$IDENTITY" ]; then
    codesign --force --sign "$IDENTITY" --identifier com.caberos.desktop-helper "$TARGET_BIN"
    echo "signed with: $IDENTITY"
else
    echo "WARNING: no codesigning identity found; the helper stays ad-hoc signed and" >&2
    echo "TCC permissions will go stale on every rebuild." >&2
fi

mkdir -p "$INSTALL_DIR"

CDHASH="$(codesign -dvvv "$TARGET_BIN" 2>&1 | sed -n 's/^CDHash=//p' | head -1)"
if [ -z "$CDHASH" ]; then
    CDHASH="unsigned-$(shasum -a 256 "$TARGET_BIN" | cut -c1-12)"
fi
VERSIONED="$INSTALL_DIR/caberos-desktop-helper-${CDHASH:0:12}"

if [ -e "$VERSIONED" ]; then
    echo "install up to date: $VERSIONED"
else
    # Write-then-rename within the same directory — never an in-place
    # overwrite, even on the very first install of this cdhash.
    cp "$TARGET_BIN" "$VERSIONED.tmp"
    chmod 755 "$VERSIONED.tmp"
    mv "$VERSIONED.tmp" "$VERSIONED"
    echo "installed: $VERSIONED"
fi

# Older builds are dead weight once replaced — running processes keep
# their unlinked copy alive, so unlinking is safe on macOS.
for old in "$INSTALL_DIR"/caberos-desktop-helper-*; do
    [ "$old" = "$VERSIONED" ] || rm -f "$old"
done
# The legacy unversioned path is known-poisoned TCC state — never reinstall it.
rm -f "$INSTALL_DIR/caberos-desktop-helper"
