#!/usr/bin/env bash
# Sprint 22B: deliberately update frontend/package-lock.json inside the
# digest-pinned Node base image from the Dockerfile.
#
# Usage (Docker required): edit the exact versions in frontend/package.json,
# then run:
#   bash scripts/lock_frontend.sh
#
# Resolves only the lock (no install scripts run). Review the git diff,
# dependency evidence (npm audit) and CI before committing the result.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="$(sed -n 's/^FROM \(node:[^ ]*@sha256:[a-f0-9]\{64\}\).*$/\1/p' "$ROOT/Dockerfile")"
[[ -n "$IMAGE" ]] || { echo "Dockerfile Node base image is not digest-pinned" >&2; exit 1; }
docker run --rm -v "$ROOT/frontend":/frontend -w /frontend --user "$(id -u):$(id -g)" -e HOME=/tmp "$IMAGE" \
  npm install --package-lock-only --save-exact --no-audit --no-fund --ignore-scripts
echo "Updated frontend/package-lock.json; review with: git diff"
