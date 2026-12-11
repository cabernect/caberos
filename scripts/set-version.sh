#!/usr/bin/env bash
# Set a single release version across all CaberOS version manifests.
#
# Usage: ./scripts/set-version.sh 0.1.3
#
# Updates:
# - backend/pyproject.toml
# - frontend/package.json
# - frontend/package-lock.json (version + package.version)
# - frontend/src-tauri/Cargo.toml
# - frontend/src-tauri/tauri.conf.json
#
# After running, verify with: ./scripts/check-version.sh
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "Usage: $0 <version>"
  echo "Example: $0 0.1.3"
  exit 1
fi

VERSION="$1"

# Validate semver-ish format
if ! echo "$VERSION" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.]+)?$'; then
  echo "Error: version must be in semver format (e.g. 0.1.3 or 0.1.3-beta)"
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

echo "Setting version to $VERSION across all manifests..."

# 1. backend/pyproject.toml
sed -i.bak "s/^version = \".*\"/version = \"$VERSION\"/" backend/pyproject.toml
rm -f backend/pyproject.toml.bak
echo "  ✓ backend/pyproject.toml"

# 1b. backend/uv.lock — uv records the editable package's own version there;
# without this the lockfile drifts (e.g. stayed 0.2.6 while pyproject said
# 0.2.7). `uv lock` resolves and rewrites it.
if [ -f backend/uv.lock ]; then
  if command -v uv >/dev/null 2>&1; then
    (cd backend && uv lock) >/dev/null
    echo "  ✓ backend/uv.lock"
  else
    echo "  ⚠ uv not on PATH — backend/uv.lock NOT updated; run 'cd backend && uv lock'"
  fi
fi

# 2. frontend/package.json
sed -i.bak "s/\"version\": \".*\"/\"version\": \"$VERSION\"/" frontend/package.json
rm -f frontend/package.json.bak
echo "  ✓ frontend/package.json"

# 3. frontend/package-lock.json (if it exists)
if [ -f frontend/package-lock.json ]; then
  # Update the root package version
  python3 -c "
import json, sys
with open('frontend/package-lock.json', 'r') as f:
    lock = json.load(f)
# Update root lockfile version
if 'version' in lock:
    lock['version'] = '$VERSION'
# Update the root package entry's version
if 'packages' in lock and '' in lock['packages']:
    lock['packages']['']['version'] = '$VERSION'
with open('frontend/package-lock.json', 'w') as f:
    json.dump(lock, f, indent=2)
    f.write('\n')
"
  echo "  ✓ frontend/package-lock.json"
fi

# 4. frontend/src-tauri/Cargo.toml
sed -i.bak "s/^version = \".*\"/version = \"$VERSION\"/" frontend/src-tauri/Cargo.toml
rm -f frontend/src-tauri/Cargo.toml.bak
echo "  ✓ frontend/src-tauri/Cargo.toml"

# 5. frontend/src-tauri/tauri.conf.json
sed -i.bak "s/\"version\": \".*\"/\"version\": \"$VERSION\"/" frontend/src-tauri/tauri.conf.json
rm -f frontend/src-tauri/tauri.conf.json.bak
echo "  ✓ frontend/src-tauri/tauri.conf.json"

sed -i.bak "s/\"version\": \".*\"/\"version\": \"$VERSION\"/" website/package.json
rm -f website/package.json.bak
if [ -f website/package-lock.json ]; then
  python3 -c "
import json
with open('website/package-lock.json', 'r') as f:
    lock = json.load(f)
if 'version' in lock:
    lock['version'] = '$VERSION'
if 'packages' in lock and '' in lock['packages']:
    lock['packages']['']['version'] = '$VERSION'
with open('website/package-lock.json', 'w') as f:
    json.dump(lock, f, indent=2)
    f.write('\\n')
"
fi
echo "  ✓ website/package.json"

echo ""
echo "All manifests updated to $VERSION"
echo "Run ./scripts/check-version.sh to verify consistency."
