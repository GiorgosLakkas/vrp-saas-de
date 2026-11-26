# Sprint 14E — Private release candidate and launch readiness

## Release classification

Sprint 14 completes the planned commercial engineering foundation. This is
not a public production release, a paid subscription launch, or a guarantee
of road-routing performance, security or legal compliance.

The candidate is a private **source-only** archive identified by its full Git
commit SHA. It contains reviewed tracked source, tests, scripts and docs,
not a built container, database, OSRM graph, production configuration,
credentials, customer exports, or generated frontend assets. The builder
reads committed Git blobs, not the working directory, and rejects unexpected
tracked paths, symlinks and submodules. File SHA-256 hashes and modes are
recorded in RELEASE_MANIFEST.json. Archive SHA-256 is published separately.
Reproducible source packaging does not imply reproducible dependency builds:
Python transitive dependencies, npm transitive dependencies, base images and
OSRM remain incompletely pinned. A path allowlist is not secret scanning;
review committed contents and restrict artifact access.

## Release candidate procedure

1. Merge the reviewed PR only after its five existing CI checks pass.
2. Verify the **push to main** on the exact candidate SHA: regression pytest
   and optional CVRP comparison, PostgreSQL storage integration, container
   integration and production HTTPS acceptance. Regression now runs on main.
3. In GitHub Actions, select **RoutePilot private release candidate**, choose
   main, and click Run workflow. No production credentials are required.
4. The workflow checks that the selected SHA is current main and that all
   four required workflows have successful latest push runs on that SHA,
   including all five required jobs. Missing, stale, PR-only, incomplete,
   unsuccessful or still-running checks fail the gate. It does not trigger
   tests itself or deploy anything.
5. Download the private artifact, which contains the source ZIP, per-file
   manifest inside the ZIP, ci-evidence.json, package-summary.json and
   SHA256SUMS. Record the exact revision and CI evidence in the restricted
   operator release record.

Verify the archive against SHA256SUMS after downloading/extracting the outer
GitHub artifact. On macOS:

```bash
shasum -a 256 -c SHA256SUMS
```

On Linux:

```bash
sha256sum -c SHA256SUMS
```

For a local source-only development archive (not an approved candidate):

```bash
python scripts/package_release.py --commit HEAD --output dist/local-source.zip
```

The manual gate is intentionally separate from the five regular CI checks.
The existing regression ZIP also uses the safer committed-source packager,
but a PR archive is not an exact-main approved candidate. No tag, public
GitHub release, image registry publication or production traffic change is
automated. Keep artifacts private; CI retention is 30 days.

## Launch readiness matrix

Record evidence on the actual release revision and target environment. Do
not mark human gates passed simply because CI passes. See SPRINT13E for the
detailed operational acceptance contract.

| Gate | Current status | Required evidence / owner |
|---|---|---|
| Exact-main automated checks and candidate archive | Pending on this change | Five jobs green, manual candidate artifact / engineering |
| Offline performance | Prior synthetic evidence only | Recheck candidate; demo and scale measurements / engineering |
| Actual Upper Bavaria roads | Not run as of sprint review | Run real Bavaria validation workflow on main, inspect reports / engineering |
| Representative workload and sustained capacity | Not verified | Customer-approved synthetic/representative 25–250 stops and load/soak on intended hardware / engineering |
| Production deployment | Not provisioned | Real HTTPS origin/certificate, trusted proxy, private backend network, least-privilege DB access, resource limits / operator |
| Dependency and security review | Open | Pin dependencies/images, audit licenses and vulnerabilities, independent security review / engineering |
| Backup and recovery | Synthetic restore tests only | Encrypted off-site schedule, measured recovery targets, tested separate restore and deletion/credential reconciliation / operator |
| Data protection and provider approval | Open | Reviewed legal notice, privacy information, DPA, retention and deletion obligations, approved geocoding/tiles/navigation and subprocessors / legal/operator |
| Customer onboarding and support | Engineering tools exist | Real support contact, responsible operator, incident escalation, monitored alerts, approved trial agreement / operator |
| Dispatch safety | Open for real customer trial | Verify route-currentness before dispatch, feasibility, unassigned stops, real road times and manual contingency; prior routes may remain visible after failed calculation / engineering and customer |
| Commercial launch | Not approved | Final pricing, fair attempt/refund policy, billing and tax decisions, customer acceptance and explicit launch approval / owner |

No paid infrastructure is necessary to prepare and review the source
candidate. The real Bavaria workflow downloads regional OSM data and builds
the graph; verify GitHub Actions quota, storage and runtime before starting.
It is a synthetic real-road test, not a customer-data workload.

## Private beta acceptance sequence

- Establish a clean target environment using a reviewed deployment design;
  do not copy the fixture TLS setup into production.
- Run readiness and authenticated acceptance on that environment. Verify
  network restrictions, tenant isolation, revocation, queue recovery and
  secure credential delivery.
- Use platform_admin onboarding and a synthetic customer dataset first.
  Keep offline estimates separate from actual road results. Check all
  warnings and unassigned orders, and verify results match the current
  draft before sharing driver manifests.
- Run the operator support, suspension, data export and retention/erasure
  drills on disposable data. Prove restore and receipt reconciliation
  without customer exposure.
- Obtain the responsible owner and pilot customer's explicit approval of
  the actual operating workflow and residual risks. Keep a manual dispatch
  fallback and a clear stop/rollback procedure. No auto-rollback across
  schema migrations is assumed.
- Only then authorize a controlled trial. Public paid service requires
  additional commercial and legal approval. No payment integration is
  included in Sprint 14.

## Evidence and limitations

The exact-main evidence gate is a point-in-time check of GitHub Actions
metadata, not a signature, software bill of materials, security scan or
deployment attestation. Branch protection and access control remain
repository-owner responsibilities. Source ZIP excludes untracked data by
construction; committed secrets still require prevention and scanning.
Local development and test overlays are not a hardened deployment package.

New automated tests cover source hashes, deterministic ZIP output, ignored
working-tree changes, unexpected tracked paths and symlink rejection,
overwrite refusal, and missing/stale/failed release evidence. The actual
manual workflow is not exercised by PR CI; run it after merge and verify
its artifact. No schema, solver, customer data or payment changes.
