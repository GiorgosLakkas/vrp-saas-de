# Sprint 22A — Idempotent optimization-job submissions

Scope: close the high-priority gap recorded in `docs/PRE_SPRINT16_AUDIT.md`
("No transactional idempotency for POST job submission") and repeated in
Sprint 13B, 14E and 15E. A client that loses the HTTP response after RoutePilot
accepted a job could retry and create a second job, a second monthly charge
and a second history entry. No solver, OSRM, authentication or new dependency
changes.

## API contract

`POST /api/v1/optimization-jobs` accepts an optional header:

```
Idempotency-Key: <16-128 characters of A-Z a-z 0-9 _ ->
```

The alphabet and length match the existing Sprint 16A dispatch release and
Sprint 16D driver event `request_key`. The header is optional so existing API
clients keep their behaviour; the dashboard always sends one.

| Situation | Before 22A | After 22A |
|---|---|---|
| New key | 202, new job | 202, new job; key bound to the request fingerprint |
| Same key, same request | 202, **second job, second charge** | 202 with `Idempotent-Replayed: true` and the **original** job's current snapshot (including `result` once succeeded). No new job, charge, queue slot or history entry |
| Same key, different request | second job | **409** `Idempotency-Key was used with a different optimization request` |
| Same key, original job pruned, key not expired | second job | **410**; never a second job |
| Same key in another company | n/a | independent; keys are tenant-scoped |
| Malformed key | n/a | 422, nothing charged |
| No key | 202, new job | unchanged |

The request fingerprint is SHA-256 over the validated `OptimizationRequest`
after Pydantic defaults are applied, serialized with sorted keys. JSON key
order and omitted-versus-explicit defaults therefore do not matter; any change
to depot, fleet, orders, time windows or solver settings does.

A replayed snapshot reflects the job's **current** state (queued, running,
succeeded, failed, cancelled), not a frozen copy of the first response. A
failed or cancelled job stays failed or cancelled for that key: a key names one
intent, and trying again after a failure is a new intent with a new key.
Interrupted running jobs are still marked failed at restart and are not
retried automatically (Sprint 13B policy unchanged).

## Schema v20

`app/services/storage.py` adds migration 20 (no existing migration changed):

```sql
CREATE TABLE optimization_job_requests (
    scope TEXT NOT NULL,              -- organization ID, or '' in unowned local mode
    request_key TEXT NOT NULL,
    organization_id TEXT REFERENCES organizations(id),
    request_hash TEXT NOT NULL,       -- SHA-256 request fingerprint
    job_id TEXT,                      -- NULL only if admission was rejected
    created_at TEXT NOT NULL,
    expires_at BIGINT NOT NULL,       -- Unix seconds
    PRIMARY KEY(scope, request_key),
    CHECK((organization_id IS NULL AND scope='') OR scope=organization_id)
);
CREATE INDEX job_requests_expiry_idx ON optimization_job_requests(expires_at);
```

`scope` exists because `UNIQUE` treats NULLs as distinct on both SQLite and
PostgreSQL; the primary key must also hold in trusted local mode. `job_id`
deliberately has **no** foreign key to `optimization_jobs`, so a key outlives
the pruning of its job. Tenant deletion (`data_lifecycle.TENANT_TABLES`)
removes a company's keys before the organization row. Keys are not part of the
customer data export: they are opaque client-generated identifiers and hashes,
like browser sessions.

## Transaction design (durable mode)

`Journal.submit_request()` performs everything in **one** transaction that is
already serialized for all journal writes (PostgreSQL transaction advisory
lock `WRITE_LOCK`, SQLite `BEGIN IMMEDIATE`), with the primary key as a
second line of defence:

1. Fence check (supervisor epoch) and tenant lock / active-company check.
2. Delete this scope's expired keys; look up the key.
3. Known key: different fingerprint → 409. Bound job present → replay.
   Bound job pruned → 410. Charged-but-rejected (`job_id IS NULL`) → skip the
   charge and retry admission.
4. New key (or no key): charge one monthly attempt with
   `entitlements.charge()` (same plan, allowance and UTC-month rules as
   `reserve()`), then insert the key row.
5. Admission: queue full → 503, company outstanding limit → 429. The
   transaction **commits** first (charge and key row persist), then the error
   is raised.
6. Otherwise insert the job and bind it to the key; commit.

Any unexpected database error rolls back the whole transaction: no charge,
no key and no job (tested with a real primary-key violation on the job
insert). There is no state where usage is reserved but the key/job record is
missing. The previous design reserved usage in a separate transaction before
the journal transaction, so a crash between the two could leave a charge with
no job; durable mode now has no such window, keyed or not.

Lock ordering is unchanged: journal write lock, then organization row
(`FOR UPDATE`). Synchronous optimize and evaluate paths only take the
organization lock, so no cycle is introduced.

## Monthly usage accounting

The documented Sprint 15 policy is preserved: one unit is one authenticated,
validated compute attempt, counted before queue admission, so an attempt
rejected because the queue is full or the company has three outstanding jobs
still counts. Sprint 22A adds one rule: **a key is charged at most once.**

| Outcome | Charged? | Key stored? |
|---|---|---|
| Admitted (new key) | yes, once | yes, bound to job |
| Replay of any kind (202 / 409 / 410) | no | unchanged |
| Queue full 503 / outstanding-limit 429 (new key) | yes, once | yes, unbound |
| Retry of that key, admitted or rejected again | no | bound when admitted |
| Monthly allowance exhausted 429 / plan limit 403 | no | no |
| Malformed key 422, validation 422 | no | no |
| Database failure | no (rolled back) | no |
| Unkeyed request | as before 22A | — |

