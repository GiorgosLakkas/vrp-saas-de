# Sprint 22C — Durable job UX and cross-tab recovery

Scope: the dispatcher browser's handling of asynchronous optimization jobs
across page reloads and several tabs. Builds on Sprint 13B (durable jobs) and
Sprint 22A (idempotent submission). Dashboard only: no API, schema, solver,
dependency, build or infrastructure change. No WebSockets, Redis, service
worker or browser storage.

## Investigation (main at 49c5a16, before this sprint)

Read from `app/static/index.html` and confirmed in a real Chromium run
(`tests/integration/browser_job_recovery.py` fails on the old dashboard at the
first check):

| Question from the handoff | Finding before 22C |
|---|---|
| Job submitted in tab A, tab B opened | Tab B showed nothing. Its Optimize submitted a second job (new key, new charge) without warning. Only the on-demand Jobs dialog listed the first job. |
| Reload while a job is outstanding | The job kept running on the server, but the page forgot it: no status, no notice when it finished. The result went silently to History. |
| Unnecessary polling across tabs | None: only the submitting tab polled, once per second, its own job. Idle tabs made no job requests. |
| Stale result replacing a newer plan | Already prevented in the submitting tab (Sprint 15B revision + signature check). No other path applied job results. |
| Cancellation from another tab | The submitting tab's poll saw `cancelled`, but the status line said "Dataset loaded", not that the calculation was cancelled. |
| Polling gave up (3 failures / 10 min) | The job was forgotten while it might still be queued or running. |

What the workflow justifies: the dispatcher must know a calculation is
already outstanding before paying for another one, and must learn how it
ended. It does **not** justify adopting another tab's result as the current
plan: after a reload the planning inputs are gone (unless reopened from a
saved draft), and Sprint 15B made restored results review-only on purpose.

## Behaviour after 22C

All of it is driven by the existing tenant-scoped
`GET /api/v1/optimization-jobs` list (statuses, no result bodies).

1. **Outstanding job notice.** A job this tab did not submit (another tab, an
   earlier page load, a colleague in the same company) that is `queued`,
   `running`, `cancelling` or `finalizing` is shown under the Optimize
   button: "Another calculation for your company is in progress … Its result
   is saved to History and does not replace your current plan." Button:
   *View jobs* (existing Jobs dialog, which already supports cancel).
2. **Outcome notice.** When such a job ends, the notice says so: finished
   (button *Open history*), cancelled, failed (button *View jobs*), or "no
   longer listed" if it was pruned. Only jobs this tab saw outstanding are
   reported; older history is not repeated. Dismissible.
3. **Confirm before an additional attempt.** Optimize first re-reads the job
   list. If another calculation is outstanding, the browser asks
   (`confirm`) before submitting; declining sends nothing and charges nothing.
   If the list cannot be read, submission proceeds as before (server limits
   still apply). The Sprint 22A key logic is unchanged.
4. **Cancellation from another tab** now shows "Calculation cancelled." in
   the submitting tab, and the job state "Cancelled".
5. **Poll hand-off.** If the submitting tab's polling gives up, the job is
   handed to the outstanding-job notice and followed to its outcome. It is
   never resubmitted.
6. **Results are never adopted across tabs or reloads.** A successful foreign
   job is saved to History by the server (one entry, Sprint 13B/22A) and can
   be opened from there as a review-only result. It never replaces the plan or
   result shown in another tab.

### Cross-tab signal and polling budget

A same-origin `BroadcastChannel('routepilot-optimization-jobs')` tells other
tabs of the same browser that a job's status changed. A message is exactly
`{type:'job-status', id, status}`: no plan data, keys, tokens or company data.
It only triggers one re-read of the job list; the server stays the source of
truth. Browsers without `BroadcastChannel` fall back to the polling below.

