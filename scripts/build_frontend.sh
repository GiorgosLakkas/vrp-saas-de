#!/usr/bin/env bash
# Build pinned browser assets locally; no CDN JavaScript in authenticated mode.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$ROOT/app/static/vendor"
printf '%s\n' '{"name":"routepilot-frontend-build","version":"1.0.0","private":true}' > "$TMP/package.json"
npm install --prefix "$TMP" --no-audit --no-fund --save-exact maplibre-gl@4.7.1 tailwindcss@3.4.17
# Record the exact resolved tree from this build, not a separately resolved audit.
if [[ -n "${ROUTEPILOT_FRONTEND_EVIDENCE_DIR:-}" ]]; then
  mkdir -p "$ROUTEPILOT_FRONTEND_EVIDENCE_DIR"
  cp "$TMP/package.json" "$TMP/package-lock.json" "$ROUTEPILOT_FRONTEND_EVIDENCE_DIR/"
fi
cp "$TMP/node_modules/maplibre-gl/dist/maplibre-gl.js" "$TMP/node_modules/maplibre-gl/dist/maplibre-gl.css" "$ROOT/app/static/vendor/"
printf '@tailwind base;\n@tailwind components;\n@tailwind utilities;\n' > "$TMP/input.css"
"$TMP/node_modules/.bin/tailwindcss" -i "$TMP/input.css" -o "$ROOT/app/static/vendor/tailwind.css" --content "$ROOT/app/static/index.html" --minify
