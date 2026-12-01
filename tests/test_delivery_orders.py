"""Dated booking lifecycle, tenant boundaries, and immutable snapshots."""
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services import delivery_orders
from test_planning import workspace
from test_customers import PAYLOAD

BASE="/api/v1/delivery-orders"
DAY="2026-12-01"


def test_delivery_order_lifecycle(workspace,monkeypatch):
    client,ha,hv,hb=workspace
    c=client.post("/api/v1/customers",json=PAYLOAD,headers=ha).json()
    other=client.post("/api/v1/customers",json=PAYLOAD,headers=hb).json()
    body={"customer_id":c["id"],"reference":"ORD-1","delivery_date":DAY,
          "demand":4,"earliest_seconds":60,"latest_seconds":3600,"priority":7}
    path=BASE+"?delivery_date="+DAY
    assert client.get(path).status_code==401
    assert client.post(BASE,json=body,headers=hv).status_code==403
    assert client.post(BASE,json={**body,"customer_id":other["id"]},headers=ha).status_code==404
    assert client.post(BASE,json={**body,"latest_seconds":0},headers=ha).status_code==422
    assert client.post(BASE,json={**body,"status":"delivered"},headers=ha).status_code==422
    created=client.post(BASE,json=body,headers=ha)
    assert created.status_code==201,created.text
    item=created.json()
    assert item["status"]=="open" and item["service_seconds"]==PAYLOAD["service_seconds"]
    assert item["customer_address"]==PAYLOAD["address"] and item["revision"]==1
    assert client.get(path,headers=hv).json()==[item]
    assert client.get(path,headers=hb).json()==[]
    assert client.get(BASE+"?delivery_date=2026-12-02",headers=ha).json()==[]
    assert client.post(BASE,json=body,headers=ha).status_code==409
    url=BASE+"/"+item["id"]
    update={"delivery_date":"2026-12-02","demand":5,"revision":1}
    assert client.post(url,json=update,headers=hb).status_code==404
    assert client.post(url,json=update,headers=hv).status_code==403
    assert client.delete(url+"?revision=1",headers=ha).status_code==409
    customer_url="/api/v1/customers/"+c["id"]
    assert client.post(customer_url,json={**PAYLOAD,"address":"Changed address","lat":48.2,"revision":1},headers=ha).status_code==200
    assert client.delete(customer_url+"?revision=2",headers=ha).status_code==204
    assert client.get(path,headers=ha).json()==[item]
    updated=client.post(url,json=update,headers=ha)
    assert updated.status_code==200,updated.text
    result=updated.json()
    assert result["customer_address"]==PAYLOAD["address"] and result["lat"]==PAYLOAD["lat"]
    assert result["service_seconds"]==item["service_seconds"] and result["revision"]==2
    assert client.post(url,json=update,headers=ha).status_code==409
    assert client.get(path,headers=ha).json()==[]
    assert client.post(url+"/cancel",json={"revision":1},headers=ha).status_code==409
    cancelled=client.post(url+"/cancel",json={"revision":2},headers=ha)
    assert cancelled.status_code==200,cancelled.text
    assert cancelled.json()["status"]=="cancelled"
    assert client.post(url,json={**update,"revision":3},headers=ha).status_code==409
    assert client.delete(url+"?revision=3",headers=ha).status_code==204
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","local")
    assert client.get(path).status_code==403


def test_daily_limit(workspace,monkeypatch):
    client,ha,_,_=workspace
    c=client.post("/api/v1/customers",json=PAYLOAD,headers=ha).json()
    body={"customer_id":c["id"],"reference":"A","delivery_date":DAY,"demand":1}
    monkeypatch.setattr(delivery_orders,"MAX_PER_DATE",1)
    assert client.post(BASE,json=body,headers=ha).status_code==201
    assert client.post(BASE,json={**body,"reference":"B"},headers=ha).status_code==409
    assert client.post(BASE,json={**body,"reference":"B","delivery_date":"2026-12-02"},headers=ha).status_code==201


def test_ledger_planning_projection():
    node=shutil.which("node")
    if not node:
        pytest.skip("Node required for dashboard policy")
    html=(Path(__file__).resolve().parents[1]/"app/static/index.html").read_text()
    source=html.split("// BEGIN ledger planning copy policy",1)[1].split("// END ledger planning copy policy",1)[0]
    assertions="""
const assert=require('node:assert/strict');
const a={reference:'A',status:'open',lat:48,lon:11,demand:2,service_seconds:60,earliest_seconds:null,latest_seconds:600,priority:4,customer_address:'private'};
const b={...a,reference:'B',status:'cancelled'};
assert.deepEqual(ledgerPlanOrders([a,b],[]),[{id:'A',lat:48,lon:11,demand:2,service_seconds:60,earliest_seconds:null,latest_seconds:600,priority:4}]);
assert.equal(ledgerPlanOrders([a],[{id:'A'}]),null);
assert.equal(ledgerPlanOrders([a,{...a}],[]),null);
assert.equal(ledgerPlanOrders([{...a,reference:''}],[]),null);
assert.equal(ledgerPlanOrders([b],[]),null);
assert.equal(ledgerPlanOrders([a],Array.from({length:250},(_,i)=>({id:String(i)}))),null);
"""
    subprocess.run([node,"-e",source+assertions],check=True)
