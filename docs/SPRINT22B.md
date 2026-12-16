# Sprint 22B — Reproducible dependency and image builds

**Engineering change only. Locks make builds repeatable; they are not a
security or licence approval.** No solver, schema, API or UI behaviour changes.

## 1. Evidence gathered before pinning

The existing manual `RoutePilot dependency evidence` workflow was run on main
at `49c5a1682afb65a308b9cdc29b2f491842b04953` (Sprint 22A merged), run
49819667055 on 16 December 2026. The image build, `pip check` and OSRM steps
passed; both audit steps failed with real findings (below). The run's artifact
could not be downloaded from the engineering sandbox, so every step was
reproduced locally against the same base-image digests that the CI log shows
(`docker build --pull` resolved exactly the digests pinned below) and the same
pip-audit version (2.10.1). The locally resolved Python set was identical to the
CI log's `Successfully installed` line.

### Python (`pip-audit --no-deps`, exact installed versions)

"15 known vulnerabilities in 2 packages" are duplicate PYSEC/GHSA aliases of
**8 distinct advisories, all in installer tooling shipped by the
`python:3.11-slim` base image**, not in application dependencies:

| Package (base image) | Advisories | Fixed in |
|---|---|---|
| pip 24.0 | CVE-2025-8869, CVE-2026-1703, CVE-2026-3219, CVE-2026-6357, CVE-2026-8643, CVE-2026-13346 | 25.3 … 26.2 |
| setuptools 79.0.1 | CVE-2026-59890, GHSA-xmj3-9gf7-h52w (Windows only) | 83.0.0 / 84.1.0 |

pip and setuptools are not used by the running service, but they remain inside
the image and are used by the evidence workflow (`pip freeze/inspect/check`).
**Remediation (deliberate, finding-driven, not a general upgrade):** the image
now installs `pip==26.3.1` and `setuptools==84.2.1` from a hash-locked
`requirements-bootstrap.txt` before any application package. After the change
the same audit reports **no known vulnerabilities** for the image's complete
`pip freeze --all` set. Application dependency versions were not changed.

No finding is suppressed. "No known vulnerabilities" only means none were
matched in the PyPI advisory data on that date; it does not establish safety.

### Frontend (`npm audit --package-lock-only`, build lock)

One **critical** advisory: `maplibre-gl` GHSA-jrc7-96c5-q579, "XSS Sanitizer
Bypass in DOM.sanitize()", reported for all versions `<5.24.1`. The only fix
is a semver-major upgrade.

Exposure assessment of the old version (an interpretation, not a proof): the
4.7.1 source and dist contain no `sanitize` function, so the specific bypass
appears to be in code 4.7.1 does not ship. In 4.7.1, `Popup.setHTML()` assigns
`innerHTML` directly, so the dashboard's only popup call relied on the app's own
`esc()` escaping of stop IDs, vehicle IDs and depot address.

**Remediation (approved by the product owner for this sprint):** upgraded
`maplibre-gl` 4.7.1 → **5.24.1**, the first patched release in the 5.x line
(not 6.x, to keep the jump to one major version). Only the maplibre-gl
dependency subtree changed in the lock (112 → 99 packages; tailwindcss tree
untouched); `npm audit` on the new lock reports **0 vulnerabilities**. The
dashboard's CDN fallback URL and the server-side `/assets/` rewrite in
`app/main.py` were updated to the same version. No dashboard JavaScript needed
changes: it uses only `Map`, `NavigationControl`, `Marker`, `Popup.setHTML`,
`LngLatBounds`, `fitBounds`, `flyTo`, `getStyle`, `isStyleLoaded`,
`addSource/addLayer` and `removeLayer/removeSource`.

Browser verification of the upgrade (Chrome 158 headless with Playwright,
locally built image, required-auth mode serving the self-hosted assets, all
non-local requests blocked as in CI): sign-in, `maplibregl.getVersion()` =
5.24.1, the style loads, CSV import shows depot + 4 stop markers, optimisation
draws the route line layer and fits bounds, re-optimisation removes and
re-adds route layers/sources cleanly, the popup for a stop whose ID is
`<img src=x onerror=...>` renders it as escaped text (no element, handler not
executed), language switch works; **no page errors and no CSP violations**. The
only console errors were the deliberately blocked OpenStreetMap tile requests.
CI's Chromium browser smoke (container-integration and production-acceptance)
runs the full dispatcher and driver workflows against the new build.

