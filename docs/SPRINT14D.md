# Sprint 14D — Commercial UX and customer support

## Customer workflow

The dashboard now has an always-accessible bilingual quick guide, Help dialog
and Plan & usage link. No modal is forced on login and no demo data is
automatically loaded. Use the CSV template, review depot, fleet, capacities
and time windows, save a draft, optimize, check feasibility and warnings,
and only then approve the driver manifest. Offline fallback is explicitly
an estimate. Driver navigation links open an external provider.

Plan & usage opens the existing authoritative entitlement panel. The old
hardcoded €79/€179 price previews are removed; commercial pricing is not
finalized and billing is not enabled. The privacy notice remains a draft,
with corrected descriptions of the database, retained snapshots and
authenticated geocoding cache behavior. Do not publish it as a final
legal notice.

## Recoverable failures

Calculation errors are mapped to customer-facing German/English messages:
plan size, monthly allowance, temporary rate limit, invalid input,
permission, session expiry, timeout, service availability, interrupted
network/polling and generic failures. Known server messages are matched
exactly and unrecognized response content is not echoed into the calculation
error message. The backend remains the authority; there is no client-side
entitlement bypass. A failed calculation does not refresh previously displayed
routes: check current inputs, result status and warnings before dispatch.
Do not blindly resubmit after a lost response: review Jobs and History first.
The conservative attempt-metering policy is unchanged.

Login shows recovery guidance for invalid/expired/revoked credentials,
rate/session limits and unavailable service without disclosing account state.
Viewer mode also prevents drag/drop import and manual route modification
through guarded UI actions; backend permissions remain authoritative.

## Contact and diagnostic workflow

Optional environment variable ROUTEPILOT_SUPPORT_EMAIL configures a single
validated public support mailbox, exposed in the authenticated workspace
(or local development workspace). Docker Compose forwards it. Without a
configured valid mailbox, the UI instructs the customer to contact their
RoutePilot representative and hides the email action. Do not configure a
placeholder, private personal mailbox or credential.

Example with a deliberately non-deliverable test address:

```bash
ROUTEPILOT_SUPPORT_EMAIL=support@example.test python -m uvicorn app.main:app --port 8000
```

Replace with your approved real mailbox for deployment. Opening email
starts a user-controlled mail client with a fixed subject only. No automatic
message, upload or third-party ticketing system is introduced. The user can
copy the allowlisted technical summary: version, language, role, async mode,
backend reachability, solver readiness, road connectivity, job status,
and last recognized error category. No customer name, tenant/account ID,
order payload, addresses, coordinates, tokens, cookies, raw errors or URLs.
The report is an in-browser snapshot; not a full trace or server log. If
clipboard access is denied, the text is selected for manual copying.

## Operator support triage

1. Confirm the requester and company via the agreed support channel.
2. Ask for the technical summary and approximate time of the issue, not an
   access key, full CSV, driver manifest or address list.
3. For allowance errors, inspect the company using platform_admin show;
   verify policy and approved plan changes, not an ad hoc quota reset.
4. For long or interrupted jobs, inspect the authorized company job status
   and existing operational metrics. Avoid duplicate optimization attempts.
5. For routing problems, check readiness and OSRM availability and whether
   estimates were used. Do not promise road-accurate results from fallback.
6. For account recovery, use audited scoped provisioning/revocation in 14B.
   Handle data requests through the verified operator procedure in 14C.
7. Record the issue, owner, next action and resolution in the operator's
   approved support system; redact unnecessary personal data.

No support SLA, monitored mailbox, automated incident response, real
customer acceptance, public operator UI, finalized prices, payment provider
or legal sign-off is implied by this change. No schema or solver changes.

## Verification

CI covers workspace mailbox validation and Chromium help, report exclusion,
mocked quota rejection, normal job completion, subscription allowance, and
language switching. Production script hashes are generated from the served
assets as before. Merge only after all existing checks pass.
