"""Recovery preview boundaries and stale-compute protection."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.api.dispatch import ReoptimizationPreview
from app.services import reoptimization
from test_execution import setup_release, command
from test_planning import workspace
from test_dispatch import seed


def now():
    return datetime(2026,12,1,5,30,tzinfo=timezone.utc)


def body():
    return ReoptimizationPreview(vehicle_id="V1",restart_delay_minutes=10,
        remaining_shift_minutes=120,confirm_depot_restart=True)


def test_pending_selection(workspace):
    from app.services import auth
    _,ha,_,_=workspace
    owner=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    _,source,result=seed(owner)
    for oid in ("B","C","D"):
        source["orders"].append(dict(source["orders"][0],id=oid,latest_seconds=5000))
    snapshot={"request":source}
    route=result["routes"][0]
    progress={"stops":[{"order_id":oid,"status":status} for oid,status in
                       zip(("A","B","C","D"),("delivered","pending","failed","skipped"))]}
    release={"delivery_date":"2026-12-01","shift_start":"06:00"}
    before=deepcopy(snapshot)
    request,restart=reoptimization.build_request(release,snapshot,route,progress,body(),now())
    assert [o.id for o in request.orders]==["B"]
    assert request.orders[0].latest_seconds==5000
    assert request.solver_config.earliest_departure_seconds==2400
    assert request.solver_config.latest_departure_seconds==2400
    assert request.vehicles[0].max_shift_seconds==7200
    assert snapshot==before
    progress["stops"][0]["status"]="arrived"
    with pytest.raises(HTTPException) as exc:
        reoptimization.build_request(release,snapshot,route,progress,body(),now())
    assert exc.value.status_code==409


def test_preview_api_stale_and_permissions(workspace,monkeypatch):
    import app.api.dispatch as endpoint_module
    client,ha,hv,hb,first,_,_,release,_,url,route=setup_release(workspace)
    hd={"Authorization":"Bearer "+first}
    monkeypatch.setattr(reoptimization,"clock",now)
    payload=body().model_dump()
    path=url+"/reoptimization-preview"
    assert client.post(path,json=payload,headers=hv).status_code==403
    assert client.post(path,json=payload,headers=hb).status_code==404
    assert client.post(path,json=payload,headers=hd).status_code==401
    assert client.post(path,json={**payload,"confirm_depot_restart":False},headers=ha).status_code==422
    calls=[]
    class Result:
        def model_dump(self,mode):
            return {"feasible":False,"matrix_source":"fallback","warnings":["offline"],"routes":[]}
    async def fake(request,*args,**kwargs):
        calls.append((request,kwargs))
        return Result()
    monkeypatch.setattr(endpoint_module,"_optimize",fake)
    before=client.get(url+"/progress",headers=ha).json()
    response=client.post(path,json=payload,headers=ha)
    assert response.status_code==200,response.text
    assert response.json()["advisory_only"] and not response.json()["candidate_found"]
    assert response.json()["candidate"] is None
    assert calls[0][1]["persist"] is False
    assert client.get(url,headers=ha).json()==release
    assert client.get(url+"/progress",headers=ha).json()==before
    async def changed(request,*args,**kwargs):
        # TestClient is synchronous; call from a worker thread, not its own ASGI loop.
        response=await asyncio.to_thread(client.post,route+"/events",headers=hd,json=command("delivered"))
        assert response.status_code==201,response.text
        return Result()
    monkeypatch.setattr(endpoint_module,"_optimize",changed)
    assert client.post(path,json=payload,headers=ha).status_code==409
    assert client.post(path,json=payload,headers=ha).status_code==409


def test_positive_recovery_uses_real_solver_and_quota(workspace,monkeypatch):
    """Real solver/scheduling/eligibility with synthetic asymmetric road fixtures."""
    import numpy as np
    from app.api import routes
    from app.main import app
    from app.services.osrm import MatrixResult

    client,ha,_,_,_,_,_,release,_,url,_=setup_release(workspace)
    monkeypatch.setattr(reoptimization,"clock",now)
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE","thread")
    calls=[]
    async def matrices(coords,base_url):
        calls.append(list(coords))
        assert len(coords)==2
        return MatrixResult(np.array([[0.,120.],[180.,0.]]),
                            np.array([[0.,1000.],[1600.,0.]]),"osrm")
    async def geometry(coords,base_url):
        return [list(point) for point in coords],"osrm"
    monkeypatch.setattr(routes,"fetch_route_geometry_ex",geometry)
    monkeypatch.setitem(app.dependency_overrides,routes.get_matrix_provider,lambda:matrices)
    monkeypatch.setitem(app.dependency_overrides,routes.get_osrm_base_url,lambda:"http://fixture.invalid")
    history=client.get("/api/v1/runs",headers=ha).json()
    initial=client.get("/api/v1/subscription",headers=ha).json()
    progress=client.get(url+"/progress",headers=ha).json()
    response=client.post(url+"/reoptimization-preview",headers=ha,json=body().model_dump())
    assert response.status_code==200,response.text
    preview=response.json()
    assert preview["candidate_found"],preview
    assert preview["advisory_only"] and preview["matrix_source"]=="osrm"
    assert preview["candidate"]["stop_ids"]==["A"]
    assert preview["candidate"]["distance_km"]==pytest.approx(2.6)
    assert preview["candidate"]["duration_seconds"]==pytest.approx(360)
    assert preview["candidate"]["stops"][0]["arrival_seconds"]==pytest.approx(2520)
    assert len(calls)==1
    assert client.get(url,headers=ha).json()==release
    assert client.get(url+"/progress",headers=ha).json()==progress
    assert client.get("/api/v1/runs",headers=ha).json()==history
    final=client.get("/api/v1/subscription",headers=ha).json()
    assert final["optimization_attempts"]==initial["optimization_attempts"]+1
