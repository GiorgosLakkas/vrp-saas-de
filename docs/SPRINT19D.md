# Sprint 19D — Regional road snapping safeguards

A regional OSRM extract is not national coverage. Unbounded nearest-road
snapping could map a distant input onto the available graph and return
misleading road-backed numbers. Every table and route request now supplies
a finite 1,000 m search radius for every input coordinate, including repeated
coordinates and both sides of tiled matrix requests. This is a conservative
initial policy, not a measured optimal radius or geographical boundary.

OSRM's HTTP 400 NoSegment response receives an explicit address/coverage
diagnosis without echoing the coordinate or full request URL in that
diagnosis. The existing behavior is preserved: failed matrices are labeled
fallback (or raise when fallback is disabled); failed route geometry is
labeled straight_line. Existing unreachable-pair patching and provenance
rules are unchanged. No solver, API schema, database or paid dependency
changes. A valid road snap is not evidence that the address is correct or
that the route remains within a region. Near-boundary locations may still
snap; remote rural locations may require review. Do not treat estimates as
verified road routes.

## Verification

    python -m pytest -q tests/test_osrm.py

Mocks cover unchunked and chunked radiuses, repeated waypoints, NoSegment
HTTP errors, strict matrix failure and geometry provenance. Existing
regression and container integration workflows remain required.

After Sprint 19C provisions a **known Bavaria-only** graph on a disposable
local host, run the opt-in positive Munich and negative Berlin smoke:

    OSRM_BASE_URL=http://127.0.0.1:5000 ROUTEPILOT_TEST_REGIONAL_OSRM=1 python -m pytest -q tests/test_live_osrm.py

Never use a public routing demo endpoint for this campaign. The negative
test is intentionally inappropriate for a Germany-wide graph. Record the
graph extract and image digest as in Sprint 19C. Review rural snap
rejections and cross-boundary routes before paid pilots. This sprint
does not provision nationwide data, prove actual graph coverage or measure
hardware capacity.

OSRM general request options: https://project-osrm.org/docs/v5.27.1/api/
