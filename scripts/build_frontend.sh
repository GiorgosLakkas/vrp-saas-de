#!/usr/bin/env bash
# Build locked browser assets locally; no CDN JavaScript in authenticated mode.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$ROOT/app/static/vendor"
# Sprint 22B: install exactly the committed, reviewed lock (integrity-checked).
# npm ci fails instead of re-resolving if package.json and the lock disagree.
# Update deliberately with scripts/lock_frontend.sh, never inside this build.
cp "$ROOT/frontend/package.json" "$ROOT/frontend/package-lock.json" "$TMP/"
npm ci --prefix "$TMP" --no-audit --no-fund
# Record the exact installed tree from this build, not a separately resolved audit.
if [[ -n "${ROUTEPILOT_FRONTEND_EVIDENCE_DIR:-}" ]]; then
  mkdir -p "$ROUTEPILOT_FRONTEND_EVIDENCE_DIR"
  cp "$TMP/package.json" "$TMP/package-lock.json" "$ROUTEPILOT_FRONTEND_EVIDENCE_DIR/"
fi
cp "$TMP/node_modules/maplibre-gl/dist/maplibre-gl.js" "$TMP/node_modules/maplibre-gl/dist/maplibre-gl.css" "$ROOT/app/static/vendor/"
printf '@tailwind base;\n@tailwind components;\n@tailwind utilities;\n' > "$TMP/input.css"
"$TMP/node_modules/.bin/tailwindcss" -i "$TMP/input.css" -o "$ROOT/app/static/vendor/tailwind.css" --content "$ROOT/app/static/index.html" --minify