### Licences (declared package metadata only, not legal review)

- Python runtime set: MIT, BSD-2/3-Clause, Apache-2.0, PSF-2.0, MPL-2.0
  (`certifi`), numpy's mixed permissive set, LLVM exception (`llvmlite`), and
  **LGPL-3.0-only for `psycopg` / `psycopg-binary`** (used unmodified as a
  library; still requires the legal review gate).
- Frontend build tree after the upgrade (99 packages): MIT 72, ISC 16,
  BSD-3-Clause 5, BSD-2-Clause 3, Apache-2.0 2, MIT OR Apache-2.0 1
  (`@maplibre/mlt`). Before the upgrade (112): the same families plus
  BlueOak-1.0.0 (`isexe`, build tool only, no longer present).
  Only `maplibre-gl` (BSD-3-Clause) and generated Tailwind CSS (MIT) are shipped.
- Native libraries bundled inside wheels (OpenBLAS in numpy, LLVM in llvmlite,
  libpq/OpenSSL in psycopg-binary) and Debian packages in the base images are
  **not** covered by this metadata or by pip-audit/npm audit. They need a
  separate image/OS scan and licence inventory.

## 2. What is now locked

| Input | Before | After |
|---|---|---|
| Python app deps | `requirements.txt` minimum ranges | `requirements.in` (the same ranges, renamed) → `requirements.txt`, pip-compile output: 29 exact pins with sha256 hashes for every published file (Linux and macOS) |
| Installer tooling | whatever the base image had (pip 24.0, setuptools 79.0.1) | `requirements-bootstrap.in` → hashed `requirements-bootstrap.txt` (pip 26.3.1, setuptools 84.2.1) |
| Frontend | temporary `package.json`, lock resolved at every build; maplibre-gl 4.7.1 | committed `frontend/package.json` (exact versions) + `frontend/package-lock.json` (v3, sha512 integrity, registry.npmjs.org only); build uses `npm ci`; maplibre-gl 5.24.1, tailwindcss 3.4.17 unchanged |
| Node base | `node:22-slim` | `node:22-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070` |
| Python base | `python:3.11-slim` | `python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34` |
| OSRM default | `osrm-backend:latest` | `ghcr.io/project-osrm/osrm-backend@sha256:e1929ae2818226284d7ef007329098a30851c11528ab3712bc9c8d68da78278b` |

Locked Python versions are exactly what CI installed from the old ranges on
16 December 2026, e.g. numpy 2.4.6, numba 0.68.1, llvmlite 0.50.0, highspy
1.16.1, fastapi 0.168.1, starlette 1.10.0, pydantic 2.14.4, httpx 0.29.0,
uvicorn 0.58.0, psycopg 3.3.10, pytest 9.2.0. Nothing was upgraded except the
two installer packages above. The frontend lock was first committed with the
unchanged 4.7.1 tree (assets byte-identical to the previous build), then
maplibre-gl alone was upgraded to 5.24.1 (section 1). `tailwind.css` is still
byte-identical (sha256 `55e5139d…`); the new `maplibre-gl.js` / `.css` are
sha256 `a9c9e2aa…` / `ab1e70d5…`.

All digests are multi-architecture OCI index digests (amd64 and arm64), so the
same pin works on the Huawei (amd64), GitHub runners and Apple Silicon Docker.

**OSRM digest verification.** `e1929ae2…` was recorded by Sprint 20B/21A/21B.
On 16 December 2026 the ghcr.io registry API reported it as the OCI index digest
currently behind `:latest`, containing linux/amd64 and linux/arm64 manifests,
and the CI evidence run pulled the same image. The existing Upper Bavaria graph
on the Huawei was produced with this image, so the pin does not change routing
behaviour. OSRM graph files depend on the OSRM version: when this pin is changed
later, preprocess the graph again with the new image in a separate directory
before switching (`scripts/setup_osrm.sh` replaces graph files in place).
`OSRM_IMAGE` still overrides the default; any override should itself be a digest.

## 3. How builds use the locks

