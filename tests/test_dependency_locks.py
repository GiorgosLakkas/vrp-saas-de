"""Sprint 22B: static guards for reproducible dependency and image inputs.

These checks read committed files only (no network, no Docker). They make
sure builds keep consuming locked inputs; they do not prove that a locked
version is free of vulnerabilities. See docs/SPRINT22B.md.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
DIGEST = r"@sha256:[a-f0-9]{64}"


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _locked(path):
    """Return {name: version} and assert every requirement is exact and hashed."""
    pins, current = {}, None
    for line in (ROOT / path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+) \\", line)
            assert match, f"{path}: not an exact pin with hashes: {line!r}"
            current = _norm(match.group(1))
            pins[current] = match.group(2)
        elif "--hash=sha256:" in line:
            assert current, f"{path}: hash before requirement"
            pins.setdefault(current + "#hashes", 0)
            pins[current + "#hashes"] += 1
    names = [n for n in pins if not n.endswith("#hashes")]
    for name in names:
        assert pins.get(name + "#hashes", 0) >= 1, f"{path}: {name} has no hash"
    return {n: pins[n] for n in names}


def _direct(path):
    names = set()
    for line in (ROOT / path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.add(_norm(re.match(r"[A-Za-z0-9_.-]+", line).group(0)))
    return names


def test_python_lock_is_exact_hashed_and_covers_direct_requirements():
    locked = _locked("requirements.txt")
    assert _direct("requirements.in") <= set(locked)
    assert "psycopg-binary" in locked  # psycopg[binary] extra stays locked
    for forbidden in ("gurobipy", "cplex", "docplex", "xpress"):
        assert forbidden not in locked


def test_bootstrap_lock_pins_installer_tooling():
    locked = _locked("requirements-bootstrap.txt")
    assert set(locked) == _direct("requirements-bootstrap.in") == {"pip", "setuptools"}
    for line in (ROOT / "requirements-bootstrap.in").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            assert "==" in line, "bootstrap tooling must be pinned deliberately"


def test_dockerfile_uses_digest_pinned_bases_and_locked_installs():
    dockerfile = (ROOT / "Dockerfile").read_text()
    bases = re.findall(r"^FROM (\S+)", dockerfile, re.M)
    assert len(bases) == 2
    assert all(re.search(DIGEST + "$", base) for base in bases), bases
    assert "--require-hashes -r requirements-bootstrap.txt" in dockerfile
    assert "--require-hashes --only-binary :all: -r requirements.txt" in dockerfile
    assert "COPY frontend/package.json frontend/package-lock.json frontend/" in dockerfile


def test_frontend_manifest_and_lock_agree_and_build_uses_npm_ci():
    manifest = json.loads((ROOT / "frontend/package.json").read_text())
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text())
    deps = manifest["dependencies"]
    assert set(deps) == {"maplibre-gl", "tailwindcss"}
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in deps.values()), deps
    assert lock["lockfileVersion"] == 3
    assert lock["packages"][""]["dependencies"] == deps
    for name, version in deps.items():
        assert lock["packages"]["node_modules/" + name]["version"] == version
    for key, entry in lock["packages"].items():
        if key:
            assert entry.get("integrity", "").startswith("sha512-"), key
            assert entry["resolved"].startswith("https://registry.npmjs.org/"), key
    build = (ROOT / "scripts/build_frontend.sh").read_text()
    assert "npm ci " in build and "npm install" not in build


def test_osrm_image_is_digest_pinned_everywhere():
    compose = (ROOT / "docker-compose.yml").read_text()
    defaults = re.findall(r"\$\{OSRM_IMAGE:-([^}]+)\}", compose)
    assert len(defaults) == 2 and len(set(defaults)) == 1
    assert re.fullmatch(r"ghcr\.io/project-osrm/osrm-backend" + DIGEST, defaults[0])
    for workflow in (ROOT / ".github/workflows").glob("*.yml"):
        text = workflow.read_text()
        for value in re.findall(r"OSRM_IMAGE: (\S+)", text):
            assert value == defaults[0], workflow.name
