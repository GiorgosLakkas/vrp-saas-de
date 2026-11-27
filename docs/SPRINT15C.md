# Sprint 15C — Operating-cost intelligence

Adds browser-only cost estimates to Business insights. The current complete,
feasible optimization result must match the active plan (Sprint 15B gate).
No cost estimates from stale, restored, partial or manually edited results.

## Model

- Distance and total modeled shift hours are summed across used routes;
  utilization uses the capacities of used vehicles, not the whole fleet.
- Variable vehicle EUR/km is required. Optionally supply fuel L/100 km and
  EUR/L together; exclude fuel from the vehicle rate if supplying these.
- Optional loaded driver EUR/hour is applied to total shift hours including
  service, driving, waiting and breaks. This assumes all modeled time is
  paid at that rate; not a payroll or legal work-time calculation.
- Cost per delivery uses completely served stops. Monthly values multiply
  identical plan costs by an explicit 1–31 repetitions; no demand forecast.
- Without customer baseline, only distance-based savings versus solver
  initialization are estimated. Never infer labor savings from distance.
- Optional customer comparison requires explicit same-order confirmation,
  total baseline kilometers and baseline paid hours when labor is modeled.
  Warning-free OSRM matrix/geometry is required for this comparison.
  Incomplete or unconfirmed baselines suppress the savings estimate.
  Confirmation resets on plan changes/new computations and baseline edits.
  Negative differences remain visible.

Rates, repetition and baseline numbers are local page state, not saved,
not transmitted, and not used in solver objectives. Uniform rates across
vehicles are a simplifying assumption. Fixed costs, taxes, tolls (unless
included in the rate), subscriptions and unspecified components excluded.
Fuel uses a linear estimate, not actual consumption or telemetry.
Customer baseline numbers are self-reported, not independently validated.
No claim of achieved ROI or cost-optimal routing. Offline modeled estimates
are labeled; no actual customer pilot or real-road benchmark executed here.

## Validation

Pure JavaScript formula/invalid-input tests run via Node from pytest
(skip when Node unavailable); browser smoke covers optional rates,
baseline confirmation and existing monthly repeat validation. CI must pass
before merge. No backend, schema, solver, dependency or paid-service change.