- `Dockerfile`: digest-pinned `FROM` lines; `pip install --require-hashes`
  for the bootstrap lock, then `--require-hashes --only-binary :all:` for the
  app lock (no source builds, no unpinned transitive packages).
- `scripts/build_frontend.sh`: copies the committed manifest and lock and runs
  `npm ci`, which fails rather than re-resolving if they disagree. The lock is
  still copied into the image as frontend evidence.
- `pip install -r requirements.txt` (README, MacBook setup, CI workflows) now
  installs the exact hashed set automatically, because pip enters hash-checking
  mode when a requirements file contains hashes. Existing commands keep working.
- `docker-compose.yml` and the container-integration, production-acceptance and
  real-Bavaria workflows use the OSRM digest.
- `dependency-evidence.yml` now also records the `FROM` lines and lock files,
  fails if the built image's `pip freeze --all` differs from the locks (other
  than `wheel`, which comes from the pinned base image) or if the frontend build
  lock differs from `frontend/package-lock.json`, records the pinned OSRM
  digest, and records the current upstream `:latest` digest for drift
  visibility only.
- `tests/test_dependency_locks.py` (no network) fails if a requirement loses
  its exact pin or hash, a direct requirement is missing from the lock, a base
  image or OSRM default loses its digest, a workflow uses a different OSRM image,
  or the frontend build stops using `npm ci`.
- `scripts/package_release.py` allows the new tracked lock files.

## 4. Deliberate update process

Dependencies change only through a reviewed pull request:

1. Python: edit ranges in `requirements.in` if needed, then on the MacBook
   (Docker Desktop running), from the repository root:
   `bash scripts/lock_python.sh` keeps all existing pins;
   `bash scripts/lock_python.sh --upgrade-package NAME` updates one package;
   `bash scripts/lock_python.sh --upgrade` re-resolves everything (rarely).
   The script runs pip-tools 7.7.0 inside the pinned Python base image so the
   lock matches Linux/CPython 3.11. Installer tooling is changed by editing the
   exact pins in `requirements-bootstrap.in` and re-running the script.
2. Frontend: change the exact version in `frontend/package.json`, then
   `bash scripts/lock_frontend.sh` (resolves the lock only, no install scripts).
3. Base images: resolve the new tag's index digest (for example
   `docker buildx imagetools inspect python:3.11-slim`), replace the digest in
   the `FROM` line, and review the release notes.
4. OSRM: verify the new digest, preprocess a graph with it separately, then
   change the Compose default and the three workflow values together.
5. Review `git diff`, run `python -m pytest -q`, open the PR, let all required CI
   pass, then run the dependency-evidence workflow on main after merge and read
   its audit output. Do not suppress or ignore new findings to get green.

## 5. Remaining limitations

- maplibre-gl 5.24.1 is one major version behind the current 6.x line; it is
  patched for the reported advisory, but 5.x maintenance lifetime should be
  watched. Map tiles are not loaded in automated tests (network blocked), so
  tile rendering itself is verified only manually.
- Base-image OS packages (Debian) are pinned by digest but not scanned for
  CVEs; pinning also freezes their security updates. Digests must be refreshed
  deliberately (suggested: monthly or on a relevant advisory).
- pytest and pytest-asyncio are still runtime requirements and therefore ship
  in the production image; separating test dependencies is future work.
- `wheel` is not locked (base-image provided). pip-tools in `lock_python.sh` is
  version-pinned but not hash-pinned; it only generates files that are reviewed.
- Test-only images (`postgres:16`, `nginx:1.28-alpine`) and ad-hoc CI tool
  installs (playwright, httpx, pip-audit, benchmark extras in
  `requirements-benchmark-optional.txt`) are not covered by these locks.
- GitHub Actions are pinned by major tag (`@v4`, `@v5`), not by commit SHA.
- Byte-for-byte identical images are not claimed: timestamps and layer
  metadata still vary; the dependency inputs are what is reproducible.
- The dependency-evidence workflow is manual and runs only on main; it must be
  run after this PR merges to produce official post-change evidence.
- The full local test run in the pinned Python 3.11 image (hash-mode install)
  gave 526 passed, 57 skipped; the 7 `test_release_candidate.py` errors there
  were caused by `git` being absent from the slim image, and those tests pass
  on a host with git. PostgreSQL contract tests are covered by CI.
