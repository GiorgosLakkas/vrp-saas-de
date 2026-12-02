# Sprint 19C — Hardware and regional road acceptance

This is a measurement campaign, not an actual measured capacity or production
approval. Reuses existing real-road matrix and authenticated durable-job
load tools. No solver, API, database or production configuration change.

## Target laptop: Huawei MateBook D14

Keep Windows initially. Back up files; check exact CPU, installed RAM, free
SSD space, battery/thermal health in Task Manager and Windows settings.
Do not wipe the laptop. For Windows with supported virtualization use WSL2
Ubuntu and Docker Linux containers (or a dedicated Ubuntu install only
after backup and explicit decision). Docker's Linux memory is not total
Windows RAM. Verify WSL memory, swap and storage before proceeding.
This runner requires >=7000 MiB Linux RAM, >=4096 MiB currently available,
and >=35 GiB free checkout storage as conservative initial guardrails,
not proven graph sizing. Check Docker storage separately and stop if low.
Do not start if battery is damaged or cooling is unreliable.

## First local campaign

Use an otherwise idle machine, power connected, sleep disabled during
tests, and a fresh dedicated clone. Do not use any existing production or
development database, graph, .env, or Docker daemon containing customer
workloads. Ports 5000 and 8000 must be free. No external ingress.

Inside Ubuntu/WSL, install Git, Python 3.11+, venv, curl and Docker Engine
with Compose plugin; verify docker works without sudo and the context is
local. Under WSL use one supported Docker setup, not both a separate daemon
and Desktop integration. Keep project files on Linux filesystem.

    git clone https://github.com/GiorgosLakkas/vrp-saas-de.git routepilot-hardware-test
    cd routepilot-hardware-test
    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install 'httpx>=0.27,<1' 'numpy>=1.26'
    docker compose version
    free -h
    df -h .
    python -m benchmarks.hardware_acceptance --confirm-disposable-local-host --osrm-image ghcr.io/project-osrm/osrm-backend:latest

The latest tag is a convenience for the first disposable measurement, not
an approved production pin. Record the resolved digest from campaign.json;
repeat with the verified digest. The runner downloads only Upper Bavaria,
prepares MLD, starts a uniquely named disposable PostgreSQL/API/OSRM stack
bound to loopback, checks unpatched matrices, repeats the built-in 60-stop
demo, runs 25/60/100/250-stop jobs at concurrency 1 and 2, and checks recovery.
It cleans only its own disposable project volumes after the campaign;
the local graph, images and private reports remain. Never run against
customer infrastructure. If interrupted or cleanup fails, inspect the
exact project name printed in the report path and clean only that project.
A fresh checkout is required for another campaign. No automated download
or host command is executed by CI for this new runner.

## Evidence and gate

Private reports/sprint19c/routepilot-load-hw-*/campaign.json captures
revision, OSRM resolved image digests, PBF SHA256, graph disk size, stage
durations, sampled Linux memory/swap/free checkout space and explicit
assessment. demo.json/load.json contain client wall latency, queue and
pipeline phase metrics, sampled per-container CPU/RAM/PIDs, feasibility and
recovery. matrices.json contains road provenance checks. Local stage logs
are diagnostic only; do not share raw logs without review.

Initial provisional thresholds: 60-stop demo <=60s every attempt, full
feasible road-backed coverage; varying synthetic 25/60/100/250-stop
campaign p95 <=30/60/90/120s respectively, all attempts valid/feasible/
unpatched road-backed, recovery healthy, sampled memory >=1 GiB and
checkout free space >=10 GiB. Modeled-break advisory allowed only for
exact demo under existing review gate. Missing reports or failed stages
fail the campaign. Small sample size means these are screening criteria,
not credible tail latency or SLA estimates. Linux/WSL samples exclude
Windows host background processes, are not exact peaks and do not measure
Docker storage separately; verify host Task Manager and disk usage too.
A failed result should guide profiling or downsizing before any spending.

Run first locally, then repeat under the same image digest and record
first/repeated latency, graph prep, matrix/solver/geometry shares, queue
and memory headroom. Do not extrapolate to all Germany or paid capacity.
Real customer workload, target cloud host, sustained soak, address and
road freshness verification, HTTPS and physical-device tests remain gates.
No actual MateBook or regional graph performance has been measured by
this code change; CI only tests the assessment helpers with synthetic data.
