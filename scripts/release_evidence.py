"""Exact-revision GitHub Actions evidence gate for a private source candidate.

Run in a trusted GitHub Actions workflow with actions:read and contents:read.
A successful gate is automated-test evidence, never human launch approval.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

REQUIRED = {
    "mvp-tests.yml": {"pytest", "optional-cvrp-comparison"},
    "postgres-storage.yml": {"postgres-storage"},
    "container-integration.yml": {"container-http"},
    "production-acceptance.yml": {"production-https"},
}


def api(path):
    return json.loads(subprocess.check_output(["gh","api",path],text=True))


def collect(repository,sha,fetch=api):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",repository):
        raise ValueError("Invalid repository")
    if not re.fullmatch(r"[0-9a-f]{40}",sha):
        raise ValueError("Full commit SHA required")
    prefix=f"repos/{repository}"
    if fetch(prefix+"/git/ref/heads/main")["object"]["sha"]!=sha:
        raise ValueError("Candidate must be the current main revision")
    evidence=[]
    for workflow,required in REQUIRED.items():
        result=fetch(prefix+f"/actions/workflows/{workflow}/runs?branch=main&event=push&head_sha={sha}&per_page=100")
        candidates=[r for r in result["workflow_runs"]
                    if r.get("head_sha")==sha and r.get("head_branch")=="main"
                    and r.get("event")=="push"
                    and r.get("head_repository",{}).get("full_name")==repository]
        if not candidates:
            raise ValueError("Missing exact-main push evidence: "+workflow)
        run=max(candidates,key=lambda r:r["id"])
        if run.get("status")!="completed" or run.get("conclusion")!="success":
            raise ValueError("Latest workflow run not successful: "+workflow)
        jobs=fetch(prefix+f"/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")
        if jobs["total_count"]!=len(jobs["jobs"]):
            raise ValueError("Job list incomplete: "+workflow)
        for name in sorted(required):
            matched=[j for j in jobs["jobs"] if j.get("name")==name]
            if len(matched)!=1 or matched[0].get("status")!="completed" or matched[0].get("conclusion")!="success":
                raise ValueError("Required job not successful: "+workflow+"/"+name)
        evidence.append({"workflow":workflow,"run_id":run["id"],
                         "run_attempt":run.get("run_attempt"),"jobs":sorted(required)})
    if fetch(prefix+"/git/ref/heads/main")["object"]["sha"]!=sha:
        raise ValueError("Main advanced during evidence collection")
    return {"format_version":1,"repository":repository,"commit":sha,
            "automated_gate":"passed","workflows":evidence,
            "launch_approved":False,"human_gates":"not evaluated"}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    if os.environ.get("GITHUB_REF")!="refs/heads/main":
        p.error("Run on main only")
    try:
        result=collect(os.environ["GITHUB_REPOSITORY"],os.environ["GITHUB_SHA"])
        args.output.parent.mkdir(parents=True,exist_ok=True)
        with args.output.open("x",encoding="utf-8") as stream:
            json.dump(result,stream,indent=2)
            stream.write("\n")
    except (ValueError,KeyError,OSError,subprocess.CalledProcessError) as exc:
        p.exit(1,"Release evidence gate failed: "+str(exc)+"\n")


if __name__=="__main__":
    main()
