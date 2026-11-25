# Sprint 13A — Production security hardening

## Configuration

Development mode is unchanged and must remain on trusted local infrastructure.
Production mode is opt-in and fails startup unless all these conditions hold:

- ROUTEPILOT_DEPLOYMENT_MODE=production
- ROUTEPILOT_AUTH_MODE=required
- ROUTEPILOT_WORKER_MODE=isolated
- ROUTEPILOT_DATABASE_URL points to PostgreSQL, reachable and initialized.
- ROUTEPILOT_PUBLIC_ORIGIN is the exact public HTTPS origin (not loopback).
- CORS_ALLOWED_ORIGINS is empty. Browser and API are same-origin.
- Built frontend dependencies are available.

These are necessary conditions, not a public deployment runbook. No cloud
services, DNS, TLS certificates or paid infrastructure were provisioned.

## Reverse proxy requirements

The application expects the actual Host and trusted ASGI HTTPS scheme.
Docker disables forwarded-header trust by default. A future reverse-proxy
deployment must remove direct client access to the backend, preserve the
public Host, replace untrusted forwarded headers, and configure Uvicorn
with --proxy-headers --forwarded-allow-ips restricted to the trusted proxy
address/network. Never use wildcard trust on an accessible backend.
Terminate TLS at that proxy, enforce header/connection/body/concurrency
limits there and configure distributed edge rate limits. Do not expose OSRM
or PostgreSQL to the internet. Keep credentials out of git and logs.
Production configuration intentionally rejects plain HTTP except an exact
loopback container /health probe.

## Application controls

- HTTP body limit: 1 MiB for POST/PUT/PATCH/DELETE; 10 second receive
  deadline; reject invalid declared lengths and oversized chunked bodies.
  Reverse-proxy bounds are still required, including other HTTP methods
  and transport-level resources.
- Fixed-window per-process admission (60 seconds):
  - source IP: 600 requests, 15 login attempts;
  - authenticated company: 12 optimization/evaluation submissions,
    6 geocoding requests, 60 other writes, 300 other reads.
  - 3 outstanding asynchronous jobs per company, within existing global queue.
  - 10 live browser sessions per key, counted transactionally across database
    connections; expiry/logout frees slots. Access changes invalidate sessions.
- Limits return 429 + Retry-After; global worker saturation still returns 503.
  Rate state is bounded to 10,000 keys per limiter, refuses new entries when
  capacity is exhausted, and is reset by process restart. Fixed windows
  permit boundary bursts. IP limits depend on verified proxy trust.
  No distributed limiter or per-tenant CPU reservation is implemented.
- Production disables public API docs/schema, omits internal OSRM URL
  from health, adds HSTS and no-referrer, and restricts script execution
  to same-origin assets and hashes of the two static inline scripts.
  Style inline and blob workers remain permitted for dashboard/map.
- Production request-validation errors omit submitted input; login validation
  is sanitized in all modes. This is not a complete secret/logging audit.
- API container runs without Linux capabilities; non-root and no-new-privileges
  remain in place.

## Verification and outstanding gates

Regression tests exercise configuration, request caps (including streamed
bodies and receive deadlines), forwarded-header rejection, script hashes,
login/tenant budgets, outstanding jobs and real PostgreSQL session limits.
The existing Compose/Chromium workflow remains development-profile integration.
An HTTPS proxy plus production-mode browser test, security review, dependency
locking/scanning, distributed rate limiting, durable job state, tenant-aware
worker capacity and incident response remain required before public deployment.
No solver code or database schema changes. Merge only after CI passes.
