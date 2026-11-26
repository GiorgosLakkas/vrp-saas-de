# HANDOFF: VRP SaaS engine, commercial-constraints round (COMPLETE)

Read CLAUDE.md first: its architectural rules are binding (HiGHS/numba only, asymmetric
matrices read from distance_matrix/duration_matrix, no Euclidean distance in the solver,
module boundaries, only engine.py orchestrates Phase 1 <-> Phase 2).

## Status
- Previous round (delivered, 116 tests green): numba neighborhood scans, Phase 2 HiGHS repair,
  OSRM client, FastAPI endpoint.
- THIS round (now complete): shift duration + ArbZG breaks in the objective and scans,
  shift/TW-safe Phase 2, fixed fleet with heterogeneous per-vehicle capacities, API changes,
  new tests.
- Full suite: **174 passed, 0 failed** (`python -m pytest tests/ -q`), run repeatedly with
  no flakiness observed. Breakdown: test_phase1 (18), test_local_search_numba (21),
  test_mip_repair (26), test_osrm (21), test_api (37), test_commercial_constraints (51).

## The 3 previously-failing tests: resolved
All three were **test bugs, not solver bugs** -- confirmed by directly inspecting
`state.routes` / `total_time_window_violation` / `true_capacity_excess()` after each repair,
not just by re-reading the assertions:

1. `test_repair_uses_each_slots_real_capacity` -- test arithmetic bug, as suspected. Five
   26-unit customers (130 total) in slot 1 can only move in 26-unit chunks: moving one leaves
   4 units of excess on slot 1, moving two overloads slot 0 by 2 (52 units into a 50-unit gap).
   `excess_after == 2.0` was genuinely the minimum achievable, not a bug. Fixed by sizing one
   customer at exactly 30 units (matching slot 0's spare capacity) so a single move zeroes
   both slots.
2. `test_repair_steers_the_overload_to_the_route_with_shift_slack` -- over-strict assertion, as
   suspected. The MIP's objective also rewards extra, fully-safe, distance-profitable moves
   (documented as by-design below), so the move list is `[2, 2, 0]`, not `[2]`. Also,
   `canonicalize_routes()` re-sorts by load after the repair, so B is not guaranteed to stay
   at index 1. Fixed by asserting on route *content* (find the route containing customer 5,
   assert it's untouched) instead of the exact move list or a fixed index.
3. `test_repair_puts_a_customer_after_a_tight_window_not_before_it` -- turned out to be the
   same mechanism as #2, not a new bug. The MIP additionally relocates customer 5 itself to
   the front of the other route; its own arrival time is unaffected (dist[0,5] and dist[5,i]
   were never cheapened, only dist[0,i] and dist[i,5] for i in 1..4 were), so this is a safe,
   purely cost-driven reshuffle, not a window violation -- confirmed by printing
   `state.total_time_window_violation` (0.0 in every observed run) and independently verifying
   the safety filter is applied to customer 5's own candidate insertions the same as everyone
   else's. Fixed by asserting the real invariant (customer 5 is first in whichever route holds
   it, and the window violation is zero) instead of a fixed route index/position.

All three fixes are in `tests/test_commercial_constraints.py`, each with a `DIAGNOSIS` / `NOTE`
docstring paragraph explaining what was wrong and why.

## Mutation testing of the new tests (tests/test_commercial_constraints.py)
Done in a throwaway sandbox copy, one bug at a time, numba cache cleared between runs, each
mutation reverted before the next:

| # | Injected bug | Caught? |
|---|---|---|
| 1 | Disable the linearised duration guard in the HiGHS model (`guarded = False`) | **Yes** -- `test_duration_guard_stops_two_individually_safe_moves_adding_up` fails (the separate rollback safety-net fires, so `res.applied` is False, which the test checks) |
| 2 | Disable the per-candidate unsafe-insertion filter in `precompute_cost_benefit` | **Yes** -- 2 tests fail (`test_unsafe_insertions_are_filtered_out_of_the_cost_benefit_table`, `test_repair_puts_a_customer_after_a_tight_window_not_before_it`) |
| 3 | Drop idle waiting from `_route_duration_and_tw_violation_njit` | **Yes** -- 5 tests fail |
| 4 | Ignore `enforce_arbzg_breaks` in `_shift_seconds` | **Yes** -- 11 tests fail |
| 5 | Collapse `true_capacities()` to a single scalar | **Yes** -- 5 tests fail |
| 6 | Make `canonicalize_routes()` a no-op | **Weak but real**: caught by exactly 1 test (`test_canonicalize_puts_the_heavy_route_on_the_big_van`), a direct, fully deterministic unit test of the method itself. The 5-seed mixed-fleet integration test does *not* catch it -- construction's own matchability rule happens to already produce the right big-load/big-van pairing for those seeds, with or without canonicalize running, so even after adding an explicit big-van/heavy-load ordering assertion to that integration test (kept, since it documents a real invariant), it still passes under this mutation. Honest conclusion: this is a correctness-adjacent optimization, not a hard constraint, and is already reliably (deterministically, not seed-dependent) guarded by the one direct unit test. I did not find an integration-level way to make it seed-independent, and did not want to hardcode a brittle seed search into the test. |

## What changed in this round's cleanup pass
- Fixed the 3 failing tests (see above), full suite green: 174/174.
- Strengthened `test_mixed_fleet_routes_every_order_feasibly_across_the_four_vans` with a
  heavy-load/big-van ordering assertion (doesn't change its pass/fail under mutation 6, but
  documents the canonicalize contract at the integration level too).
- Removed the unused `NO_SHIFT_LIMIT_S` import from `local_search.py` (as requested), and also
  found and removed one more pre-existing unused import (`math` in `mip_repair.py`, via
  `pyflakes`) while in the area. `pyflakes app/` is now clean.
- Added `pydantic` to `requirements.txt` -- it's imported directly in `app/api/routes.py`
  (`from pydantic import BaseModel, Field, model_validator`) but was only present
  transitively via FastAPI; now pinned explicitly (`>=2.6`, matching the installed 2.14.3).
- Updated `CLAUDE.md`: new "German ArbZG break rule" and "Fixed fleet & heterogeneous
  capacities" subsections under Commercial Constraints; a new bulleted block under "Phase 1 /
  Phase 2 conventions" documenting the three-layer duration/TW safety net (precompute filter,
  linearised guard, rollback) and the by-design distance-profitable extra moves; rewrote the
  stale "API layer" bullet (mixed fleets are no longer always planned for the smallest
  vehicle); added the OSRM mock-only-tested caveat where OSRM is discussed; added `pydantic`
  to the tech-stack line.

