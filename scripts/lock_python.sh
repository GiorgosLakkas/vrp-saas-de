#!/usr/bin/env bash
# Sprint 22B: deliberately re-resolve the hashed Python locks inside the
# digest-pinned Python base image from the Dockerfile (Linux, CPython 3.11).
#
# Usage (from any directory, Docker required):
#   bash scripts/lock_python.sh                          # re-lock, keep every existing pin
#   bash scripts/lock_python.sh --upgrade-package numpy  # deliberate targeted update
#
# Existing pins in requirements.txt are kept unless an upgrade is requested.
# Review the git diff, dependency evidence and CI before committing the result.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="$(sed -n 's/^FROM \(python:[^ ]*@sha256:[a-f0-9]\{64\}\).*$/\1/p' "$ROOT/Dockerfile")"
[[ -n "$IMAGE" ]] || { echo "Dockerfile Python base image is not digest-pinned" >&2; exit 1; }
# pip-tools is a lock-generation tool only; it is never installed in the image.
docker run --rm -v "$ROOT":/src -w /src --user "$(id -u):$(id -g)" -e HOME=/tmp "$IMAGE" sh -ec '
  python -m venv /tmp/lock-tools
  /tmp/lock-tools/bin/pip install -q --disable-pip-version-check pip==26.3.1 pip-tools==7.7.0
  compile="/tmp/lock-tools/bin/pip-compile -q --generate-hashes --allow-unsafe --no-emit-index-url"
  $compile --strip-extras -o requirements.txt requirements.in "$@"
  # Installer tooling: exact pins in requirements-bootstrap.in, hashed here.
  $compile -o requirements-bootstrap.txt requirements-bootstrap.in
' sh "$@"
echo "Updated requirements.txt and requirements-bootstrap.txt; review with: git diff"
