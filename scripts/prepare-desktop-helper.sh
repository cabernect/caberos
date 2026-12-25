#!/usr/bin/env bash
# Build, sign and stage caberos-desktop-helper as a Tauri bundle resource.
#
# macOS only — the script exits 0 with a note elsewhere so cross-platform
# beforeBuildCommand chains do not need conditional logic.
#
# Signing matters here even though sign-app.sh re-signs the bundle: a
# stable-identity signature is what lets macOS TCC grants survive updates
# (grants anchor on the signing certificate, not the binary bytes). Falls
# back to ad-hoc when no identity is available (contributor machines) —
# computer use still works, grants just re-prompt per binary change.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC_TAURI="$ROOT/frontend/src-tauri"
HELPER_CRATE="$ROOT/frontend/desktop-helper"
DEST_DIR="$SRC_TAURI/resources/helper"
DEST="$DEST_DIR/caberos-desktop-helper"
IDENTITY="${CABEROS_SIGN_IDENTITY:-CaberOS Code Signing}"

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "prepare-desktop-helper: macOS only — skipping on $(uname -s)"
    exit 0
fi

# Bootstrap: the Tauri build script validates bundle resources at compile
# time — including this very helper — so the resource must exist BEFORE the
# first cargo build. Prefer a previously built binary; fall back to an empty
# placeholder that the real copy below overwrites on success.
if [ ! -s "$DEST" ]; then
    mkdir -p "$DEST_DIR"
    if [ -f "$HELPER_CRATE/target/release/caberos-desktop-helper" ]; then
        cp "$HELPER_CRATE/target/release/caberos-desktop-helper" "$DEST"
    else
        : > "$DEST"
    fi
fi

(cd "$HELPER_CRATE" && cargo build --release)

mkdir -p "$DEST_DIR"
cp "$HELPER_CRATE/target/release/caberos-desktop-helper" "$DEST"
chmod +x "$DEST"

if security find-identity -v -p codesigning 2>/dev/null | grep -q "$IDENTITY"; then
    codesign --force --sign "$IDENTITY" --identifier com.caberos.desktop-helper "$DEST"
    echo "prepare-desktop-helper: staged + signed with '$IDENTITY'"
else
    echo "prepare-desktop-helper: staged (no '$IDENTITY' identity — ad-hoc, TCC re-prompts per build)"
fi
