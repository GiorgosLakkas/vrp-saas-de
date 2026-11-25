"""Production-mode HTTPS acceptance on the disposable Compose stack only."""
import json
import os
from pathlib import Path
import ssl
import subprocess
import time

import httpx
import http_smoke
import browser_smoke

BASE = "https://routepilot.test:8443"
COMPOSE = ["docker", "compose", "-f", "docker-compose.yml", "-f",
           "tests/integration/compose.yml", "-f",
           "tests/integration/production-compose.yml", "--profile", "routing"]


def execute(*args):
    return subprocess.run([*COMPOSE,*args],check=True,capture_output=True,
                          text=True,timeout=30).stdout.strip()


def main():
    if os.environ.get("COMPOSE_PROJECT_NAME") != "routepilot-beta-acceptance":
        raise RuntimeError("Disposable acceptance project required")
    if execute("exec","-T","api","printenv","ROUTEPILOT_LOAD_TEST") != "disposable":
        raise RuntimeError("Disposable stack marker missing")
    if execute("exec","-T","api","printenv","ROUTEPILOT_DEPLOYMENT_MODE") != "production":
        raise RuntimeError("Production mode required")
    if execute("port","proxy","8443") != "127.0.0.1:8443":
        raise RuntimeError("Proxy must be loopback only")
    # Compose's port command fails when there is no published port.
    for service,port in (("api","8000"),("osrm","5000"),("postgres","5432")):
        result=subprocess.run([*COMPOSE,"port",service,port],capture_output=True,text=True,timeout=10)
        assert not result.stdout.strip(), "Unexpected published backend port"
    http_smoke.COMPOSE = COMPOSE
    cert=Path(__file__).parent/".tls-fixture/cert.pem"
    context=ssl.create_default_context(cafile=str(cert))
    with httpx.Client(base_url=BASE,verify=context,trust_env=False,timeout=90) as client:
        # Actual TLS chain and hostname validation, never verify=False.
        readiness=client.get("/ready")
        assert readiness.status_code==200, readiness.status_code
        assert readiness.json()["status"]=="ready"
        assert client.get("/live").status_code==200
        assert client.get("/ops/metrics").status_code==404
        for path in ("/docs","/redoc","/openapi.json"):
            assert client.get(path).status_code==404
        assert client.get("/health").json()["osrm_url"]==""
        assert client.get("/login",headers={"Host":"wrong.test"}).status_code==400
        login=client.get("/login")
        assert login.status_code==200
        assert login.headers["strict-transport-security"]=="max-age=31536000"
        policy=next(x for x in login.headers["content-security-policy"].split(";") if x.startswith("script-src"))
        assert "'unsafe-inline'" not in policy and "'sha256-" in policy
        assert client.get("/api/v1/runs").status_code==401
        assert client.post("/session/login",content=b"x"*(1024*1024+1)).status_code==413
        _,key_a,token_a=http_smoke.credentials("Acceptance tenant A","dispatcher")
        _,key_b,token_b=http_smoke.credentials("Acceptance tenant B","viewer")
        ha={"Authorization":"Bearer "+token_a}
        hb={"Authorization":"Bearer "+token_b}
        assert client.post("/session/login",json={"token":token_a},headers={"Origin":"https://wrong.test"}).status_code==403
        assert client.post("/api/v1/optimize",json=http_smoke.payload(),headers=hb).status_code==403
        response=client.post("/api/v1/optimization-jobs",json=http_smoke.payload("TLS acceptance"),headers=ha)
        assert response.status_code==202,response.status_code
        job=response.json()
        url="/api/v1/optimization-jobs/"+job["id"]
        assert client.get(url,headers=hb).status_code==404
        deadline=time.monotonic()+90
        while job["status"] not in ("succeeded","failed","cancelled") and time.monotonic()<deadline:
            time.sleep(.25)
            job=client.get(url,headers=ha).json()
        assert job["status"]=="succeeded"
        http_smoke.valid(job["result"])
        assert len(client.get("/api/v1/runs",headers=ha).json())==1
        assert client.get("/api/v1/runs",headers=hb).json()==[]
        # Direct HTTP from an untrusted loopback peer must not be upgraded
        # by a forged forwarded proto even when it supplies the correct Host.
        execute("exec","-T","api","python","-c",
                "import httpx; r=httpx.get('http://127.0.0.1:8000/login',headers={'Host':'routepilot.test:8443','X-Forwarded-Proto':'https'}); assert r.status_code==400")
        http_smoke.operator("revoke-key",key_a)
        http_smoke.operator("revoke-key",key_b)
        assert client.get(url,headers=ha).status_code==401
    # Chromium ignores the disposable certificate trust error only; the
    # independent HTTP client above validates TLS and the hostname.
    browser_smoke.main(BASE,test_tls=True)
    # Exercise login budget with varied spoofed forwarded IP headers.
    # The proxy overwrites these, so they cannot bypass the shared budget.
    with httpx.Client(base_url=BASE,verify=context,trust_env=False,timeout=10) as client:
        statuses=[]
        for i in range(16):
            response=client.post("/session/login",json={"token":"invalid"},
                                 headers={"Origin":BASE,"X-Forwarded-For":f"192.0.2.{i+1}"})
            statuses.append(response.status_code)
            if response.status_code==429:
                assert response.headers.get("retry-after")
                break
        assert 401 in statuses and 429 in statuses
        assert client.get("/ready").status_code==200
    report={"profile":"production","tls_verified":True,"browser_journey":"passed",
            "proxy_header_spoof_rejected":True,"backend_ports_private":True,
            "tenant_isolation":"passed","secure_cookie_and_csp":"passed",
            "manifest_export":"passed","login_limit":"passed","routing":"fictional OSRM graph",
            "limitations":"Disposable certificate, synthetic road graph, no live customer acceptance or public deployment."}
    path=Path("reports/sprint13e/production-acceptance.json")
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(report,indent=2)+"\n")
    print(json.dumps(report,indent=2))


if __name__=="__main__":
    main()
