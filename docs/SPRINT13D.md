# Sprint 13D — Road-network and load validation

## Evidence levels

1. Existing offline solver and ASGI benchmarks measure algorithms and API
   contracts, not deployed networking or road accuracy.
2. Mandatory container CI runs real Uvicorn, OSRM, PostgreSQL and isolated
   durable jobs against the fictional 5x5 road network. The added strict
   smoke runs 8 requests (12 orders, concurrency 1 and 2) plus a recovery
   request. This is not a real German map or sustained capacity result.
3. Manual workflow "RoutePilot real Bavaria validation" downloads the
   current Geofabrik Upper Bavaria extract, builds OSRM, checks matrices
   for 25/100/250 orders, then exercises real HTTP jobs (1/2/4 concurrent
   virtual clients, 8 requests per size and level) and synchronous
   submissions (25 orders, 1/2/4 concurrent clients, 8 per level).
   Run from GitHub Actions after merge, on disposable runner only.
   Download/build may exceed hosted RAM, disk or the 60-minute job cap;
   a failed/incomplete workflow is not evidence of capacity.

## Local execution (no paid services)

Use an isolated checkout, dedicated Compose project and fresh disposable
database. Stop any existing services occupying ports 8000/5000; never
reuse an existing customer's database or graph. This test can generate
many requests. Never use public routing demo servers.

```bash
export COMPOSE_PROJECT_NAME=routepilot-load-local
bash scripts/setup_osrm.sh oberbayern
docker compose -f docker-compose.yml -f tests/integration/compose.yml --profile routing up -d --build --wait --wait-timeout 240
python -m benchmarks.real_road --confirm-disposable-local-osrm --pbf osrm-data/routepilot.osm.pbf --output reports/sprint13d/bavaria-matrices.json
python tests/integration/sustained_load.py --graph bavaria --orders 25 100 250 --concurrency 1 2 4 --requests 8 --budget 30 --output reports/sprint13d/bavaria-jobs.json
python tests/integration/sustained_load.py --graph bavaria --mode sync --orders 25 --concurrency 1 2 4 --requests 8 --output reports/sprint13d/bavaria-sync.json
```

Only after verifying the project is disposable, remove its containers and
volumes with the same Compose files and project name. The harness refuses
unmarked stacks, non-loopback API port mappings and unexpected container IDs;
the marker is not a security boundary. Synthetic company credentials are
revoked after each test. Test company records remain until disposable
database removal. Local graph setup overwrites graph files; use a fresh
checkout and never rebuild a graph being served.

## Interpreting artifacts

- Actual HTTP wall time includes admission, queue wait, solver startup,
  polling, geometry, serialization and persistence, not just engine time.
- Closed-loop concurrency is a number of simultaneous virtual clients,
  not open-loop arrival rate, sustained users or fleet count.
- Separate HTTP rejection, network error, deadline, job failure, response
  contract violation, partial/infeasible result and road provenance.
  Report all-attempt and valid-only latency percentiles, valid throughput
  and fully feasible counts. Reject invalid responses and failed recovery.
  Strict fictional smoke additionally requires all requests feasible,
  no warnings and OSRM matrix/geometry. Real load is observational:
  legitimate saturation, timeout, partial and fallback results remain
  visible, not silently removed or treated as successful road-only plans.
- Resource samples from docker stats include API (and child solver),
  PostgreSQL and OSRM CPU/memory/PID counts. These are sampled observations,
  not exact peaks; missing samples are null. Inspect CPU/memory/runner
  metadata and compare equivalent workloads only.
- Real matrix report records input PBF SHA-256, shape, finite values,
  zero diagonal, unpatched OSRM provenance, asymmetric pair counts
  and geometry. Synthetic coordinates may snap to the same road point.
  No independent graph authenticity or travel-time validation; graph
  label and PBF association rely on operator provisioning.
- Manual workflow records OSRM image digests and host metadata. The
  default image and latest extract are not immutable inputs; archive
  the digest/extract hash with reports. No real customer addresses.

## Remaining beta gates

Review actual artifact results before setting fleet/order limits,
hardware budget, queue wait thresholds or latency objectives. A manual
workflow pass only confirms the implemented gates, not an SLA. Add
longer soak testing, real customer-approved workloads, TLS/reverse-proxy
and production rate limit validation, and measured acceptance criteria.
No solver changes, schema changes or paid infrastructure.
