# Sprint 17E — Depot-restart recovery preview

Advisory single-vehicle reoptimization for pending stops. Explicitly confirm
restart at the original depot with pending goods and verified remaining
working/driving time. No GPS-based origin, prior break-history reconstruction,
cargo reconciliation, in-flight reassignment or multiple-vehicle changes.

POST /api/v1/dispatches/{id}/reoptimization-preview takes vehicle_id,
restart_delay_minutes (2–120), remaining_shift_minutes (1–720),
confirm_depot_restart=true. Server clock and Europe/Berlin delivery date
determine restart. Original service times, demand and window offsets are
retained; departure is fixed and remaining shift capped by the original
vehicle limit less elapsed time from its planned departure. Arrived stops
block preview; delivered, failed and skipped stops are excluded.

Existing compute allowance and rate limits apply. The existing HiGHS/Numba
engine runs without persistence; the candidate must pass existing
structural and road-provenance checks. No fallback or infeasible candidate
is exposed. Consistent snapshot of release revision, vehicle events and
assignments is rechecked after compute. Changes or an elapsed restart
invalidate preview. This is point-in-time, not a lock on future execution.
No replacement release, driver instructions, navigation links or job history.
Failed or stale attempts still consume one compute allowance.

Bilingual UI shows an advisory sequence, distance and duration. Existing
instructions remain authoritative. Review cargo, actual breaks and legal
working/driving time, road conditions and windows. No legal certification.
Tests cover selection, permissions, fallback, stale compute and immutability.
Positive road candidate, real browser verification and CI remain required.
Automatic activation and in-field rerouting are not implemented.
