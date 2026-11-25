#!/usr/bin/env bash
# RoutePilot DE / OSRM provisioning. Run from anywhere; Docker required.
# Usage: bash scripts/setup_osrm.sh [oberbayern|bayern] [--download-only]
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="${OSRM_DATA_DIR:-${ROOT}/osrm-data}"
REGION="${1:-oberbayern}"
DOWNLOAD_ONLY="${2:-}"
case "${REGION}" in
  oberbayern)
    URL="https://download.geofabrik.de/europe/germany/bayern/oberbayern-latest.osm.pbf" ;;
  bayern)
    URL="https://download.geofabrik.de/europe/germany/bayern-latest.osm.pbf" ;;
  *)
    echo "Usage: $0 [oberbayern|bayern] [--download-only]" >&2
    exit 2 ;;
esac

command -v curl >/dev/null || { echo "curl is required" >&2; exit 1; }
mkdir -p "${DATA_DIR}"
if [[ "${DATA_DIR}" != "${ROOT}/osrm-data" ]]; then
  echo "This compose file requires OSRM_DATA_DIR=${ROOT}/osrm-data" >&2
  exit 2
fi
[[ -f "${ROOT}/docker-compose.yml" ]] || { echo "docker-compose.yml not found" >&2; exit 1; }
grep -Fq './osrm-data:/data' "${ROOT}/docker-compose.yml" || {
  echo "Compose OSRM mount does not match ./osrm-data:/data" >&2
  exit 1
}
cd "${ROOT}"

# Never delete the old preprocessed graph until the new PBF is downloaded.
echo "Downloading ${REGION} from Geofabrik to ${DATA_DIR}"
curl --fail --location --retry 3 --retry-delay 3 --continue-at - \
  --output "${DATA_DIR}/${REGION}-latest.osm.pbf.part" "${URL}"
[[ -s "${DATA_DIR}/${REGION}-latest.osm.pbf.part" ]] || {
  echo "Downloaded extract is empty" >&2; exit 1;
}
mv -f "${DATA_DIR}/${REGION}-latest.osm.pbf.part" "${DATA_DIR}/routepilot.osm.pbf"

if [[ "${DOWNLOAD_ONLY}" == "--download-only" ]]; then
  echo "Download complete. Skipping Docker preprocessing."
  exit 0
fi
command -v docker >/dev/null || { echo "Docker is required for preprocessing" >&2; exit 1; }
docker compose version >/dev/null
echo "Extracting and preprocessing OSRM graph (requires significant RAM/disk)..."
find "${DATA_DIR}" -maxdepth 1 -type f \( -name "routepilot.osrm" -o -name "routepilot.osrm.*" \) -delete
docker compose --profile preprocess run --rm osrm-prepare
[[ -s "${DATA_DIR}/routepilot.osrm" ]] || {
  echo "Preprocessing failed: no routepilot.osrm graph" >&2
  exit 1
}
echo "Graph prepared successfully."
echo "Start routing + API with:"
echo "  OSRM_BASE_URL=http://osrm:5000 docker compose --profile routing up -d --build"
echo "Check: curl http://localhost:8000/health"
