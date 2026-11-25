"""Provisioning regression tests without network, Docker or actual map files."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("region", ["oberbayern", "bayern"])
def test_download_renames_the_actual_partial_file(tmp_path, region):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts" / "setup_osrm.sh", scripts)
    shutil.copy(ROOT / "docker-compose.yml", tmp_path)
    tools = tmp_path / "bin"
    tools.mkdir()
    curl = tools / "curl"
    curl.write_text("""#!/usr/bin/env bash
set -eu
while [[ "$#" -gt 0 ]]; do
  if [[ "$1" == "--output" ]]; then
    printf 'synthetic PBF' > "$2"
    exit 0
  fi
  shift
done
exit 1
""")
    curl.chmod(0o755)
    data = tmp_path / "osrm-data"
    data.mkdir()
    old = data / "routepilot.osrm"
    old.write_text("existing graph")
    env = dict(os.environ)
    env.pop("OSRM_DATA_DIR", None)
    env["PATH"] = str(tools) + os.pathsep + env["PATH"]
    subprocess.run(["bash", str(scripts / "setup_osrm.sh"), region, "--download-only"],
                   env=env, check=True, capture_output=True, timeout=10)
    assert (data / "routepilot.osm.pbf").read_text() == "synthetic PBF"
    assert not (data / f"{region}-latest.osm.pbf.part").exists()
    assert old.read_text() == "existing graph"


def test_preprocessing_and_routing_use_same_graph():
    compose = (ROOT / "docker-compose.yml").read_text()
    for command in ("osrm-partition /data/routepilot.osrm",
                    "osrm-customize /data/routepilot.osrm",
                    "osrm-routed --algorithm mld /data/routepilot.osrm"):
        assert command in compose
    assert "bavaria-latest.osrm" not in compose
