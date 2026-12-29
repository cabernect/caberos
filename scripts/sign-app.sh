#!/usr/bin/env bash
# Post-build signing for the packaged CaberOS.app.
#
# Two jobs in one:
# 1. Stable-identity signing when available — macOS TCC grants anchor on
#    the signing certificate, so every binary in the bundle signed with the
#    same cert keeps Accessibility/Screen Recording grants across updates.
#    Identity resolution order: $CABEROS_SIGN_IDENTITY, the project cert
#    "CaberOS Code Signing" when present in the keychain, ad-hoc fallback
#    (contributor machines — works, but grants re-prompt per binary change).
# 2. Explicit --identifier matching CFBundleIdentifier even when ad-hoc —
#    Tauri's linker signature otherwise derives a hash-based identifier
#    (caberos-<cdhash>) that fails usernotificationsd's entitlement check
#    (B41). The identifier fix is needed regardless of identity.
#
# Signs inside-out: nested binaries first (their signatures must exist and
# match before the bundle seal), the .app last. No --deep: explicit
# ordering is auditable and does not depend on traversal quirks.
set -euo pipefail

APP="${1:-$(dirname "$0")/../frontend/src-tauri/target/release/bundle/macos/CaberOS.app}"
IDENTIFIER="${CABEROS_BUNDLE_IDENTIFIER:-com.caberos.desktop}"
HELPER_IDENTIFIER="${CABEROS_HELPER_BUNDLE_IDENTIFIER:-com.caberos.desktop-helper}"
GATEWAY_IDENTIFIER="${CABEROS_GATEWAY_BUNDLE_IDENTIFIER:-com.caberos.gateway}"
IDENTITY="${CABEROS_SIGN_IDENTITY:-CaberOS Code Signing}"

if [ ! -d "$APP" ]; then
  echo "sign-app: $APP not found — run 'npm run desktop:build' first" >&2
  exit 1
fi

if security find-identity -v -p codesigning 2>/dev/null | grep -q "$IDENTITY"; then
  SIGN_ARGS=(--sign "$IDENTITY")
  MODE="$IDENTITY"
else
  SIGN_ARGS=(--sign -)
  MODE="ad-hoc (no '$IDENTITY' in keychain — TCC re-prompts per build)"
fi

sign_bin() {
  local bin="$1" ident="$2"
  if [ -f "$bin" ]; then
    codesign --force "${SIGN_ARGS[@]}" --identifier "$ident" "$bin"
    echo "sign-app: signed $(basename "$bin") as $ident"
  fi
}

# Nested executables — inside-out. Resources live under Contents/Resources.
RES="$APP/Contents/Resources"
sign_bin "$RES/resources/helper/caberos-desktop-helper" "$HELPER_IDENTIFIER"
sign_bin "$RES/resources/gateway/caberos-gateway/caberos-gateway" "$GATEWAY_IDENTIFIER"

# The bundle itself — its main binary is sealed by the bundle signature.
if ! codesign --force "${SIGN_ARGS[@]}" --identifier "$IDENTIFIER" "$APP"; then
  echo "sign-app: codesign failed" >&2
  exit 1
fi

echo "sign-app: $MODE — $(codesign -dv "$APP" 2>&1 | grep -E '^Identifier' | head -1)"
