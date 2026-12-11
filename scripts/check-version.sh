#!/usr/bin/env bash
# Verify that all CaberOS version manifests agree.
#
# Usage: ./scripts/check-version.sh
# Exit 0 if all versions match, exit 1 if they drift.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

# Windows ships "python", not "python3", and also plants App Execution Alias
# stubs that exist on PATH but fail when run. So probe by executing, not by
# looking the name up. This script runs on the Windows release runner too.
PY=""
for candidate in python3 python py; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "pass" >/dev/null 2>&1; then
    PY="$candidate"
    break
  fi
done
if [ -z "$PY" ]; then
  echo "No working python interpreter found on PATH." >&2
  exit 1
fi

# Extract versions from each manifest
BACKEND_VERSION=$(grep '^version = ' backend/pyproject.toml | head -1 | sed 's/version = "\(.*\)"/\1/')
PACKAGE_VERSION=$($PY -c "import json; print(json.load(open('frontend/package.json'))['version'])")
CARGO_VERSION=$(grep '^version = ' frontend/src-tauri/Cargo.toml | head -1 | sed 's/version = "\(.*\)"/\1/')
TAURI_VERSION=$($PY -c "import json; print(json.load(open('frontend/src-tauri/tauri.conf.json'))['version'])")
WEBSITE_VERSION=$($PY -c "import json; print(json.load(open('website/package.json'))['version'])")

# backend/uv.lock records the editable agentos package version — check it
# too so a missed `uv lock` after a bump is caught here.
LOCK_VERSION=""
if [ -f backend/uv.lock ]; then
  LOCK_VERSION=$($PY -c "
import re
text = open('backend/uv.lock').read()
m = re.search(r'\[\[package\]\]\nname = \"agentos\"\nversion = \"([^\"]+)\"', text)
print(m.group(1) if m else '')
")
fi

echo "  backend/pyproject.toml:       $BACKEND_VERSION"
echo "  backend/uv.lock:              ${LOCK_VERSION:-<missing>}"
echo "  frontend/package.json:        $PACKAGE_VERSION"
echo "  frontend/src-tauri/Cargo.toml: $CARGO_VERSION"
echo "  frontend/src-tauri/tauri.conf: $TAURI_VERSION"
echo "  website/package.json:          $WEBSITE_VERSION"

# Check if they all agree
VERSIONS="$BACKEND_VERSION $PACKAGE_VERSION $CARGO_VERSION $TAURI_VERSION $WEBSITE_VERSION"
if [ -n "$LOCK_VERSION" ]; then
  VERSIONS="$VERSIONS $LOCK_VERSION"
fi
UNIQUE=$(echo "$VERSIONS" | tr ' ' '\n' | sort -u | wc -l | tr -d ' ')

if [ "$UNIQUE" -ne 1 ]; then
  echo ""
  echo "❌ Version drift detected! Manifests do not agree."
  echo "Run ./scripts/set-version.sh <version> to fix."
  exit 1
fi

echo ""
echo "✅ All manifests agree: $BACKEND_VERSION"
