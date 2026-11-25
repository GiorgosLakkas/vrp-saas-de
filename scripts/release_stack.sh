#!/usr/bin/env bash
# Explicit single-instance upgrade of an existing Compose stack.
# No automatic rollback: database migrations may be forward-only.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
usage() {
  printf '%s\n' 'Usage: bash scripts/release_stack.sh --check' \
    '       bash scripts/release_stack.sh --apply /path/to/recent-verified-backup' \
    'Use the correct Compose project/environment and verify a separate restore first.'
}
case "${1:-}" in
  --check)
    [[ $# -eq 1 ]] || { usage; exit 2; }
    docker compose config --quiet
    printf '%s\n' 'Compose configuration is valid. No services changed.'
    ;;
  --apply)
    [[ $# -eq 2 && -f "$2" && -s "$2" ]] || { usage; exit 2; }
    docker compose config --quiet
    [[ -n "$(docker compose ps -q api)" ]] || { echo 'Existing API container required; use the deployment runbook for first install.' >&2; exit 1; }
    # Build first so a failed build does not interrupt the live API.
    docker compose build api
    # Only recreate API; keep volumes and dependencies intact.
    docker compose up -d --no-deps --wait --wait-timeout 180 api
    docker compose exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/ready',timeout=8).read().decode())"
    printf '%s\n' 'API readiness passed. Verify authenticated smoke tests before customer use.'
    ;;
  *) usage; exit 2 ;;
esac
