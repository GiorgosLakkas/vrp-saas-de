# Sprint 19E — External pilot deployment preflight

The prior HTTPS acceptance workflow exercises a disposable synthetic stack.
This sprint adds a small read-only tool for the actual operator-controlled
pilot DNS origin, once one exists. It does not create an origin, configure
a reverse proxy, expose the laptop, provision paid services or onboard users.

From a separate machine/network with a trusted Python environment and
the existing httpx dependency, run:

    python -m scripts.pilot_preflight --origin https://pilot.example.com --confirm-authorized-target

Replace the example with the actual authorized HTTPS hostname. The script
requires explicit authorization, verifies TLS and hostname using normal
trusted roots, disables environment proxies and redirect following, and
makes ten sequential unauthenticated GET requests. It checks live/ready,
database/solver/worker/routing readiness flags, health routing connection
and hidden internal URL, login security/cache headers, dashboard redirect,
unauthenticated runs denial and hidden docs/schema/metrics. It prints a
small JSON report and exits nonzero for failed screening. No tokens,
response bodies, customer data or request exception messages are printed.
Keep the report private and associate it with the actual deployed revision,
time and target. Run outside the target network; a local-only view cannot
demonstrate external reachability. DNS validation is syntactic, not proof
of public addressing or authorization.

## Pilot sequence

1. Complete Sprint 19C hardware acceptance and Sprint 19D real regional
   snap smoke on a disposable laptop stack. Do not expose Windows, WSL,
   Docker, the test proxy or developer ports publicly.
2. Select a dedicated, reviewed target deployment and DNS/TLS arrangement.
   Apply production configuration and least-privilege PostgreSQL, private
   API/OSRM/database networking, exact trusted proxy restrictions, backup
   storage, provider approval and monitoring. See SPRINT13A and SPRINT13E.
   Do not copy fixture certificates or test credentials.
3. Obtain exact-main CI and candidate evidence (SPRINT14E), dependency
   review and a separate measured restore drill (SPRINT15E).
4. Run this external screening. Investigate every failed check. Passing
   means only the tested unauthenticated HTTPS contract passed at that
   instant. It does not inspect private ports, TLS configuration depth,
   proxy trust, tenant isolation or actual road coverage.
5. On the controlled target, use the existing audited platform CLI with a
   disposable synthetic organization first. Validate authenticated
   dispatcher and physical driver device workflows, route provenance,
   support/revocation, exports and recovery; review privacy and legal
   obligations. Only then consider an approved, supervised free customer
   pilot with a manual dispatch contingency.

The tool never marks launch approved. It does not replace authenticated
acceptance, legal review, operational readiness or customer agreement.
No production endpoint has been contacted by this code change. Unit tests
use mocked HTTP transport; real target verification remains a human gate.

    python -m pytest -q tests/test_pilot_preflight.py
