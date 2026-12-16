# RoutePilot DE

Private beta route-planning software for small delivery fleets. The solver
uses HiGHS (highspy), Numba and asymmetric matrices supplied by OSRM or a
clearly labeled offline estimate. The German/English dispatcher supports
heterogeneous vehicles, delivery windows, modeled working-time breaks,
saved scenarios, manual route evaluation and driver manifests.

**Status: engineering release candidate preparation, not a public launch.**
Real-road performance, deployment, legal review and customer acceptance
remain separate gates. No billing is enabled. See [release readiness](docs/SPRINT14E.md).

## Run locally (macOS/Linux, Python 3.11)

From a trusted clone:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
ROUTEPILOT_AUTH_MODE=local ROUTEPILOT_WORKER_MODE=thread ROUTEPILOT_JOB_STORE=memory OSRM_BASE_URL="" python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

`requirements.txt` is a hash-locked file generated from `requirements.in`;
pip installs exactly the reviewed versions. Change dependencies only with
`bash scripts/lock_python.sh` (see docs/SPRINT22B.md).

Open http://localhost:8000 once application startup completes. Load the
60-stop demo. First startup may compile solver kernels; offline routing
is for development and estimates only. Local mode is unowned/unmetered,
not a secure multi-company deployment. Use synthetic data.

For authenticated local beta testing, install Node.js/npm and build the
browser assets with `bash scripts/build_frontend.sh`. Provision an isolated
demo organization (the command prints a one-time access key):

```bash
python -m app.services.platform_admin --actor owner onboard "Demo Logistics" "Administrator" --plan pilot
```

Stop the previous server first. Use the same database configuration:

```bash
ROUTEPILOT_AUTH_MODE=required ROUTEPILOT_WORKER_MODE=isolated ROUTEPILOT_JOB_STORE=durable ROUTEPILOT_PUBLIC_ORIGIN=http://localhost:8000 OSRM_BASE_URL="" python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Sign in with the generated key. Keep keys private. To run actual Upper
Bavaria road routing locally, use Docker and the procedure in
[SPRINT13D](docs/SPRINT13D.md); road graph preparation needs disk and memory.
Docker uses a separate database volume unless explicitly configured.

## Verify and operate

- `python -m pytest -q`: local regression tests (PostgreSQL-specific cases
  need an explicitly configured disposable test database).
- `python -m benchmarks.demo_latency --orders 60 --repeats 2 --budget 3.5`:
  offline performance comparison using disposable databases.
- [Operations and backup](docs/SPRINT13C.md)
- [Production acceptance and human gates](docs/SPRINT13E.md)
- [Plans and usage](docs/SPRINT14A.md)
- [Operator administration](docs/SPRINT14B.md)
- [Tenant export, retention and deletion](docs/SPRINT14C.md)
- [Customer help and support](docs/SPRINT14D.md)
- [Private candidate packaging and launch checklist](docs/SPRINT14E.md)
- [Real-road demo evidence and acceptance](docs/SPRINT15A.md)
- [Dispatch currentness and browser safeguards](docs/SPRINT15B.md)
- [Operating cost model and customer comparison](docs/SPRINT15C.md)
- [Weekly delivery templates](docs/SPRINT15D.md)
- [Production readiness evidence and dispatch review](docs/SPRINT15E.md)
- [Pre-Sprint 16 architecture and readiness audit](docs/PRE_SPRINT16_AUDIT.md)
- [Sprint 16A: persistent dispatch release API](docs/SPRINT16A.md)
- [Sprint 16B: driver credentials and route assignment API](docs/SPRINT16B.md)
- [Sprint 16C: mobile route manifest](docs/SPRINT16C.md)
- [Sprint 16D: durable delivery execution events](docs/SPRINT16D.md)
- [Sprint 16E: dispatch acceptance and recovery](docs/SPRINT16E.md)
- [Sprint 17A: live progress and exception review](docs/SPRINT17A.md)
- [Sprint 17B: advisory delivery timing](docs/SPRINT17B.md)
- [Sprint 17C: delivery exception decisions](docs/SPRINT17C.md)
- [Sprint 17D: optional location check-ins](docs/SPRINT17D.md)
- [Sprint 17E: recovery route preview](docs/SPRINT17E.md)
- [Sprint 17F: live operations acceptance](docs/SPRINT17F.md)
- [Sprint 18A: customer directory](docs/SPRINT18A.md)
- [Sprint 18B: dated delivery orders](docs/SPRINT18B.md)
- [Sprint 18C: driver handoff attestations](docs/SPRINT18C.md)
- [Sprint 18D: temporary offline delivery reports](docs/SPRINT18D.md)
- [Sprint 18E: customer notification drafts](docs/SPRINT18E.md)
- [Sprint 18F: delivery management integration acceptance](docs/SPRINT18F.md)
- [Sprint 19A: explicit booking allocations](docs/SPRINT19A.md)
- [Sprint 19B: booking lifecycle reconciliation](docs/SPRINT19B.md)
- [Sprint 19C: regional hardware acceptance](docs/SPRINT19C.md)
- [Sprint 19D: regional routing snap safeguards](docs/SPRINT19D.md)
- [Sprint 19E: private pilot deployment preflight](docs/SPRINT19E.md)
- [Sprint 19F: integrated pilot readiness assessment](docs/SPRINT19F.md)
- [Sprint 20A: Windows laptop setup and preflight](docs/SPRINT20A.md)
- [Sprint 20B: observed regional development hardware results](docs/SPRINT20B.md)
- [Sprint 21A: private production-mode smoke observations](docs/SPRINT21A.md)
- [Sprint 21B: PostgreSQL persistence and authenticated load observations](docs/SPRINT21B.md)

Do not use disposable test TLS certificates, test credentials or the
development Compose defaults for a public deployment. Never commit real
customer data, exports, backups, credentials or production configuration.
