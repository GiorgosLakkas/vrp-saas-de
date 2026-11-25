#!/usr/bin/env bash
# Build pinned browser assets locally; no CDN JavaScript in authenticated mode.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$ROOT/app/static/vendor"
npm install --prefix "$TMP" --no-audit --no-fund --no-save maplibre-gl@4.7.1 tailwindcss@3.4.17
cp "$TMP/node_modules/maplibre-gl/dist/maplibre-gl.js" "$TMP/node_modules/maplibre-gl/dist/maplibre-gl.css" "$ROOT/app/static/vendor/"
printf '@tailwind base;\n@tailwind components;\n@tailwind utilities;\n' > "$TMP/input.css"
"$TMP/node_modules/.bin/tailwindcss" -i "$TMP/input.css" -o "$ROOT/app/static/vendor/tailwind.css" --content "$ROOT/app/static/index.html" --minify