## Measured numbers (this machine, this run -- not estimates)
- Full suite, cold (fresh numba cache, `__pycache__` removed first): **15.05s** (`174 passed`,
  pytest-reported), ~15.7s wall including interpreter startup.
- Full suite, warm (second run, same process-per-invocation overhead): **7.99s**
  (pytest-reported), ~8.6s wall.
- Per file, warm (separate `pytest <file>` invocations after the cache above was built):

  | File | Tests | pytest-reported time |
  |---|---|---|
  | test_phase1.py | 18 | **0.47s** (goal: < 1 s -- met) |
  | test_local_search_numba.py | 21 | 1.16s |
  | test_mip_repair.py | 26 | 2.88s |
  | test_osrm.py | 21 | 0.14s |
  | test_api.py | 37 | 4.42s |
  | test_commercial_constraints.py | 51 | 1.09s |

  (Per-file wall time is higher than the pytest-reported number by ~0.3-0.7s of fixed
  interpreter/import startup overhead per invocation; the pytest-reported numbers above are
  the comparable ones across files and against the previous round's 0.45s figure.)
- `test_commercial_constraints.py` run 3x in isolation to check for HiGHS-time-limit flakiness:
  51 passed each time, 1.26-1.44s pytest-reported -- no flakiness observed in this many runs,
  but a MIP with a wall-clock time limit is not deterministic in principle, so this is not a
  proof of determinism, only an absence of observed flakiness so far.

## Historical limitations at the end of the commercial-constraints round

See Sprint 9A/9B at the end of this file for superseding changes.
- Departure fixed at t=0: windows are relative to shift start, no optimal-departure shifting.
- The ArbZG break lengthens the shift only; it does not delay stop arrival times / time windows.
- One shift limit for all routes (min over vehicles).
- Overflow case (demand > fleet capacity) keeps the old "plan for the smallest van, UNASSIGNED
  extras" fallback rather than any partial heterogeneous packing.
- Distance-profitable extra relocations in Phase 2 are by design (the objective rewards them);
  this includes relocating a tightly-windowed customer itself when its own arrival time is
  unaffected by which route it's attached to.
- OSRM was only ever tested against a mocked `httpx` transport (`test_osrm.py`), never a live
  OSRM server.
- The canonicalize_routes() no-op mutation above is reliably caught by only one direct unit
  test; it is not independently re-verified by randomized integration tests at the seeds
  currently used.

## Step 6 — Bilingual dispatcher dashboard

From the repository root:

```bash
python -m pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000/` to load the German-first dispatcher dashboard. Switch DE / EN in the navigation. Click **Münchner Demo-Datensatz laden (60 Stopps)**, then **Routen optimieren**. The example uses 60 orders, four heterogeneous vans, and deterministic Munich coordinates. CSV import accepts comma- and semicolon-separated headers `id,lat,lon,demand,service_seconds,earliest_seconds,latest_seconds`. Exports use UTF-8 BOM for Excel.

The dashboard loads Tailwind and MapLibre from public CDNs and Carto/OpenStreetMap tiles (internet required for these front-end assets). Stop-to-stop straight polylines visualize optimized sequence; they are **not** road-following navigation geometry. Estimated monthly ROI assumes 22 days, €0.45/km and €32/h with driving-time savings approximated from 35 km/h; it is an indicative estimate, not audited savings. ArbZG break duration contributes to the total shift time but is not inserted into per-stop arrival/departure times by the current engine.

`GET /api/v1/demo-scenario` returns a valid optimization input payload. `POST /api/v1/optimize` now includes per-route `stops_detail` and driving/service/wait/break totals, plus `matrix_source`. Existing response fields remain unchanged.

For local German road matrices, start a compatible OSRM service with Germany map data at `http://localhost:5000` and set:

```bash
export OSRM_BASE_URL=http://localhost:5000
uvicorn app.main:app --reload
```

Unset `OSRM_BASE_URL` for deterministic fallback distance estimates. The endpoint works offline in that mode, but a production service should provision its own OSRM road graph. Run tests with `pytest -v`.

## Step 6 UI refinement — 2026-11-15

- `app/static/index.html` keeps a **white canvas** across desktop and mobile, with smaller, more consistent cards and clearer dispatching sections. The page still uses zero-build vanilla JS and MapLibre; backend/API and solver modules are unchanged.
- Language selection is now two explicit `DE` and `EN` controls with `aria-pressed`. German is the default unless the user previously selected English. A supported preference is saved under `localStorage.routepilot_language` when browser storage is available.
- The initial interface, form hints, placeholders, tooltips, error messages, CSV labels, dynamic KPI values, route tables, map popups, and map fallback message are localized. Switching languages re-renders live route details.
- Added `tests/test_dashboard_language.py` for dependency-light markup/i18n regression checks. For manual verification, open the dashboard, press `EN`, load the demo, optimize, press `DE`, then confirm table headings and warnings change language without a reload. Check the same workflow on mobile widths.
- The map depends on external MapLibre/CDN and CARTO tiles. When MapLibre cannot load, an explicit localizable fallback message is displayed; the order, fleet, and CSV tools remain operational.


## Step 6 MVP deployment (November 2026)

Start locally:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -v
uvicorn app.main:app --reload
```

Open http://localhost:8000. The demo data and location-coordinate CSV
uploads work offline using an estimated asymmetric matrix. Real street matrices
and route polylines require an OSRM server. Configure `OSRM_BASE_URL` to the
OSRM service URL and `PHOTON_BASE_URL` to a commercial-use-capable geocoder,
as needed. Address CSV rows use `id,address,postal_code,city,country,demand`;
coordinate CSV rows use `id,lat,lon,demand`. Use the downloadable sample CSV
for both formats. Geocoding results are cached in `data/geocode_cache.json`,
which contains customer locations and MUST NOT be committed.

Docker API (offline mode):

```bash
docker compose up --build api
```

Bavarian road routing requires downloading an OSRM extract and preprocessing
it (which takes disk space and memory) before enabling the optional profile:

```bash
bash scripts/setup_osrm.sh oberbayern  # fast local test
# or: bash scripts/setup_osrm.sh bayern # complete Bavaria
OSRM_BASE_URL=http://osrm:5000 docker compose --profile routing up -d --build
curl http://localhost:8000/health
```

The API uses `OSRM_BASE_URL=http://osrm:5000` only when routing is enabled.
For external deployments configure `CORS_ALLOWED_ORIGINS` as a comma-separated
list of trusted frontend origins (default is no cross-origin access). The app
sets baseline response security headers. Frontend CDN assets should be
self-hosted before tightening CSP for production.

API limits: 250 orders, 30 vehicles per optimize request. Geocoding endpoint
also limits requests to 250 orders. Evaluate manual route edits with
`POST /api/v1/evaluate-routes`; edited routes recalculate vehicle load,
asymmetric driving time, waiting, breaks, and feasibility on server matrices.
All public Photon / OSM endpoints are subject to provider usage and
commercial licensing policies; deploy dedicated services for production.

**Operations caveat:** the current ArbZG model adds the mandatory total break
to shift duration, but does NOT insert it into stop arrival timestamps.
Thus time windows after a driver break can be optimistic. Do not market this
as certified legal compliance until the schedule model is expanded and tested.

**Privacy caveat:** order coordinates and geocoded addresses are customer
data. Apply authentication, retention controls, and data-protection reviews
before exposing the API publicly. The MVP deployment is intended for trusted
environments, not unrestricted Internet access.


## Sprint 8 beta — profiles, navigation, OSRM and legal notes (November 2026)

### Database, schema and privacy
- Python stdlib `sqlite3` stores profiles in `data/routepilot.db` by default;
  use `DATABASE_PATH=/tmp/test-routepilot.db` for isolation or an alternate
  volume. Docker uses the named `routepilot_data` volume mounted at
  `/opt/routepilot/data`, which remains writable by the unprivileged app user.
- `GET /api/v1/profiles`, `POST /api/v1/profiles`, and
  `DELETE /api/v1/profiles/{profile_id}` save named depots, vans and solver
  configuration. Uploaded orders are NOT included in a saved fleet profile.
- `GET /api/v1/runs` and `GET /api/v1/runs/{run_id}` provide up to the
  latest **25 successful optimizations**, including the original request,
  response and route geometry. `POST /api/v1/evaluate-routes` does not create
  a new history entry. The database currently has NO tenant or user isolation:
  it is intended solely for a single trusted installation behind access control.
- `data/routepilot.db*` and `osrm-data/` are gitignored. Back up and protect
  the Docker volume, restrict network/API access, and add authentication,
  authorization, per-tenant scoping, retention/deletion tooling and GDPR
  processes before hosting multiple customer organizations.
- Geocoding sends addresses to Photon unless a controlled alternative is
  configured. Map tiles are fetched from OpenStreetMap. Google Maps receives
  driver stop coordinates **when a navigation link is opened**. Do NOT claim
  EU-only data processing until providers and hosting region are verified.

### Driver navigation
- Optimized and manually evaluated routes include `navigation_urls`.
- Google Maps URLs are split into consecutive legs retaining stop order and
  ending at the depot; default **3 waypoints per leg** for mobile browser
  compatibility. Desktop-only links can use 9. Drivers must open legs
  sequentially; Google Maps may offer different roads than OSRM.
- The manifest, CSV export and printable driver sheets include navigation
  links. Check links manually on real iOS and Android devices before release.

### OSRM provisioning
- `bash scripts/setup_osrm.sh oberbayern`: downloads Geofabrik Oberbayern
  and runs `osrm-extract`, `osrm-partition`, and `osrm-customize`
  via the optional Compose preprocessing service. Run with `bayern` to
  process the full Bavarian graph. Both use `./osrm-data:/data`.
- Requires Docker, enough available RAM and disk and Internet access.
  OSRM extract data belongs in `osrm-data/`, not version control.
- Set `OSRM_BASE_URL=http://osrm:5000` on the API container to enable
  roads; without it, the engine falls back to estimated matrices.
  `GET /health` probes OSRM with a 300ms timeout, returns
  `osrm_connected` plus `osrm_url`, and never blocks the API health
  endpoint indefinitely. The navbar refreshes status every 30 seconds.
- For Germany-wide routing, supply a country-wide OSM extract and ample
  capacity. Only Oberbayern / Bavaria are scripted at present.

### Legal / billing status
- The DE/EN Impressum, GDPR and prices panels are **draft placeholders**:
  replace company name, address, VAT ID, contacts, hosting facts, privacy
  statements and processor agreements before production. Pricing is proposed
  Starter €79/month (up to 5 vans) and Pro €179/month (up to 15 vans), with
  no billing integration. Configure the beta email meta tag to enable the
  early-access mailto action.
- Existing ArbZG limitation remains: breaks increase shift totals but do
  not delay subsequent stop arrival timestamps, so stop ETAs need further
  work for legally reliable driver schedules.

### Regression / package
```bash
pytest -v
bash -n scripts/setup_osrm.sh
```
CI packages a `vrp-scaffold-beta.zip` artifact on passing tests.

## Sprint 9 — advanced optimization (first increment, November 2026)

Feature branch: `feature/sprint9-advanced-optimization`.

- Fixed fleets now carry per-vehicle shift limits paired with capacities.
  State scoring, Numba move deltas, HiGHS insertion filters / duration rows,
  warm starts and rollback checks use the vehicle's own limit.
- Mixed-shift construction uses deterministic bipartite matching of intact
  routes to compatible vehicles; unmatched routes use best-effort placement.
  Local search keeps vehicle identities fixed instead of sorting by load.
  The engine does not discard smaller vehicles when shift limits differ.
- Uniform-shift and flexible-fleet behavior remain backward compatible.
- Added tests for paired sorting/copy, construction, MIP filtering, invalid
  input, a longer-shift smaller vehicle through the API, and randomized
  asymmetric Numba versus brute-force equivalence.
- This is a review candidate; regression results must be verified in CI.
  Historical test counts above are not Sprint 9 results.
- Remaining: break-aware arrival propagation, departure optimization, partial
  heterogeneous overflow allocation, live OSRM validation. Construction and
  solver are heuristic, so feasibility is not guaranteed even when a feasible
  solution exists. Overflow still uses the shortest shift; breaks still only
  extend total shift duration.


## Sprint 9B — shared break-aware timeline (review candidate)

- Base: Sprint 9A merge `42ac77d26d21f52af5af5bf1e87cd17b31e047ca`.
- The opt-in working-time model now propagates breaks into arrival/departure times,
  shift totals, construction, both optimization phases and manual evaluation.
- Policy: 30 min at 6 h cumulative work, +15 min at 9 h, then +15 min every
  further 6 h if work continues. Waiting can overlap a modeled pause; remaining
  waiting counts as work. Time windows continue to constrain arrival.
- Routes expose `break_events` and `break_events_truncated`; DE/EN manifests
  and CSV export show planned intervals. Re-optimize historical runs to get
  an updated schedule. The shift-start display remains a frontend offset.
- Numba metric-only path does not allocate detail arrays; no-window local-search
  work deltas remain O(1). CI and runtime benchmarking still need verification.
- References: §4 ArbZG and Regulation (EC) 561/2006 (distinct requirements).
  The implementation assumes interruptible travel/service and a safe break
  location. It does not validate parking, actual eligible rest, maximum daily
  work, driving limits or daily/weekly rest. Do not claim legal compliance.
- Next: departure-time optimization (9C), partial heterogeneous overflow (9D),
  independent benchmark/performance checks and live OSRM integration (9E).
  Authentication, multi-tenancy and production deployment remain out of scope.


## Sprint 9C — bounded departure-time optimization (review candidate)

- Base: Sprint 9B merge `c5f05f9a3b86613769b4bf44b6cc54204fe1b4ea`.
- Shared fleet departure bounds, in seconds relative to a planning epoch.
  Each route chooses its own departure independently. Default 0..0 is
  backwards-compatible. Customer arrival windows stay on the shared epoch.
- Numba construction, objective evaluation, local scans and HiGHS precompute
  choose the same schedule for a given route and slot. No-window moves retain
  O(1) deltas; flexible time-window searches examine at most eight candidates.
- Existing lateness/shift penalty weights guide candidate selection. Among
  equal-penalty schedules, prefer shorter elapsed shifts and earlier departure.
  Candidate bounds, grid and route-derived opening/deadline offsets are a
  heuristic; global continuous-time optimality is not established.
- API exposes depot departure and return timestamps; stops/breaks are offset
  accordingly. Manual evaluation recomputes departure. DE/EN inputs and
  manifests show departure/return. Profiles preserve numeric bounds. The
  wall-clock planning-start control is still a display offset, not a calendar.
- Remaining limitations: per-vehicle departure availability windows, calendar
  dates/timezones, real break locations, partial heterogeneous overflow (9D),
  live OSRM and performance benchmarking (9E). No paid infrastructure added.
- CI must be checked before merge.


## Sprint 9D / 9E — partial service and regression hardening (November 2026)

- Sprint 9C merged via PR #6, followed by Sprint 9D API+service changes
  merged via PR #7. PR #7 passed its then-existing CI tests, but merged
  **without** the dedicated overflow tests, dispatcher guardrails, or docs.
  Sprint 9E adds those missing pieces and requires a new full CI run.
- Overflow now respects every assigned vehicle's capacity, its individual
  shift, shared break scheduling and departure bounds. Assignment is a
  deterministic priority/small-demand first heuristic with budget limits.
- `unassigned_orders` includes ID, demand, priority and a non-certifying
  reason. `UNASSIGNED` stays in `routes` only for legacy compatibility;
  `dispatchable=false` means it is NEVER a real driver route. No navigation,
  no map route polyline, and no driver CSV for it. Unassigned CSV is separate.
- `served_orders_count`, `unassigned_orders_count`,
  `served_routes_feasible`, and `served_distance_km` let the UI report
  actual service separately from the all-orders compatibility metrics.
  Never compare partial served distance with all-orders distance to
  manufacture misleading savings.
- Geocode/CSV priority preservation and 9D integration/regression tests
  are included. The complete suite must pass before a merge is recommended.
- Remaining: live OSRM real-road validation (optional opt-in smoke test;
  no hosted server provisioned), deterministic performance baselines,
  exact/stronger weighted partial assignment, more robust break modeling,
  tenant authentication, PostgreSQL, production job queue and driver portal.
- Partial planning is heuristic: not all unassigned orders are necessarily
  impossible. Assignment reasons indicate the algorithm's observed failure
  or exhausted budget, not a mathematical certificate.


## Sprint 10A — reproducible synthetic benchmark foundation (review candidate)

- Sprint 9E merged via PR #8 (main merge 12cd59b234594080eb070e22a74ec3d0bbe82778),
  the previous full CI run reported 244 passed and one optional live OSRM test skipped.
- Feature branch: feature/sprint10a-reproducible-benchmarks.
- Added fixture generator, offline benchmark CLI, JSON/CSV reporting, true
  customer-partition checks, distance matrix reconciliation, and summary
  statistics filtered by feasibility. No solver production code modified.
- Measures solution quality, time and process RSS. Does not claim optimality
  gaps, fair comparisons with OR-Tools/PyVRP, actual OSRM distances, or
  operational load capacity. README details command and limitations.
- CI smoke scenario uses tiny synthetic cases and stores actual report files.
  Sprint 10A results are pending its own new CI run; do not reuse old test
  counts as evidence of this branch.
- Remaining Sprint 10: larger pinned-system runs, external public benchmark
  adapters, fair baseline comparisons, profiling and concurrent API loads.


## Sprint 10B — isolated scale benchmarking (review candidate)

- Base: Sprint 10A merged via PR #9, commit
  3416f5d6f58ee1e8d64423473aceaab9fdad5cee.
- Branch: feature/sprint10b-scale-benchmarks. No production solver changes.
- New benchmarks/worker.py: one case per clean interpreter; warm HiGHS and
  Numba, measure solve time, record worker-wide memory including warm-up.
- New benchmarks/scale.py: handles seed/size/profile sweeps with hard wall
  timeouts including startup, keeps errors and timeouts, reports true
  attempted/completed denominators and valid full-feasibility distances,
  and emits JSON/CSV with host and dependency metadata.
- New manual GitHub workflow supports controlled 25..1000-order campaigns.
  PR CI runs synthetic capacity smoke at 25/50/100/250/500/1000 with one seed.
- Added process-contract and failure/timeout tests. CI MUST pass before merge.
- Complete repeated large-instance campaign is NOT an automatic PR test.
  Live OSRM, Solomon/CVRPLIB, open-source solver comparisons and concurrent
  API stress tests remain outside this increment.


## Sprint 10C — capacity-only OR-Tools/PyVRP baselines (review candidate)

- Base: PR #10 merged as c55bb1e1928464e87a242f0fb83bd06e06a98257.
- Branch: feature/sprint10c-ortools-pyvrp-comparison.
- Added optional benchmark adapters for RoutePilot, OR-Tools and PyVRP.
  OR-Tools Apache-2.0 and PyVRP MIT, optional pinned versions only.
- CVRP distance-only comparison normalizes all solvers onto the identical
  integral asymmetric distance matrix, integer demands, fixed heterogeneous
  capacities, one depot, mandatory complete service.
- A strict independent result verifier checks per-vehicle capacity, each
  customer exactly once and directed matrix distances. False "feasible"
  output is a hard error. Missing solutions never count as wins.
- Comparison reports per-solver setup/solve/whole-worker time, exact
  feasibility statuses, worker RSS and best-OBSERVED valid-case distance
  deltas (never global optimality gaps). Tests and CI smoke included.
- Separate optional dependency job and manual campaign workflow. Main
  runtime's requirements.txt stays untouched; highspy/numba retained.
- Excludes time windows, working-time breaks, shifts, depot departure
  optimization and overflow until semantically matched cross-solver tests.
- CI and real adapter results MUST be checked before merge. The full
  multi-seed production/road routing campaign is not part of this increment.
- Next: fair public benchmark adapters, integrated profile comparisons,
  Numba/HiGHS profiling and API load testing.


### Sprint 10C benchmark correction (same PR)

- Initial optional CI completed successfully on small cases, but RoutePilot's
  timed solve included Numba fixed-fleet compilation not covered by generic
  warmup. Results therefore exceeded requested search budgets.
- The worker now prewarms the matching CVRP/fixed-fleet signature outside
  timed solve, reports warmup time separately, and retains budget overruns.
  Any over-budget result is excluded from best-observed quality comparisons.
  Verify budget compliance before claiming relative performance.


## Sprint 10D — phase timing instrumentation (review candidate)

- Baseline: PR #11 merged as `c067ca43e6fff5be7c74c91a652c7d56d246b58e`.
  Time-limit tracking issue: https://github.com/GiorgosLakkas/vrp-saas-de/issues/12
- Branch: `feature/sprint10d-solver-phase-profiling`. No solver objective
  changes and no new commercial dependencies.
- Added observational `EngineStats` phase timings for construction, initial
  repair, oscillator setup, Phase 1, longest Phase 1 step, repair, finalization
  and total solve budget overrun. Separately counts constructions or steps
  that cross the loop deadline. Existing `repair_seconds` remains.
- `benchmarks/baselines.py` passes the measured phase profile into RoutePilot
  reference results; `benchmarks/compare.py` records it per case, and
  `benchmarks/phase_diagnostics.py` validates and summarizes real reported
  measurements. CI emits phase-diagnostics.json with CVRP smoke artifacts.
- Important: a Numba scan already started cannot be preempted by the current
  Python deadline check. This is a **soft** solve budget, not a hard SLA.
  Repair/setup can also cross a deadline; do not claim timeout fixed.
- Next: use fresh CI phase data to identify why the 12-order seed-0 case
  exceeded its budget, then decide whether to add bounded Numba polling,
  optimized data packing, or worker-level hard cancellation. Follow with
  external CVRP benchmark campaigns and Sprint 10E API concurrency tests.
- Branch CI must be green before merging.


## Sprint 10E — API concurrency and MIP sub-stage profiling (review candidate)

- Base: PR #13 merged into main at
  75dee53b992c855ed79c50f10947de7ccab51bb8.
- Branch: feature/sprint10e-api-load-and-repair-profiling.
- New benchmarks/api_load.py runs real FastAPI optimize requests through
  in-process httpx ASGITransport (request parsing, synthetic offline routing
  matrix, Numba/HiGHS optimization, route responses and SQLite persistence).
  Temporary database isolation prevents modifying real profiles/runs.
- Measures response success/failure, route ID integrity, served-only distance,
  nominal solver latency, real end-to-end p50/p95/p99 and throughput.
  Regular CI uses a small concurrent smoke; a manual workflow supports
  larger campaigns and exports JSON/CSV artifacts.
- MIP repair now captures precompute, model creation, Highs setup,
  warm-start, h.run and postprocess timings per round. EngineStats aggregates,
  and RoutePilot comparison/phase diagnostics persist measured breakdowns.
- No commercial solver, paid infrastructure or production routing-algorithm
  modifications. The work remains a review candidate until PR CI is green.
- **Not product-ready**: these are process-local, offline tests only, not
  realistic uvicorn/OSRM/managed-DB traffic. The Phase-2 soft deadline
  overrun tracked in issue #12 is still open. More controlled tests, strong
  latency enforcement and real German pilot data are needed before declaring
  Sprint 10 performance engineering complete or production SLAs met.


## Sprint 11A — isolated solver execution (pending CI validation)

Local opt-in:
```bash
ROUTEPILOT_WORKER_MODE=isolated uvicorn app.main:app
python -m pytest tests/test_solver_worker.py -q
python -m pytest tests/ -q
```

Both optimize branches use the existing highspy/numba solver or overflow
planner in a fresh subprocess. Startup has a separate 30 s timeout;
active execution has a hard process deadline based on the remaining request
budget, with a 20% soft-search reserve. Timeout returns 504, crash or local
saturation returns 503. Failed calculations are not saved in run history.
Two worker slots per API process are allowed, with no waiting queue.
Unset ROUTEPILOT_WORKER_MODE to retain the original thread mode.

No new dependencies or paid services. Cold startup and parent-side matrix,
geometry and persistence latency are not covered by the active worker cap.
The internal algorithm still uses soft budgets; issue #12 should remain open
until isolated behavior and internal overruns are independently validated.
Do not equate this with an end-to-end SLA, OS resource sandbox, or full
production readiness. Sprint 11B still needs job lifecycle and queueing.


## Sprint 11C — versioned database foundation (pending CI)

Default operation still uses SQLite, with no database server required.
Existing unversioned SQLite installations are adopted into schema version 1
on first access, retaining their profile IDs, route history and JSON payloads.
Back up the existing database before deploying the upgrade.

Optional PostgreSQL (a server/database must already exist):
```bash
pip install -r requirements.txt
export ROUTEPILOT_DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/DATABASE'
uvicorn app.main:app
```
Use real credentials only in local environment or secret storage. Unset the
URL for SQLite. There is no automatic data transfer between backends.

```bash
python -m pytest tests/test_storage_backends.py -v
# Set ROUTEPILOT_TEST_POSTGRES_URL to a disposable PostgreSQL database
# to run the real PostgreSQL cases as well.
```
CI has a separate PostgreSQL 16 service job. The storage contract keeps
25 runs globally, uses short-lived connections, and has no tenant ownership
yet. Persistent job tracking, production migration/data transfer, pooling,
backup/restore and authentication remain separate future work.


## Sprint 11D — authenticated tenant-scoped API (pending CI)

For a trusted local installation, keep the default ROUTEPILOT_AUTH_MODE=local.
Existing profiles and runs remain unowned and are never exposed to authenticated
organizations. Back up the database before schema v2 adoption.

For an operator-managed private API beta, provision an organization, then
an account, then an expiring key. Use the same database configuration as the API:
```bash
python -m app.services.auth create-org "Example company"
python -m app.services.auth create-account ORGANIZATION_ID "Dispatcher" --role dispatcher
python -m app.services.auth issue-key ACCOUNT_ID --days 7
export ROUTEPILOT_AUTH_MODE=required
uvicorn app.main:app
```
Send the issued key as an Authorization: Bearer header over HTTPS in a deployed
environment. Keep the token secret; only its digest is stored. To revoke:
`python -m app.services.auth revoke-key KEY_ID`. Roles viewer, dispatcher
and admin are supported; viewer cannot submit optimizations or mutate data.
No public signup, password login, or browser session UI is implemented yet.
The existing dashboard is for local mode; do not place keys into browser
storage or expose them to third-party scripts. The job queue is still
single-process and in-memory. Run the regression suite and PostgreSQL
integration checks before merging.


## Sprint 11E — deployment integration (pending CI)

The container integration workflow builds the API image, generates a tiny
fictional OSM graph and runs actual OSRM, PostgreSQL and Uvicorn containers.
It checks authenticated HTTP optimization, two simultaneous sync requests,
job result polling, tenant isolation, exhausted budget handling, persistence
across an API restart, credential revocation and worker lifecycle tests.
The workflow publishes a synthetic HTTP timing report. It is not a load
capacity guarantee, real German map accuracy test or production security audit.

For the real local Bavaria graph, after backing up any existing graph and
ensuring adequate RAM/disk:
```bash
bash scripts/setup_osrm.sh oberbayern
OSRM_BASE_URL=http://osrm:5000 docker compose --profile routing up -d --build
OSRM_BASE_URL=http://localhost:5000 python -m pytest tests/test_live_osrm.py -v
```
The real graph test remains a separate explicit gate. Pin OSRM_IMAGE to a
tested version before a deployment. Stop routing before rebuilding its graph.
The test-only Compose overlay is for a fresh disposable project and must
never be run against customer data; CI tears down volumes.

Sprint 11 is implementation-complete only after the pull request passes all
CI checks and merges. Public beta still needs browser login/session handling,
customer workflows, durable jobs, deployment security, real map validation,
backup/restore and sustained load testing.


## Sprint 12A — customer browser workspace (pending CI)

Trusted local mode still works as before. To see async job controls locally,
run ROUTEPILOT_WORKER_MODE=isolated uvicorn app.main:app --reload and optimize
a scenario. For a private beta browser sign-in, provision an organization,
account and access key using the Sprint 11D CLI. Then:
```bash
bash scripts/build_frontend.sh
ROUTEPILOT_AUTH_MODE=required ROUTEPILOT_WORKER_MODE=isolated ROUTEPILOT_PUBLIC_ORIGIN=http://localhost:8000 uvicorn app.main:app
```
Open http://localhost:8000 (not 127.0.0.1 unless configured accordingly).
Use the issued access key in the bilingual sign-in form. Docker builds
browser assets automatically. Use HTTPS and exact public origin outside
loopback. Logout removes the server-side session; revoking the key also
invalidates linked sessions. Existing local data is not assigned to tenants.
No password signup/reset, admin self-service, durable job state or deployment
TLS is implemented. The Chromium integration workflow exercises the browser
workspace; its results must be reviewed before merge.


## Sprint 12B — company administration (pending CI)

In required authentication mode, use the existing operator CLI to create
an admin account for the company and issue its key:
```bash
python -m app.services.auth create-account ORGANIZATION_ID "Company admin" --role admin
python -m app.services.auth issue-key ACCOUNT_ID --days 7
```
Open the authenticated dashboard and sign in with that key. Team / Team
verwalten allows admins to create dispatchers and viewers, issue and revoke
keys, change roles, disable access and inspect the activity log. Share newly
issued keys securely; the application cannot redisplay them. Admin accounts
remain operator-managed. Local mode has no company administration. Existing
accounts are migrated to active status; back up the database before schema v4.
CI must pass before merge. Password login, email delivery, self-service
administrator recovery, tamper-proof audit storage and durable job state
remain outside this milestone.


## Sprint 12C — persistent operational planning (pending CI)

Open the dashboard in local or authenticated mode. Saved plans / Planungen
lets dispatchers save the current depot, fleet, orders and solver settings
as a named plan, reopen it later and explicitly save revisions. Use Save as
new plan to duplicate work; stale revision edits/deletes return 409 instead
of overwriting newer versions. Back up existing databases before schema v5.
Edit orders / Aufträge bearbeiten allows adding, editing or removing individual
orders with coordinates, demand, service duration, windows and priority.
Save the plan again to persist those edits. Saved plans are inputs only;
optimize again after changes. Viewers may open plans but cannot mutate them.
Search filters the saved plans and the existing recent optimization history.
The per-company draft cap is 100. This milestone does not implement an
independent order book, delivery tracking, draft revision history, autosave
or longer history retention. CI must pass before merge.


## Sprint 12D — business insights and onboarding (pending CI)

Open Business insights / Kennzahlen in the dashboard. The panel summarizes
up to 25 recent retained calculations and separates road-matrix comparisons
from offline estimates. Its checklist reflects current orders/fleet and
saved activity. Enter your own variable EUR/km and repetitions per month
to show a modeled distance-cost difference for the current comparable plan.
Blank or invalid assumptions, partial/infeasible plans and manually
evaluated routes show no cost projection. Assumptions reset on reload.
The initial solution is the solver's reference, not actual previous
driver mileage; repeated runs are not unique deliveries. These numbers
are not verified financial savings, labor savings or net ROI.
No migration is needed for this milestone. Verify all CI workflows before
merge; Sprint 13 remains production hardening and private beta deployment.


## Sprint 13B — durable jobs (pending CI)

Back up the database before schema v6. Local opt-in:
```bash
ROUTEPILOT_JOB_STORE=durable ROUTEPILOT_WORKER_MODE=isolated uvicorn app.main:app
```
Run one supervisor only; production selects durable mode automatically and
requires PostgreSQL. The Jobs/Berechnungen dialog lists recent jobs; use
optimization history to restore saved route plans. Queued jobs resume after
restart; interrupted running jobs fail explicitly and require resubmission.
Finished results and history are committed together; the last 32 terminal
jobs per scope and 25 history runs are retained. No multi-replica queue,
automatic retry, submission idempotency or HA guarantee. A storage error
stops the dispatcher until restart. Review job_supervisor_ready on /health.
The container integration now verifies durable jobs using real PostgreSQL
and OSRM. No paid services or solver changes. Merge only after CI passes.


## Sprint 13C — operational reliability (pending CI)

See docs/SPRINT13C.md for liveness/readiness, private process metrics,
bounded logs, SQLite/PostgreSQL backup and fresh-target recovery, plus
explicit Compose release preflight. No schema changes. Native PostgreSQL
restore is tested against disposable databases in CI. Production alerting,
encrypted off-site scheduled backups, recovery targets, real TLS deployment
and operator acceptance remain outstanding. Merge only after CI passes.


## Sprint 13D — road and load validation (pending CI)

See docs/SPRINT13D.md. Mandatory CI adds a strict, bounded HTTP load smoke
on the fictional graph. After merge, manually dispatch RoutePilot real
Bavaria validation to collect real OSRM matrix and 25/100/250-order
network/job load reports and Docker resource samples. No actual real-road
capacity numbers yet. Do not derive an SLA, hardware specification or
commercial fleet limit from the fictional smoke. Inspect actual reports
before beta acceptance. No paid services or solver/schema changes.


## Sprint 13E — private beta acceptance (pending CI)

See docs/SPRINT13E.md. The new production HTTPS workflow runs a disposable
Nginx proxy, real PostgreSQL, fictional OSRM graph and full Chromium
customer journey in production mode. Only the proxy is published to loopback.
The acceptance report covers synthetic checks, not actual customer sign-off.
Review all checks before merging. The real Bavaria workflow has not run;
hardware limits, longer soak, public deployment, recovery/monitoring and
data protection sign-offs remain required before customer onboarding.
No paid services, schema changes or solver changes.


## Sprint 13F — performance (pending CI)

See docs/SPRINT13F.md. Current-schema connections no longer acquire migration
writer locks. Optimization results and the dashboard expose measured phase
timings, browser request latency and queue wait. Run
python -m benchmarks.demo_latency --orders 60 --repeats 2 --budget 3.5
to compare thread/memory/durable with disposable databases. The user's
warm tests were fast but no measured phase breakdown was available.
Do not assume the original 80-second symptom has been resolved.
Pre-warmed worker reuse and matrix caching are deferred until evidence.
No solver/schema changes or production latency guarantees.


## Sprint 14A — commercial entitlements (pending CI)

See docs/SPRINT14A.md. Schema 7 introduces operator-assigned plans and
tenant-scoped UTC monthly compute attempt counters. Existing/new companies
default to Pilot; local mode remains unmetered. Authenticated compute admission
enforces order/vehicle caps and monthly allowance across synchronous and
asynchronous optimization and manual evaluation. Attempts count even on
runtime failure/cancellation/queue refusal. Dashboard Insights displays
allowance. No billing, invoices, payment processing or pricing commitment.
Back up before migration; all CI checks required before merge. Real-road
capacity remains unverified.


## Sprint 14B — platform operator (pending CI)

Schema 8 adds company suspension and operator audit. Use
python -m app.services.platform_admin --help and docs/SPRINT14B.md.
Privileged host CLI only: onboard, list/show, plan assignment, suspend/resume,
account provisioning/disable, key issue/revoke and audit. Suspension revokes
credentials, deletes sessions and cancels queued durable work; already running
work may finish. Resume requires new keys. Data and usage remain intact.
No customer-facing operator endpoint or paid services. Back up before schema
migration; all CI checks required. Next 14C: export/deletion/retention.


## Sprint 14C — tenant data lifecycle (pending CI)

See docs/SPRINT14C.md and python -m app.services.data_lifecycle --help.
Operator-only inspect/export, retention preview/apply, offline erasure and
verify-erased. Versioned private exports omit credential digests, sessions
and internal platform audit. Date retention only affects runs/terminal jobs.
Deletion requires suspension, no unfinished durable jobs, exact ID
confirmation and verified maintenance window. Durable lease prevents
concurrent supervisor; operator must stop all other writers. External
receipts and backup reconciliation required. Logical deletion only, not
physical wiping or GDPR certification. No schema change or paid services.
Next 14D: commercial UX and support.


## Sprint 14D — commercial UX and support (pending CI)

See docs/SPRINT14D.md. Bilingual help and first-run guidance, actionable
calculation/login errors, Plan & usage navigation, optional validated
ROUTEPILOT_SUPPORT_EMAIL and explicit copy-only allowlisted technical
summary. Removed obsolete price previews; no active billing or support SLA.
Legal notice remains draft. No schema/solver changes or paid services.
All CI checks required. Next 14E: release packaging and readiness gates.


## Sprint 14E — release packaging and launch readiness (pending CI)

See README.md and docs/SPRINT14E.md. Source-only packaging reads exact Git
blobs and records commit/file hashes; refuses unexpected tracked paths.
Regression now runs on main. Manual private-release-candidate workflow
requires all five exact-main push jobs green, creates a private source ZIP
and CI evidence, and does not deploy, tag or approve launch. Run it on main
after merge. Real Bavaria workflow had not been dispatched at review.
Real-road/soak evidence, production hosting, dependency/security review,
backup drills, provider/legal approvals, route-currentness and customer
acceptance, support and paid commercial policy remain separate gates.
No schema, solver or paid infrastructure changes. Sprint 14 engineering
closure requires green CI; actual release evidence and launch sign-off
remain outstanding.
