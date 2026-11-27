"""Bounded closed-loop load against the disposable integration Compose stack.

No arbitrary target URL, customer input, response bodies or credentials in
reports. Synthetic orders only; 'bavaria' means synthetic positions routed
on an operator-provisioned real road graph, not actual customer addresses.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import random
import re
import statistics
import subprocess
import time

import httpx

from http_smoke import COMPOSE, credentials, operator, ready

BASE = "http://127.0.0.1:8000"
TERMINAL = {"succeeded", "failed", "cancelled"}


def checked(*args):
    return subprocess.run([*COMPOSE,*args],capture_output=True,text=True,
                          check=True,timeout=15).stdout.strip()


def verify_stack():
    project = os.environ.get("COMPOSE_PROJECT_NAME","")
    if project != "routepilot-integration" and not re.fullmatch(r"routepilot-load-[a-z0-9-]+",project):
        raise RuntimeError("Explicit disposable integration project required")
    if checked("port","api","8000") != "127.0.0.1:8000":
        raise RuntimeError("Unexpected API port mapping")
    if checked("exec","-T","api","printenv","ROUTEPILOT_LOAD_TEST") != "disposable":
        raise RuntimeError("Disposable integration marker missing")
    ids={name:checked("ps","-q",name) for name in ("api","postgres","osrm")}
    if any(not re.fullmatch(r"[a-f0-9]{12,64}",ident) for ident in ids.values()):
        raise RuntimeError("Expected exactly one running container per service")
    return ids


def make_request(graph, n, seed, index, budget, iterations):
    rng = random.Random(seed+n*100003+index)
    if graph == "fictional":
        points = [(48.131+y*.002,11.578+x*.002) for y in range(5) for x in range(5) if (x,y)!=(2,2)]
        if n > len(points):
            raise ValueError("Fictional graph supports at most 24 distinct orders")
        rng.shuffle(points)
        points = points[:n]
    else:
        # Deterministic synthetic points across Munich, snapped by OSRM.
        points = [(round(rng.uniform(48.105,48.165),6),round(rng.uniform(11.52,11.64),6)) for _ in range(n)]
    return {"scenario_name":f"synthetic-load-{n}-{index}",
            "depot":{"lat":48.135,"lon":11.582},
            "vehicles":[{"id":f"V{i}","capacity":50} for i in range(max(2,math.ceil(n/10)))],
            "orders":[{"id":f"O{i}","lat":lat,"lon":lon,"demand":rng.randint(1,4),"service_seconds":60}
                      for i,(lat,lon) in enumerate(points)],
            "solver_config":{"time_limit_seconds":budget,"max_iterations":iterations}}


PHASES = ("matrix_ms", "solver_wall_ms", "worker_startup_ms", "worker_active_ms",
          "route_details_ms", "geometry_ms", "pipeline_ms")


def performance_metrics(body):
    perf = body.get("performance")
    if perf is None:
        return None
    result = {"solver_mode": perf["solver_mode"]}
    if result["solver_mode"] not in ("thread", "isolated"):
        raise ValueError("invalid solver mode")
    for name in PHASES:
        value = perf[name]
        if value is None and name in ("worker_startup_ms", "worker_active_ms") and result["solver_mode"] == "thread":
            result[name] = None
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid phase timing")
        else:
            result[name] = value
    return result


def queue_metrics(snapshot):
    created, started, finished = (datetime.fromisoformat(snapshot[key])
                                  for key in ("created_at", "started_at", "finished_at"))
    if any(value.tzinfo is None for value in (created, started, finished)) or not created <= started <= finished:
        raise ValueError("invalid job timestamps")
    return {"queue_ms": (started-created).total_seconds()*1000,
            "job_wall_ms": (finished-started).total_seconds()*1000}


BREAK_REVIEW_ADVISORY = "Modeled breaks affect ETAs; verify safe stopping locations and service interruptions. Driving-time rules, daily/weekly rest and legal compliance are not validated."


def inspect_result(request, body):
    orders = {o["id"]:o["demand"] for o in request["orders"]}
    capacities = {v["id"]:v["capacity"] for v in request["vehicles"]}
    assigned, placeholders, used = [], [], set()
    distance = 0.0
    for route in body["routes"]:
        ids = route["stop_ids"]
        if route["dispatchable"]:
            vehicle = route["vehicle_id"]
            if vehicle not in capacities or vehicle in used:
                raise ValueError("invalid vehicle assignment")
            used.add(vehicle)
            load = sum(orders[x] for x in ids)
            if not math.isclose(load,route["total_load"],abs_tol=1e-6):
                raise ValueError("load mismatch")
            if body["served_routes_feasible"] and load > capacities[vehicle]+1e-6:
                raise ValueError("capacity violation")
            assigned.extend(ids)
            km = route["total_distance_km"]
            if not math.isfinite(km) or km < 0:
                raise ValueError("invalid distance")
            distance += km
        else:
            if route["vehicle_id"] != "UNASSIGNED" or route["geometry"] or route["navigation_urls"]:
                raise ValueError("invalid unassigned route")
            placeholders.extend(ids)
    missing = [o["id"] for o in body["unassigned_orders"]]
    if (len(assigned+missing)!=len(orders) or set(assigned+missing)!=set(orders)
            or sorted(placeholders)!=sorted(missing)):
        raise ValueError("order partition mismatch")
    if (body["served_orders_count"]!=len(assigned) or body["unassigned_orders_count"]!=len(missing)
            or body["feasible"] != (body["served_routes_feasible"] and not missing)
            or not math.isclose(distance,body["served_distance_km"],abs_tol=1e-5)):
        raise ValueError("result summary mismatch")
    runtime = body["solve_time_ms"]
    if not math.isfinite(runtime) or runtime < 0:
        raise ValueError("invalid solve time")
    # The engine's initial solution is a heuristic baseline, not a customer's
    # existing manual route. Do not report savings for partial/infeasible plans.
    comparison = None
    if body["feasible"] and "initial_distance_km" in body:
        initial = body["initial_distance_km"]
        if not isinstance(initial, (int, float)) or not math.isfinite(initial) or initial < 0:
            raise ValueError("invalid initial distance")
        comparison = {"initial_distance_km": initial, "served_distance_km": distance,
                      "distance_change_percent": (initial-distance)/initial*100 if initial > 0 else None}
    return {"performance": performance_metrics(body), "heuristic_comparison": comparison,
            "fully_feasible":body["feasible"],"served":len(assigned),
            "matrix":body["matrix_source"],"geometry":body["geometry_source"],
            "warning_count":len(body["warnings"]),"solver_ms":runtime,
            "road_only":body["matrix_source"]=="osrm" and body["geometry_source"]=="osrm" and not body["warnings"],
            "road_with_break_review":body["matrix_source"]=="osrm" and body["geometry_source"]=="osrm"
                and body["warnings"]==[BREAK_REVIEW_ADVISORY] and not any(
                    route.get("break_events_truncated") for route in body["routes"])}


def percentile(values,p):
    return sorted(values)[max(0,math.ceil(len(values)*p)-1)] if values else None


def summarize(records, elapsed):
    good = [r for r in records if r["outcome"]=="valid"]
    lat = [r["seconds"] for r in records]
    return {"attempts":len(records),"valid":len(good),
            "fully_feasible":sum(r["fully_feasible"] for r in good),
            "road_only":sum(r["road_only"] for r in good),
            "road_with_break_review":sum(r.get("road_with_break_review",False) for r in good),
            "outcomes":dict(Counter(r["outcome"] for r in records)),
            "http_statuses":dict(Counter(str(r["status"]) for r in records)),
            "elapsed_seconds":elapsed,"valid_per_second":len(good)/elapsed,
            "p50_all_seconds":statistics.median(lat),"p95_all_seconds":percentile(lat,.95),
            "p95_valid_seconds":percentile([r["seconds"] for r in good],.95)}


def mib(text):
    match = re.fullmatch(r"([0-9.]+)\s*(B|kB|KB|MB|GB|TB|KiB|MiB|GiB|TiB)",text.strip())
    if not match:
        raise ValueError("unknown memory unit")
    units={"B":1,"kB":1000,"KB":1000,"MB":1000**2,"GB":1000**3,"TB":1000**4,
           "KiB":1024,"MiB":1024**2,"GiB":1024**3,"TiB":1024**4}
    return float(match[1])*units[match[2]]/1024**2


def sample(ids):
    values={}
    for name, ident in ids.items():
        try:
            raw=subprocess.run(["docker","stats","--no-stream","--format","{{json .}}",ident],
                               check=True,capture_output=True,text=True,timeout=8).stdout
            data=json.loads(raw)
            values[name]={"cpu_percent":float(data["CPUPerc"].rstrip("%")),
                          "memory_mib":mib(data["MemUsage"].split("/")[0]),
                          "pids":int(data["PIDs"])}
            if not all(math.isfinite(v) and v>=0 for v in values[name].values()):
                values[name]=None
        except (ValueError,KeyError,OSError,subprocess.SubprocessError):
            values[name]=None
    return values


async def observe(client, request, mode):
    started=time.monotonic()
    row={"status":None,"outcome":"exception"}
    job_id=None
    try:
        async with asyncio.timeout(180):
            path="/api/v1/optimization-jobs" if mode=="jobs" else "/api/v1/optimize"
            res=await client.post(path,json=request)
            row["status"]=res.status_code
            if res.status_code!=(202 if mode=="jobs" else 200):
                row["outcome"]="rejected" if res.status_code in (429,503) else "http_error"
            else:
                body=res.json()
                if mode=="jobs":
                    job_id=body["id"]
                    while body["status"] not in TERMINAL:
                        await asyncio.sleep(.25)
                        res=await client.get(path+"/"+job_id)
                        if res.status_code!=200:
                            row.update(status=res.status_code,outcome="poll_error")
                            return row
                        body=res.json()
                    if body["status"]!="succeeded":
                        row["outcome"]="job_"+body["status"]
                        row["job_error_status"]=(body.get("error") or {}).get("status_code")
                        return row
                    row.update(queue_metrics(body))
                    body=body["result"]
                row.update(inspect_result(request,body),outcome="valid")
    except TimeoutError:
        row["outcome"]="deadline"
    except httpx.HTTPError:
        row["outcome"]="network_error"
    except (ValueError,KeyError,TypeError,OverflowError):
        row["outcome"]="invalid_response"
    finally:
        row["seconds"]=time.monotonic()-started
        if job_id and row["outcome"] in ("deadline","poll_error","network_error","invalid_response"):
            try:
                await client.delete("/api/v1/optimization-jobs/"+job_id,timeout=3)
            except httpx.HTTPError:
                pass
    return row


async def run(args, ids):
    # Provision one isolated company per virtual client, not per request.
    keys=[]
    try:
        for i in range(max(args.concurrency)):
            keys.append(credentials("Synthetic load company "+str(i),"dispatcher")[1:])
    except Exception:
        for key,_ in keys:
            operator("revoke-key",key)
        raise
    samples, records, summaries=[],[],[]
    stop=asyncio.Event()
    t0=time.monotonic()
    async def monitor():
        while not stop.is_set():
            samples.append({"offset_seconds":time.monotonic()-t0,"services":await asyncio.to_thread(sample,ids)})
            try:
                await asyncio.wait_for(stop.wait(),timeout=2)
            except TimeoutError:
                pass
    monitor_task=asyncio.create_task(monitor())
    try:
        async with httpx.AsyncClient(base_url=BASE,timeout=65) as probe:
            await ready(probe)
        for n in args.orders:
            for level in args.concurrency:
                started=time.monotonic()
                async def worker(slot):
                    token=keys[slot][1]
                    async with httpx.AsyncClient(base_url=BASE,timeout=90,headers={"Authorization":"Bearer "+token}) as client:
                        results=[]
                        demo = None
                        if args.demo_repeat:
                            response = await client.get("/api/v1/demo-scenario")
                            response.raise_for_status()
                            demo = response.json()
                            if len(demo["orders"]) != 60:
                                raise ValueError("expected 60-stop demo")
                            demo["solver_config"]["time_limit_seconds"] = args.budget
                        for index in range(slot,args.requests,level):
                            request=demo if demo is not None else make_request(args.graph,n,args.seed,index,args.budget,args.iterations)
                            result=await observe(client,request,args.mode)
                            results.append({"orders":n,"concurrency":level,"index":index,
                                            "repeat_label": ("first_request" if index == 0 else "repeat_request") if args.demo_repeat else None,
                                            **result})
                        return results
                batch=[r for worker_results in await asyncio.gather(*(worker(i) for i in range(level))) for r in worker_results]
                records.extend(batch)
                summaries.append({"orders":n,"concurrency":level,**summarize(batch,time.monotonic()-started)})
        # A fresh request after the load verifies the service can still execute.
        async with httpx.AsyncClient(base_url=BASE,timeout=90,headers={"Authorization":"Bearer "+keys[0][1]}) as client:
            recovery=await observe(client,make_request(args.graph,2,args.seed,999,args.budget,args.iterations),args.mode)
            readiness=(await client.get("/ready")).status_code
    finally:
        stop.set()
        await monitor_task
        for key,_ in keys:
            operator("revoke-key",key)
    return {"schema_version":1,"timestamp_utc":datetime.now(timezone.utc).isoformat(),
            "revision":subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
            "client_platform":platform.platform(),"graph_label":args.graph,
            "mode":args.mode,"seed":args.seed,"solver_budget":args.budget,
            "workload":"identical_builtin_demo" if args.demo_repeat else "varying_synthetic_capacity",
            "max_iterations":None if args.demo_repeat else args.iterations,
            "summary":summaries,"requests":records,"resource_samples":samples,
            "recovery":recovery,"readiness_after":readiness,
            "limitations":["Closed-loop bounded synthetic workload; not open-loop traffic or SLA.",
                           "Graph label is operator-supplied; real graph provenance recorded separately.",
                           "Docker stats are sampled, not exact peaks; CPU percent is Docker convention.",
                           "Development-profile stack, no TLS proxy or production rate limits."]}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--graph",choices=["fictional","bavaria"],required=True)
    p.add_argument("--mode",choices=["jobs","sync"],default="jobs")
    p.add_argument("--orders",type=int,nargs="+",default=[12])
    p.add_argument("--concurrency",type=int,nargs="+",default=[1,2,4])
    p.add_argument("--requests",type=int,default=8)
    p.add_argument("--seed",type=int,default=42)
    p.add_argument("--budget",type=float,default=15)
    p.add_argument("--iterations",type=int,default=40)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--strict",action="store_true")
    p.add_argument("--demo-repeat",action="store_true",
                   help="Repeat exact built-in 60-stop demo sequentially; only override its solver budget")
    args=p.parse_args()
    if (any(not 2<=n<=(24 if args.graph=="fictional" else 250) for n in args.orders)
        or any(not 1<=c<=8 for c in args.concurrency) or not max(args.concurrency)<=args.requests<=40
        or len(args.orders)*len(args.concurrency)*args.requests>240
        or not 0<args.budget<=60 or not 1<=args.iterations<=10000 or args.seed<0):
        p.error("Invalid bounded workload")
    if args.demo_repeat and (args.graph!="bavaria" or args.orders!=[60] or args.concurrency!=[1] or args.mode!="jobs" or args.requests<2):
        p.error("Demo repeat requires Bavaria, 60 orders, concurrency 1, jobs and at least two requests")
    report=asyncio.run(run(args,verify_stack()))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,indent=2,allow_nan=False)+"\n")
    print(json.dumps(report["summary"],indent=2))
    if (report["recovery"]["outcome"]!="valid" or not report["recovery"]["road_only"]
        or not report["recovery"]["fully_feasible"] or report["readiness_after"]!=200
        or any(r["outcome"]=="invalid_response" for r in report["requests"])):
        return 1
    if args.demo_repeat and any(r.get("performance") is None or "queue_ms" not in r
                                for r in report["requests"]):
        return 1
    if args.strict and (any(s["valid"]!=s["attempts"] or
                           s["road_only"]+(s["road_with_break_review"] if args.demo_repeat else 0)!=s["attempts"]
                           or s["fully_feasible"]!=s["attempts"] for s in report["summary"])
                       or report["recovery"]["outcome"]!="valid" or not report["recovery"]["road_only"]
                       or not report["recovery"]["fully_feasible"] or report["readiness_after"]!=200):
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
