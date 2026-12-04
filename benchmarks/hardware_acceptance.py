"""Opt-in disposable Upper Bavaria hardware acceptance campaign (Linux/WSL2).

Uses existing real-road and authenticated load harnesses. Never run in a
customer checkout or against a production Docker daemon. No customer data.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
SIZES=(25,60,100,250)
LATENCY_TARGETS={25:30,60:60,100:90,250:120}
COMPOSE=["docker","compose","-f","docker-compose.yml","-f","tests/integration/compose.yml","--profile","routing"]


def dump(path,value):
    path.write_text(json.dumps(value,indent=2,allow_nan=False)+"\n",encoding="utf-8")


def meminfo(path=Path("/proc/meminfo")):
    values={}
    for line in path.read_text().splitlines():
        key,_,rest=line.partition(":")
        if key in ("MemTotal","MemAvailable","SwapTotal","SwapFree"):
            match=re.fullmatch(r"\s*(\d+)\s+kB\s*",rest)
            if not match:
                raise ValueError("Unexpected memory unit")
            values[key]=int(match[1])/1024
    if set(values)!={"MemTotal","MemAvailable","SwapTotal","SwapFree"}:
        raise ValueError("Missing memory metrics")
    return values


def resource_sample(root):
    memory=meminfo()
    return {"available_mib":memory["MemAvailable"],
            "swap_used_mib":memory["SwapTotal"]-memory["SwapFree"],
            "checkout_free_gib":shutil.disk_usage(root).free/1024**3}


def validate_resources(memory, docker_memory_bytes, free_bytes):
    """Provisional safety floors, not a capacity measurement."""
    if memory["MemTotal"] < 7000 or memory["MemAvailable"] < 4096:
        raise RuntimeError("Insufficient available Linux memory for this initial campaign")
    if type(docker_memory_bytes) is not int or docker_memory_bytes < 7000 * 1024**2:
        raise RuntimeError("Docker must report at least 7000 MiB memory for this initial campaign")
    if free_bytes < 35 * 1024**3:
        raise RuntimeError("At least 35 GiB free checkout storage required for this trial")


def preflight(root,env):
    if platform.system()!="Linux":
        raise RuntimeError("Run on Linux or inside WSL2, not native Windows")
    if (root/".env").exists() or (root/"osrm-data").exists():
        raise RuntimeError("Use a fresh dedicated checkout without .env or osrm-data")
    if sys.version_info < (3, 11):
        raise RuntimeError("Python 3.11 or newer required")
    if any(not shutil.which(name) for name in ("docker", "git", "curl")):
        raise RuntimeError("Docker Engine/Compose, Git and curl required")
    if any(importlib.util.find_spec(name) is None for name in ("httpx", "numpy")):
        raise RuntimeError("Install httpx and numpy in the dedicated Python environment")
    if not (root/"tests/integration/compose.yml").is_file():
        raise RuntimeError("Integration Compose overlay missing")
    def checked(*args):
        return subprocess.check_output(args,cwd=root,env=env,text=True,timeout=30).strip()
    if checked("git","status","--porcelain"):
        raise RuntimeError("Dedicated checkout must be clean")
    context=checked("docker","context","inspect","--format","{{.Endpoints.docker.Host}}")
    if not context.startswith("unix://"):
        raise RuntimeError("Use a local disposable Docker daemon")
    docker=json.loads(checked("docker","info","--format","{{json .}}"))
    if docker.get("OSType")!="linux":
        raise RuntimeError("Linux containers required")
    if checked("docker","ps","-aq","--filter","label=com.docker.compose.project="+env["COMPOSE_PROJECT_NAME"]):
        raise RuntimeError("Disposable project already exists")
    for port in (5000,8000):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1",port))
            except OSError as exc:
                raise RuntimeError("Required loopback port already occupied: "+str(port)) from exc
    memory=meminfo()
    validate_resources(memory, docker.get("MemTotal"), shutil.disk_usage(root).free)
    return {"revision":checked("git","rev-parse","HEAD"),
            "platform":platform.platform(),"machine":platform.machine(),
            "python":platform.python_version(),"logical_cpus":os.cpu_count(),
            "linux_memory_mib":memory["MemTotal"],"initial_available_mib":memory["MemAvailable"],
            "docker_memory_mib":docker["MemTotal"]/1024**2,
            "docker_cpus":docker["NCPU"],"docker_version":docker["ServerVersion"],
            "compose_version":checked("docker","compose","version","--short"),
            "checkout_free_gib":shutil.disk_usage(root).free/1024**3}


def assess(demo,load,samples,*,requests):
    """Provisional engineering gate, not hardware certification or SLA."""
    issues=[]
    expected={(n,c) for n in SIZES for c in (1,2)}
    rows=load.get("summary",[])
    actual=[(r.get("orders"),r.get("concurrency")) for r in rows]
    if set(actual)!=expected or len(actual)!=len(expected):
        issues.append("load_workload_incomplete")
    for row in rows:
        n,c=row.get("orders"),row.get("concurrency")
        if n not in LATENCY_TARGETS or c not in (1,2):
            continue
        if any(row.get(k)!=requests for k in ("attempts","valid","fully_feasible","road_only")):
            issues.append(f"load_{n}_{c}_coverage")
        latency=row.get("p95_all_seconds")
        if not isinstance(latency,(int,float)) or not math.isfinite(latency) or latency>LATENCY_TARGETS[n]:
            issues.append(f"load_{n}_{c}_latency")
    demo_rows=demo.get("requests",[])
    if len(demo_rows)!=3 or {r.get("index") for r in demo_rows}!={0,1,2}:
        issues.append("demo_workload_incomplete")
    for r in demo_rows:
        seconds=r.get("seconds")
        if (r.get("outcome")!="valid" or not r.get("fully_feasible") or r.get("served")!=60
                or not (r.get("road_only") or r.get("road_with_break_review"))
                or not isinstance(seconds,(int,float)) or not math.isfinite(seconds)
                or seconds>60 or r.get("performance") is None or "queue_ms" not in r):
            issues.append("demo_invalid_or_slow")
    for report in (demo,load):
        recovery=report.get("recovery",{})
        if report.get("readiness_after")!=200 or recovery.get("outcome")!="valid" or not recovery.get("fully_feasible") or not recovery.get("road_only"):
            issues.append("recovery_failed")
        if not any(all(s.get("services",{}).get(k) is not None for k in ("api","postgres","osrm"))
                   for s in report.get("resource_samples",[])):
            issues.append("container_metrics_missing")
    if not samples or any(s.get("available_mib") is None for s in samples):
        issues.append("host_metrics_missing")
    else:
        if min(s["available_mib"] for s in samples)<1024:
            issues.append("low_sampled_memory_headroom")
        if min(s["checkout_free_gib"] for s in samples)<10:
            issues.append("low_sampled_disk_headroom")
    return {"passed":not issues,"issues":sorted(set(issues)),
            "latency_targets_seconds":LATENCY_TARGETS,"demo_target_seconds":60,
            "minimum_sampled_available_mib":1024,"minimum_sampled_checkout_free_gib":10,
            "limitations":["Small closed-loop sample; nearest-rank p95 is not a robust percentile estimate.",
                           "Sampled Linux memory and checkout filesystem, not exact peaks or Docker-host disk usage.",
                           "No actual customer addresses, traffic, TLS/browser latency or legal certification."]}


def run_stage(root,env,out,name,command,timeout):
    start=time.monotonic()
    try:
        # Logs are local diagnostic files, not a published report. The existing
        # test clients never print successful credential issuance responses.
        with (out/(name+".log")).open("w",encoding="utf-8") as log:
            result=subprocess.run(command,cwd=root,env=env,stdout=log,stderr=subprocess.STDOUT,timeout=timeout)
        code=result.returncode
    except subprocess.TimeoutExpired:
        code=124
    result={"stage":name,"exit_code":code,"seconds":time.monotonic()-start}
    print(name,code,round(result["seconds"],1),"seconds",flush=True)
    return result


def file_sha(path):
    digest=hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda:stream.read(1024*1024),b""):
            digest.update(block)
    return digest.hexdigest()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-disposable-local-host",required=True,action="store_true")
    parser.add_argument("--preflight-only",action="store_true",
                        help="Check local prerequisites without downloads, containers or reports on disk")
    parser.add_argument("--osrm-image",help="Required for campaign: explicit OSRM tag or verified digest")
    parser.add_argument("--requests",type=int,default=4,choices=(2,4,8))
    args=parser.parse_args()
    if not args.preflight_only and not args.osrm_image:
        parser.error("--osrm-image required for the full campaign")
    if args.osrm_image and not re.fullmatch(r"ghcr\.io/project-osrm/osrm-backend(?::[A-Za-z0-9._-]+|@sha256:[a-f0-9]{64})",args.osrm_image):
        parser.error("Use an explicit official OSRM image tag or digest")
    env={k:v for k,v in os.environ.items() if not k.startswith(("ROUTEPILOT_","COMPOSE_","OSRM_","DOCKER_HOST","DOCKER_CONTEXT")) and k!="DATABASE_PATH"}
    env.update(COMPOSE_PROJECT_NAME="routepilot-load-hw-"+uuid4().hex[:12],OSRM_IMAGE=args.osrm_image or "",
               ROUTEPILOT_DEPLOYMENT_MODE="development",ROUTEPILOT_PUBLIC_ORIGIN="http://localhost:8000",
               PHOTON_BASE_URL="http://127.0.0.1:9/",CORS_ALLOWED_ORIGINS="")
    # Do not silently switch a configured remote Docker endpoint to local.
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        parser.error("Unset Docker endpoint overrides; verify a disposable local context")
    try:
        meta=preflight(ROOT,env)
    except (RuntimeError,OSError,ValueError,subprocess.SubprocessError,KeyError) as exc:
        # Avoid dumping Docker commands or environment details on failure.
        detail = str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__
        print(json.dumps({"preflight":"failed","reason":detail,"launch_approved":False}),file=sys.stderr)
        return 1
    if args.preflight_only:
        print(json.dumps({"preflight":"passed","host":meta,"launch_approved":False,
                          "limitations":"Prerequisites only; manually verify Windows host disk, Docker storage, battery and cooling. No graph or workload measured."},indent=2))
        return 0
    out=ROOT/"reports"/"sprint19c"/env["COMPOSE_PROJECT_NAME"]
    out.mkdir(parents=True,exist_ok=False)
    report={"schema_version":1,"started_at":datetime.now(timezone.utc).isoformat(),
            "host":meta,"region":"oberbayern","osrm_image_requested":args.osrm_image,"stages":[]}
    samples=[]
    stop=threading.Event()
    started=time.monotonic()
    def monitor():
        while not stop.is_set():
            try:
                row=resource_sample(ROOT)
            except (OSError,ValueError):
                row={"available_mib":None}
            samples.append({"elapsed_seconds":time.monotonic()-started,**row})
            stop.wait(2)
    thread=threading.Thread(target=monitor,daemon=True)
    thread.start()
    def stage(name,command,timeout,required=True):
        result=run_stage(ROOT,env,out,name,command,timeout)
        report["stages"].append(result)
        dump(out/"campaign.json",report)
        if required and result["exit_code"]:
            raise RuntimeError("Stage failed: "+name)
    try:
        stage("prepare",["bash","scripts/setup_osrm.sh","oberbayern"],3600)
        pbf=ROOT/"osrm-data"/"routepilot.osm.pbf"
        report["pbf_sha256"]=file_sha(pbf)
        report["pbf_bytes"]=pbf.stat().st_size
        report["graph_bytes"]=sum(p.stat().st_size for p in pbf.parent.glob("routepilot.osrm*") if p.is_file())
        report["osrm_image_digests"]=json.loads(subprocess.check_output(
            ["docker","image","inspect",args.osrm_image,"--format","{{json .RepoDigests}}"],
            cwd=ROOT,env=env,text=True,timeout=30))
        stage("stack",COMPOSE+["up","-d","--build","--wait","--wait-timeout","240"],1800)
        stage("matrices",[sys.executable,"-m","benchmarks.real_road","--confirm-disposable-local-osrm",
                          "--pbf",str(pbf),"--output",str(out/"matrices.json")],600)
        base=[sys.executable,"tests/integration/sustained_load.py","--graph","bavaria","--budget","30","--strict"]
        stage("demo",base+["--demo-repeat","--orders","60","--concurrency","1","--requests","3",
                           "--output",str(out/"demo.json")],900,required=False)
        stage("load",base+["--orders",*map(str,SIZES),"--concurrency","1","2","--requests",str(args.requests),
                           "--output",str(out/"load.json")],7200,required=False)
        if (out/"demo.json").exists() and (out/"load.json").exists():
            report["assessment"]=assess(json.loads((out/"demo.json").read_text()),
                                        json.loads((out/"load.json").read_text()),list(samples),requests=args.requests)
        else:
            report["assessment"]={"passed":False,"issues":["benchmark_report_missing"]}
    except (RuntimeError,OSError,ValueError,subprocess.SubprocessError) as exc:
        report["assessment"]={"passed":False,"issues":[type(exc).__name__]}
        print(str(exc),file=sys.stderr)
    finally:
        try:
            stage("cleanup",COMPOSE+["down","-v","--remove-orphans"],180,required=False)
        except (OSError,RuntimeError,subprocess.SubprocessError):
            report["stages"].append({"stage":"cleanup","exit_code":1})
        stop.set()
        thread.join(timeout=5)
        report["host_samples"]=samples
        report.setdefault("assessment",{"passed":False,"issues":["interrupted"]})
        if any(s["exit_code"] for s in report["stages"]):
            report["assessment"]["passed"]=False
            report["assessment"]["issues"].append("one_or_more_stages_failed")
        dump(out/"campaign.json",report)
        print("Private local report:",out/"campaign.json",flush=True)
    return 0 if report["assessment"]["passed"] else 1


if __name__=="__main__":
    raise SystemExit(main())