One deliberate, small change for **unkeyed** durable submissions: if the
durable supervisor is already unhealthy or shutting down, the 503 is now
returned before charging (previously the charge had already been committed in
its own transaction). This is an outage, not a validated attempt.

## Retention policy

- A key is retained for **24 hours** from first use
  (`job_idempotency.RETENTION_SECONDS`), independently of the job.
- Terminal jobs are still pruned to the newest **32 per company**; that limit
  is unchanged.
- A retry with an unexpired key whose job was pruned returns **410 Gone**,
  deterministically on every retry. It never creates a second job.
- After 24 hours the key is free; reuse is treated as a new intent (new job,
  new charge). Expired rows are deleted for the submitting company on every
  keyed submission and globally when the supervisor starts.
- Row growth is bounded by usage: at most one row per charged attempt in the
  last 24 hours (≤ 2,000/month on the largest plan).
- Restarts do not affect keys: a retry after an API restart resolves to the
  original durable job (tested).

## Development memory mode

`ROUTEPILOT_JOB_STORE=memory` (development default) gets an equivalent
in-process contract: an event-loop lock serializes lookup, charge and
admission; same 409/410/once-per-key charging. It is explicitly **not**
durable: keys are lost at restart and at most 1,024 keys are kept (oldest
evicted). Production already requires durable mode.

## Dispatcher (browser) behaviour

`app/static/index.html`, pure block `submitJobOnce` / `newRequestKey`:

- Each Optimize click is one intent: a fresh 128-bit key from
  `crypto.getRandomValues`, bound to the input snapshot frozen at the click.
  Changed planning inputs mean a new click, therefore a new key.
- The key lives only in that function call. Nothing is written to
  `localStorage` or `sessionStorage`; no credentials are involved.
- Only uncertain outcomes are retried — a network failure (`TypeError` from
  `fetch`) or a gateway 502/504 — up to four attempts with 1 s, 2 s, 4 s waits,
  always with the same key and the byte-identical body.
- A slow response is awaited; there is no client timeout that resubmits.
- Definite answers (202, 4xx, 503 queue full) are returned once. After a
  successful (possibly replayed) submission the existing polling reconciles
  against the server's job state by job ID.

Cross-tab coordination and resuming polling after a reload remain Sprint 22C.

## Tests

| Requirement | Test |
|---|---|
| 1 first submission creates one job | `test_first_replay_conflict_and_tenant_scope`, `test_api_contract` |
| 2 same key + payload returns job | same, plus reordered-JSON replay in `test_api_contract` |
| 3 different payload → 409 | same |
| 4 concurrent same key → one job | `test_concurrent_same_key_creates_one_job_and_one_charge` (8 threads, separate DB connections), `test_api_concurrent_same_key[memory/durable]` |
| 5 concurrent same key → one charge | same |
| 6 tenants independent | `test_first_replay_conflict_and_tenant_scope`, `test_unowned_local_scope_is_separate_from_tenants`, `test_api_contract` |
| 7 restart | `test_restart_resolves_original_job_including_interrupted`, `test_api_replay_after_restart` |
| 8 pruning / expiry | `test_pruned_job_is_gone_not_recreated_until_key_expiry`, `test_expired_keys_are_purged_on_open` |
| 9 queue full / outstanding limit | `test_queue_full_charges_once_per_key_and_admits_retry`, `test_outstanding_limit_charges_once_per_key`, `test_allowance_and_plan_rejections_leave_no_key_or_charge` |
| 10 failed transaction | `test_failed_transaction_leaves_no_charge_key_or_job` |
| 11 one history entry | `test_one_history_entry_for_replayed_success`, `test_durable_real_solver_single_history_entry` (actual solver) |
| 12 browser retry | `tests/test_dashboard_job_retry.py` (Node policy), `tests/integration/browser_job_retry.py` (local Chromium), `browser_smoke.py` (CI Compose Chromium) |

Journal tests in `tests/test_job_idempotency.py` are parametrized over SQLite
and PostgreSQL; the PostgreSQL storage workflow now runs that file against its
PostgreSQL 16 service.

The real-browser checks route the first `POST` to the server (it is accepted
and queued) and then reset the connection, so the page sees a network error.
They assert that the retry carries the same key and body, receives
`Idempotent-Replayed: true`, and that the company ends with exactly one job,
one charged attempt and one history entry. A second click uses a new key.
Against the pre-22A dashboard the local check fails (no retry).

Run locally:

```bash
python -m pytest -q tests/test_job_idempotency.py tests/test_dashboard_job_retry.py
ROUTEPILOT_TEST_POSTGRES_URL=postgresql://USER:PASS@localhost:5432/DISPOSABLE_DB \
  python -m pytest -q tests/test_job_idempotency.py
bash scripts/build_frontend.sh && pip install playwright && \
  python tests/integration/browser_job_retry.py --chrome "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
```

## Limitations

- The header is optional; API clients that send no key get the old behaviour.
- The 24-hour window is a product decision, not a measured client retry
  distribution. A client retrying later than 24 hours can create a new job.
- 410 tells the client the job is gone; it does not point to the matching
  history run (history is not keyed by job).
- A failed job is not re-run for the same key; clients must use a new key.
- The synchronous `POST /api/v1/optimize` and `POST /api/v1/evaluate-routes`
  remain non-idempotent; neither queues work.
- Memory mode idempotency is in-process and development-only.
- Cross-tab job recovery is not addressed here (Sprint 22C).
