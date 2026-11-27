# Sprint 15B — Dispatch currentness and browser safeguards

In-memory revision and submitted draft signature (including display shift
start) bind a live result to inputs. Order/draft/profile/demo changes and
live depot/fleet/solver/shift edits invalidate old results. Reverting an
edit does not restore the previous plan. Late optimization/manual evaluation
responses are discarded if revision or signature changed.

One browser computation at a time covers optimization and manual route
evaluation. Old results are cleared before submission, including failures,
cancellation and lost polling. Transient polling failures retry the same job
(up to three consecutive failures), never submit another computation.

Driver CSV, print/PDF and navigation require a current, completely served,
feasible result, OSRM matrix and geometry, valid display start time and
no blocking warnings. Sprint 15E permits only the exact modeled-break
advisory after explicit review; all other warnings still block. Partial/fallback plans remain inspectable; current unassigned
orders can be exported separately. Manual edits of current partial plans
remain possible. Historical results are review-only: recalculate before
dispatch. Direct print CSS hides blocked manifests; handlers recheck readiness.
Historical/manual evaluation does not imply optimization savings.

## Limits and gates

Browser safeguard, not server-side authorization or distributed idempotency.
Cannot prevent duplicate direct API or multi-tab submissions or retract
previously shared files. Poll failure may leave a server job running; inspect
Jobs/History before retry. No automatic resubmission or quota changes.
Offline demo remains inspectable, but driver exports require OSRM. Modeled
feasibility is not legal certification or customer approval. Browser smoke
adds edit/revert/history coverage. Run five PR checks and exact-main checks.
Actual Bavaria, customer validation and deployment remain outstanding.
Future work: transactional idempotency and durable cross-tab/reload recovery.
No solver/schema changes or paid infrastructure.
