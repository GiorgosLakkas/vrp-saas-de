# Sprint 19F — Integrated private pilot readiness assessment

Sprint 19 closes the planned engineering preparation increment, not a launch.
The new local CLI checks the consistency of existing evidence and records
which human reviews remain outstanding. It does not provision infrastructure,
run benchmarks, authenticate to GitHub, contact customers or approve launch.

## Use after merge

Choose a single exact-main release revision and intended pilot HTTPS origin.
Collect the exact-main CI artifact from Sprint 14E, the actual regional
hardware campaign from Sprint 19C on the same revision, and the external
HTTPS preflight from Sprint 19E. Store everything privately under reports/
or another restricted directory outside Git. The laptop campaign is only
regional screening; the production target still needs its own sizing and
soak evidence. Do not use CI fixture reports in place of hardware results.

    mkdir -p reports/pilot
    python -m scripts.pilot_readiness --revision "$(git rev-parse HEAD)" \
      --origin https://pilot.example.com \
      --ci reports/pilot/ci-evidence.json \
      --hardware reports/pilot/campaign.json \
      --preflight reports/pilot/preflight.json \
      --write-review-template reports/pilot/review.json

Replace the example origin and paths with the actual authorized target and
files. Missing input files are reported as missing; the CLI exits 1 while
blocked. The template is created exclusively (never overwritten). Generate
it only when ready to review the current evidence; if any input changes,
generate a new template with a new filename.

The report requires exact CI revision/repository and all five required jobs,
a passed Upper Bavaria hardware campaign with matching revision, stages,
graph hash and OSRM digest, and a passed external screening with all ten
checks for the exact intended origin. It prints only statuses and hashes,
not report contents or private review references. Local JSON files are not
signed evidence. Independently verify the original workflow/artifacts,
graph, timestamps, deployed revision and target identity. The HTTPS tool
does not identify the deployed revision or prove geographical coverage.

The owner/relevant reviewer must actually perform and document the eight
review areas in the template. Change a gate from pending to reviewed only
after review and record a short private evidence reference (not secrets,
customer information or personal details). The review is bound to the exact
input file hashes, release revision and origin. Run again with the same
inputs and --review reports/pilot/review.json, omitting the template flag.

A result of ready_for_owner_decision means the local records are consistent
and review references exist, not that the reviews are genuine or sufficient.
Every report sets launch_approved to false. The actual owner decision and
customer agreement are separate. No release timestamp freshness is enforced
automatically; the operator must reject stale or superseded evidence.
No real hardware, external target, legal, recovery or customer acceptance
has been performed by this sprint.

## Next milestone: operational pilot, not feature expansion

1. Run the disposable MateBook D14 hardware campaign (19C); record actual
   CPU/RAM/disk, graph preparation, 25–250 stop latency and recovery.
2. Run the regional negative snap test (19D). Use the laptop for development
   and synthetic acceptance unless its operating environment is separately
   approved for customer data.
3. Select and review a dedicated pilot target, then perform external
   screening (19E), authenticated dispatcher/driver device acceptance,
   restore drill, dependency/privacy review and support/contingency setup.
4. Seek one supervised free pilot in the verified service area; review
   customer-approved representative inputs and manual dispatch fallback.
   No customer data or live dispatch until the applicable gates are met.
5. Freeze nonessential feature work until measured issues or pilot feedback
   justify it. Billing, nationwide rollout and broader automation are not
   prerequisites for a bounded free trial.

No application runtime, solver, database schema or paid dependencies changed.
The local CLI is covered by synthetic tests; CI remains required.

    python -m pytest -q tests/test_pilot_readiness.py
