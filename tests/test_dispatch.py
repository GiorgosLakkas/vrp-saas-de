"""Dispatch release API and persisted snapshot contract."""
from copy import deepcopy
import json

import pytest
from fastapi import HTTPException

from app import db
from app.api.routes import OptimizationRequest, OptimizationResponse, RouteOut, StopDetail, BREAK_REVIEW_ADVISORY
from app.api.dispatch import DispatchRelease
from app.services import auth, dispatch, planning, storage
from test_planning import workspace


def seed(owner, *, warning=False):
    request=OptimizationRequest.model_validate({
        "scenario_name":"Daily","depot":{"lat":48.13,"lon":11.58},
        "vehicles":[{"id":"V1","capacity":10,"max_shift_seconds":28800}],
        "orders":[{"id":"A","lat":48.14,"lon":11.59,"demand":3,"service_seconds":60}]
    })
    payload=request.model_dump(mode="json")
    saved=planning.create_scenario(owner,"Daily",payload)
    stop=StopDetail(id="A",sequence=1,lat=48.14,lon=11.59,demand=3,service_seconds=60,
                    arrival_seconds=120,start_service_seconds=120,wait_seconds=0,
                    departure_seconds=180,late_seconds=0,cumulative_load=3)
    route=RouteOut(vehicle_id="V1",stop_ids=["A"],total_load=3,total_distance_km=3,
                   total_duration_seconds=300,depot_return_seconds=300,stops_detail=[stop],
                   geometry=[[11.58,48.13],[11.59,48.14],[11.58,48.13]],geometry_source="osrm",
                   driving_seconds=240,service_seconds=60)
    response=OptimizationResponse(feasible=True,initial_distance_km=3,optimized_distance_km=3,
                    savings_percent=0,solve_time_ms=1,routes=[route],served_orders_count=1,
                    served_distance_km=3,matrix_source="osrm",geometry_source="osrm").model_dump(mode="json")
    if warning:
        response["warnings"]=[BREAK_REVIEW_ADVISORY]
        route=response["routes"][0]
        route["break_seconds"]=1800
        route["break_events"]=[{"start_seconds":180,"end_seconds":1980,"duration_seconds":1800}]
        route["total_duration_seconds"]=2100
        route["depot_return_seconds"]=2100
    run=db.add_run("Daily",payload,response,organization_id=owner)
    command={"source_run_id":run,"scenario_id":saved["id"],"scenario_revision":1,
             "delivery_date":"2026-12-01","shift_start":"06:00","request_key":"test-release-key-001"}
    return command,payload,response


def test_release_api(workspace,monkeypatch):
    client,ha,hv,hb=workspace
    actor=auth.authenticate(ha["Authorization"].split()[1])
    command,payload,response=seed(actor.organization_id)
    base="/api/v1/dispatches"
    assert client.get(base).status_code==401
    assert client.post(base,json=command,headers=hv).status_code==403
    assert client.post(base,json=command,headers=hb).status_code==404
    assert client.post(base,json={**command,"snapshot":response},headers=ha).status_code==422
    assert client.post(base,json={**command,"shift_start":"25:00"},headers=ha).status_code==422
    result=client.post(base,json=command,headers=ha)
    assert result.status_code==201,result.text
    item=result.json()
    url=base+"/"+item["id"]
    assert item["revision"]==1 and item["status"]=="released"
    assert item["snapshot"]["response"]==response
    assert item["approved_by"]==actor.account_id
    assert client.post(base,json=command,headers=ha).json()==item
    assert client.post(base,json={**command,"shift_start":"07:00"},headers=ha).status_code==409
    assert client.post(base,json={**command,"request_key":"test-release-key-002"},headers=ha).status_code==409
    assert client.get(base,headers=hb).json()==[]
    assert client.get(url,headers=hb).status_code==404
    assert client.get(url,headers=hv).json()==item
    assert "snapshot" not in client.get(base,headers=ha).json()[0]
    planning.update_scenario(actor.organization_id,command["scenario_id"],1,"Daily",payload)
    assert client.get(url,headers=ha).json()==item
    assert client.post(url+"/cancel",json={"revision":1},headers=hb).status_code==404
    assert client.post(url+"/cancel",json={"revision":1},headers=hv).status_code==403
    assert client.post(url+"/cancel",json={"revision":2},headers=ha).status_code==409
    cancelled=client.post(url+"/cancel",json={"revision":1},headers=ha).json()
    assert cancelled["status"]=="cancelled" and cancelled["revision"]==2
    assert cancelled["snapshot"]==item["snapshot"]
    assert client.post(base,json=command,headers=ha).json()==cancelled
    assert client.post(base,json={**command,"request_key":"test-release-key-003"},headers=ha).status_code==409
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","local")
    assert client.get(base).status_code==403


@pytest.mark.parametrize("patch",[
    {"matrix_source":"fallback"},{"geometry_source":"straight_line"},{"warnings":["patched"]},
    {"feasible":False},{"served_routes_feasible":False},{"unassigned_orders_count":1},
    {"served_orders_count":0},{"routes":[]}
])
def test_ineligible_results(workspace,patch):
    client,ha,_,_=workspace
    actor=auth.authenticate(ha["Authorization"].split()[1])
    command,payload,response=seed(actor.organization_id)
    response.update(patch)
    run=db.add_run("Daily",payload,response,organization_id=actor.organization_id)
    assert client.post("/api/v1/dispatches",json={**command,"source_run_id":run},headers=ha).status_code==409


def test_break_review_and_plan_mismatch(workspace):
    client,ha,_,_=workspace
    actor=auth.authenticate(ha["Authorization"].split()[1])
    command,payload,response=seed(actor.organization_id,warning=True)
    base="/api/v1/dispatches"
    assert client.post(base,json=command,headers=ha).status_code==409
    changed=deepcopy(payload)
    changed["orders"][0]["demand"]=4
    planning.update_scenario(actor.organization_id,command["scenario_id"],1,"Daily",changed)
    assert client.post(base,json={**command,"scenario_revision":2,"break_reviewed":True},headers=ha).status_code==409
    planning.update_scenario(actor.organization_id,command["scenario_id"],2,"Daily",payload)
    result=client.post(base,json={**command,"scenario_revision":3,"break_reviewed":True},headers=ha)
    assert result.status_code==201,result.text
    assert result.json()["break_reviewed"] is True


def test_dispatch_preview_is_read_only_and_revalidates(workspace):
    client,ha,hv,hb=workspace
    actor=auth.authenticate(ha["Authorization"].split()[1])
    command,payload,response=seed(actor.organization_id,warning=True)
    source={key:command[key] for key in ("scenario_id","scenario_revision","source_run_id")}
    base="/api/v1/dispatches"
    assert client.post(base+"/preview",json=source,headers=hv).status_code==403
    assert client.post(base+"/preview",json=source,headers=hb).status_code==404
    result=client.post(base+"/preview",json=source,headers=ha)
    assert result.status_code==200,result.text
    assert result.json()["break_review_required"] is True
    assert result.json()["snapshot"]["response"]==response
    assert client.get(base,headers=ha).json()==[]
    planning.update_scenario(actor.organization_id,command["scenario_id"],1,"Daily",payload)
    assert client.post(base+"/preview",json=source,headers=ha).status_code==409
    assert client.post(base,json={**command,"break_reviewed":True},headers=ha).status_code==409
