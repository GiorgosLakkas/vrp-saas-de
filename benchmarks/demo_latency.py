"""Measure RoutePilot demo latency with disposable databases, no road network.

Each mode runs in a fresh server process with an in-process HTTP test client.
The isolated modes still launch actual child solver processes. No user data
or configured database/OSRM URL is read. These measurements exclude browser
rendering and TCP/TLS; do not equate them with a production SLA.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time

MODES = ("thread", "memory", "durable")


def child(args):
    from fastapi.testclient import TestClient
    from app.main import app
    from benchmarks.api_load import synthetic_request, validate_response

    rows = []
    start = time.perf_counter()
    with TestClient(app) as client:
        startup_ms = (time.perf_counter() - start) * 1000
        demo = client.get("/api/v1/demo-scenario")
        demo.raise_for_status()
        for n in args.orders:
            for index in range(args.repeats):
                payload = demo.json() if n == 60 else synthetic_request(
                    n, seed=42, solver_budget=args.budget, max_iterations=1500,
                    request_index=index,
                )
                payload["solver_config"]["time_limit_seconds"] = args.budget
                t0 = time.perf_counter()
                row = {"orders":n,"repeat":index+1,"outcome":"unknown"}
                try:
                    path = "/api/v1/optimize" if args.child == "thread" else "/api/v1/optimization-jobs"
                    res = client.post(path,json=payload)
                    row["http_status"] = res.status_code
                    if res.status_code != (200 if args.child == "thread" else 202):
                        row["outcome"] = "http_error"
                        continue
                    body = res.json()
                    if args.child != "thread":
                        job_id = body["id"]
                        deadline = time.monotonic()+120
                        while body["status"] not in ("succeeded","failed","cancelled") and time.monotonic()<deadline:
                            time.sleep(.1)
                            res = client.get(path+"/"+job_id)
                            res.raise_for_status()
                            body = res.json()
                        row["job_status"] = body["status"]
                        if body["status"] != "succeeded":
                            row["outcome"] = "job_"+body["status"]
                            row["job_error_status"] = (body.get("error") or {}).get("status_code")
                            if body["status"] not in ("failed","cancelled"):
                                client.delete(path+"/"+job_id)
                            continue
                        created = datetime.fromisoformat(body["created_at"])
                        started = datetime.fromisoformat(body["started_at"])
                        finished = datetime.fromisoformat(body["finished_at"])
                        row["queue_ms"] = (started-created).total_seconds()*1000
                        row["job_wall_ms"] = (finished-started).total_seconds()*1000
                        body = body["result"]
                    row["client_wall_ms"] = (time.perf_counter()-t0)*1000
                    validate_response(payload,body)
                    row.update(outcome="valid",feasible=body["feasible"],
                               served=body["served_orders_count"],
                               distance_km=body["served_distance_km"],
                               performance=body["performance"])
                    if body["matrix_source"]!="fallback" or not body["performance"]:
                        row["outcome"]="unexpected_provenance"
                except Exception as exc:
                    row.update(outcome="exception",exception_type=type(exc).__name__)
                finally:
                    row.setdefault("client_wall_ms",(time.perf_counter()-t0)*1000)
                    rows.append(row)
    return {"mode":args.child,"startup_ms":startup_ms,"rows":rows}


def run(args):
    data=[]
    with tempfile.TemporaryDirectory(prefix="routepilot-perf-") as temp:
        root=Path(temp)
        for mode in args.modes:
            folder=root/mode
            folder.mkdir()
            env={**os.environ, "ROUTEPILOT_DEPLOYMENT_MODE":"development",
                 "ROUTEPILOT_AUTH_MODE":"local","ROUTEPILOT_DATABASE_URL":"",
                 "DATABASE_PATH":str(folder/"demo.db"),"OSRM_BASE_URL":"",
                 "ROUTEPILOT_JOB_STORE":"durable" if mode=="durable" else "memory",
                 "ROUTEPILOT_WORKER_MODE":"thread" if mode=="thread" else "isolated",
                 "CORS_ALLOWED_ORIGINS":"","ROUTEPILOT_OPERATIONS_LOG":"0",
                 "OPENBLAS_NUM_THREADS":"1","OMP_NUM_THREADS":"1","MKL_NUM_THREADS":"1"}
            if args.fresh_cache:
                cache=folder/"numba"
                cache.mkdir()
                env["NUMBA_CACHE_DIR"]=str(cache)
            out=folder/"result.json"
            command=[sys.executable,"-m","benchmarks.demo_latency","--child",mode,
                     "--orders",*map(str,args.orders),"--budget",str(args.budget),
                     "--repeats",str(args.repeats),"--output",str(out)]
            try:
                proc=subprocess.run(command,env=env,timeout=600,
                                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                if proc.returncode or not out.exists():
                    data.append({"mode":mode,"outcome":"child_failed","exit_code":proc.returncode})
                else:
                    data.append(json.loads(out.read_text()))
            except subprocess.TimeoutExpired:
                data.append({"mode":mode,"outcome":"child_timeout"})
    return {"schema_version":1,"platform":platform.platform(),"python":platform.python_version(),
            "fresh_cache_per_mode":args.fresh_cache,"budget_seconds":args.budget,
            "orders":args.orders,"repeats":args.repeats,"modes":data,
            "limitations":["In-process HTTP client, no TCP/TLS, rendering or actual OSRM",
                           "Startup is separate; first and repeat calls recorded individually",
                           "Synthetic inputs; 60 orders uses exact built-in demo",
                           "Timing depends on hardware and dependencies; no SLA"]}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--modes",nargs="+",choices=MODES,default=list(MODES))
    p.add_argument("--orders",nargs="+",type=int,default=[60])
    p.add_argument("--repeats",type=int,default=2)
    p.add_argument("--budget",type=float,default=3.5)
    p.add_argument("--fresh-cache",action="store_true")
    p.add_argument("--require-demo-success",action="store_true")
    p.add_argument("--output",type=Path,default=Path("reports/sprint13f/demo-latency.json"))
    p.add_argument("--child",choices=MODES,help=argparse.SUPPRESS)
    args=p.parse_args()
    if not 1<=args.repeats<=5 or not 0<args.budget<=60 or any(n not in (25,60,100,250) for n in args.orders) or len(set(args.orders))!=len(args.orders) or len(set(args.modes))!=len(args.modes):
        p.error("Invalid bounded benchmark parameters")
    # The hidden child entry point must never connect to a configured customer DB.
    if args.child:
        if os.environ.get("ROUTEPILOT_DATABASE_URL") or os.environ.get("OSRM_BASE_URL") or os.environ.get("ROUTEPILOT_AUTH_MODE")!="local" or os.environ.get("ROUTEPILOT_DEPLOYMENT_MODE")!="development":
            p.error("Child requires isolated local environment")
        db=Path(os.environ.get("DATABASE_PATH",""))
        if db.name!="demo.db" or not db.parent.parent.name.startswith("routepilot-perf-") or db.exists():
            p.error("Child requires fresh disposable database")
    report=child(args) if args.child else run(args)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,indent=2,allow_nan=False)+"\n")
    if not args.child:
        for mode in report["modes"]:
            print(mode["mode"], "startup ms", mode.get("startup_ms"), flush=True)
            for row in mode.get("rows",[]):
                print(row["orders"],row["repeat"],row["outcome"],
                      round(row["client_wall_ms"],1),"ms",flush=True)
        if args.require_demo_success:
            if 60 not in args.orders or any(
                len(mode.get("rows",[]))!=len(args.orders)*args.repeats or
                any(row["orders"]==60 and (row["outcome"]!="valid" or not row.get("feasible") or row.get("served")!=60)
                    for row in mode.get("rows",[]))
                for mode in report["modes"]):
                return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
