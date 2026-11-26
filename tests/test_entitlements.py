"""Commercial admission contracts: meter attempts, never tenant-supplied identity."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import auth, entitlements
from app.api import routes


@pytest.mark.parametrize("store",["memory","durable"])
def test_compute_attempts_on_all_api_paths(tmp_path,monkeypatch,store):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL",raising=False)
    monkeypatch.setenv("DATABASE_PATH",str(tmp_path/"usage.db"))
    monkeypatch.setenv("ROUTEPILOT_DEPLOYMENT_MODE","development")
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","required")
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE","isolated")
    monkeypatch.setenv("ROUTEPILOT_JOB_STORE",store)
    monkeypatch.setenv("OSRM_BASE_URL","")
    a=auth.create_organization("A")
    b=auth.create_organization("B")
    def headers(owner,role):
        _,token=auth.issue_key(auth.create_account(owner,role,role))
        return {"Authorization":"Bearer "+token}
    ha,hb,hv=headers(a,"dispatcher"),headers(b,"dispatcher"),headers(a,"viewer")
    entitlements.set_plan(a,"starter")
    monkeypatch.setitem(entitlements.PLANS,"starter",entitlements.Plan(60,5,3))
    # Force an inexpensive runtime failure. Failed validated attempts count.
    async def fail(*args,**kwargs):
        from fastapi import HTTPException
        raise HTTPException(503,"synthetic runtime failure")
    monkeypatch.setattr(routes,"_optimize",fail)
    # Durable manager binds _optimize imported into app.main.
    import app.main as main
    monkeypatch.setattr(main,"_optimize",fail)
    with TestClient(app) as client:
        path="/api/v1/subscription"
        assert client.get(path).status_code==401
        assert client.get(path,headers=hv).json()["remaining_attempts"]==3
        assert client.post(path,json={"plan":"scale"},headers=ha).status_code==405
        demo=client.get("/api/v1/demo-scenario",headers=ha).json()
        payload={**demo,"orders":demo["orders"][:1]}
        oversized={**demo,"orders":demo["orders"]+[dict(demo["orders"][0],id="extra")]}
        assert client.post("/api/v1/optimize",json=oversized,headers=ha).status_code==403
        assert client.post("/api/v1/optimize",json=payload,headers=hv).status_code==403
        assert client.post("/api/v1/optimize",json={},headers=ha).status_code==422
        assert client.get(path,headers=ha).json()["remaining_attempts"]==3
        assert client.post("/api/v1/optimize",json=payload,headers=ha).status_code==503
        job=client.post("/api/v1/optimization-jobs",json=payload,headers=ha)
        assert job.status_code==202,job.text
        job_path="/api/v1/optimization-jobs/"+job.json()["id"]
        assert client.get(job_path,headers=hb).status_code==404
        import time
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            status=client.get(job_path,headers=ha).json()["status"]
            if status=="failed":
                break
            time.sleep(.05)
        assert status=="failed"
        assert client.get(path,headers=ha).json()["optimization_attempts"]==2
        evaluation={"scenario":payload,"routes":[{"vehicle_id":payload["vehicles"][0]["id"],"stop_ids":[payload["orders"][0]["id"]]}]}
        invalid={**evaluation,"routes":[]}
        assert client.post("/api/v1/evaluate-routes",json=invalid,headers=ha).status_code==422
        assert client.get(path,headers=ha).json()["remaining_attempts"]==1
        response=client.post("/api/v1/evaluate-routes",json=evaluation,headers=ha)
        assert response.status_code==200,response.text
        used=client.get(path,headers=ha).json()
        assert used["evaluation_attempts"]==1 and used["remaining_attempts"]==0
        for endpoint,data in (("optimize",payload),("optimization-jobs",payload),("evaluate-routes",evaluation)):
            assert client.post("/api/v1/"+endpoint,json=data,headers=ha).status_code==429
        assert client.get(path,headers=hb).json()["remaining_attempts"]==2000
        assert client.get(path,headers=ha).json()==used