| Tab state | Job requests |
|---|---|
| Submitting tab, own job outstanding | `GET /optimization-jobs/{id}` every 1 s (unchanged) |
| Visible tab, a foreign job outstanding | `GET /optimization-jobs` every 5 s |
| Hidden tab, or nothing outstanding | none (re-read once on becoming visible) |
| Any tab, on a status broadcast, page load or Optimize click | one `GET /optimization-jobs` |

Measured in Chromium: with nothing outstanding, two open tabs made zero job
list requests in 8 s.

### Storage and security

Job IDs and statuses live in page memory only. Nothing is written to
`localStorage` or `sessionStorage` (the only stored value remains the language
preference; asserted in the browser test). Tenant scope, authentication,
exact-origin cookie writes and CSRF checks are untouched: the dashboard only
uses endpoints it already used. The list endpoint is company-scoped, so
colleagues' jobs are included; this is deliberate, since the three-outstanding
limit and the queue are shared by the company.

## Files

| File | Change |
|---|---|
| `app/static/index.html` | Notice markup; pure `reconcileJobList` / `recoveryPollDelay` block; broadcast, list reconciliation, confirm guard, poll hand-off, cancelled status text (DE/EN) |
| `tests/test_dashboard_job_recovery.py` | Node policy tests of the pure block and static guards (no storage, ID-only broadcast) |
| `tests/integration/browser_job_recovery.py` | Real Chromium, two tabs, durable SQLite, isolated worker |
| `tests/integration/browser_smoke.py` | The 429 quota simulation now intercepts only the POST, because Optimize first GETs the job list |
| `CLAUDE.md` | Sprint 12A note points here |
| `docs/SPRINT22C.md` | This document |

No schema change (still version 20 from Sprint 22A), no backend change.

## Tests

```bash
python -m pytest -q tests/test_dashboard_job_recovery.py tests/test_dashboard_job_retry.py
bash scripts/build_frontend.sh && pip install playwright && \
  python tests/integration/browser_job_recovery.py --chrome "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
```

`browser_job_recovery.py` starts the real app through a small test-only
launcher that holds each durable job for 8 seconds before the real solve,
because the offline demo otherwise finishes in under a second and
"outstanding" could not be observed reliably. Cancellation interrupts the
hold like a running calculation. Production code is not changed by it. It
checks, in one signed-in browser with two tabs:

1. tab B shows tab A's job, asks before Optimize, and declining sends no POST;
2. reloading tab A mid-job keeps the job visible; both tabs report completion;
   *Open history* shows the one history entry; tab B's plan stays without
   routes and not dispatch-ready;
3. idle tabs make no job list requests;
4. cancelling in tab B's Jobs dialog shows "Cancelled" in tab A;
5. three failed status polls hand the job to recovery, which reports its
   completion; still exactly one POST per click;
6. storage holds only the language key; 3 jobs = 3 charged attempts; no page errors.

The old dashboard fails check 1. `browser_job_retry.py` (Sprint 22A) still
passes. CI runs the Node tests and the Compose `browser_smoke.py`; the
two-tab script is a local check like `browser_job_retry.py`.

## Limitations

- After a reload the submitting tab cannot tell its own earlier job from a
  colleague's: both show as "another calculation". Remembering the ID would
  need browser storage, which this sprint avoids.
- A finished foreign result is not linked to its history entry (history is
  not keyed by job); the dispatcher picks it in History, where it is
  review-only and must be recalculated before dispatch (Sprint 15B policy).
- The confirm is a browser safeguard, not a server rule. Two tabs clicking at
  the same moment can both pass it; server queue, company and monthly limits
  still apply, and each attempt is charged as documented in Sprint 22A.
- `BroadcastChannel` reaches only tabs of the same browser profile. Other
  devices and colleagues are seen through the 5 s list polling while a
  foreign job is outstanding and the tab is visible, or on the next Optimize
  click, page load or return to the tab.
- `confirm()` is a native dialog; it is functional, not styled.
- Measured on headless Chromium only; Safari/Firefox and phone browsers were
  not tested.
