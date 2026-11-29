"""Customer directory scope, revision and plan snapshot boundaries."""
from app.services import auth, customers
from test_planning import workspace, draft

PAYLOAD={"code":"C-001","name":"Bakery","address":"Teststraße 10, München",
         "lat":48.13,"lon":11.58,"service_seconds":180}


def test_customer_api(workspace,monkeypatch):
    client,ha,hv,hb=workspace
    base="/api/v1/customers"
    assert client.get(base).status_code==401
    assert client.post(base,json=PAYLOAD,headers=hv).status_code==403
    assert client.post(base,json={**PAYLOAD,"organization_id":"fake"},headers=ha).status_code==422
    for change in ({"lat":91},{"lon":181},{"service_seconds":-1},{"name":" "},{"code":"bad code"}):
        assert client.post(base,json={**PAYLOAD,**change},headers=ha).status_code==422
    created=client.post(base,json=PAYLOAD,headers=ha)
    assert created.status_code==201,created.text
    item=created.json()
    assert item["revision"]==1 and item["code"]==PAYLOAD["code"]
    assert client.get(base,headers=hv).json()==[item]
    assert client.get(base,headers=hb).json()==[]
    url=base+"/"+item["id"]
    assert client.post(base,json=PAYLOAD,headers=ha).status_code==409
    assert client.post(base,json=PAYLOAD,headers=hb).status_code==201
    assert client.post(url,json={**PAYLOAD,"revision":1},headers=hb).status_code==404
    assert client.delete(url+"?revision=1",headers=hb).status_code==404
    assert client.delete(url+"?revision=1",headers=hv).status_code==403
    plan=draft()
    plan["scenario"]["orders"]=[{"id":"DEL-1","lat":item["lat"],"lon":item["lon"],
                                 "demand":1,"service_seconds":item["service_seconds"]}]
    saved=client.post("/api/v1/scenarios",json=plan,headers=ha).json()
    updated=client.post(url,json={**PAYLOAD,"lat":48.2,"revision":1},headers=ha)
    assert updated.status_code==200,updated.text
    assert updated.json()["revision"]==2
    assert client.post(url,json={**PAYLOAD,"revision":1},headers=ha).status_code==409
    assert client.delete(url+"?revision=1",headers=ha).status_code==409
    assert client.delete(url+"?revision=2",headers=ha).status_code==204
    assert client.get(base,headers=ha).json()==[]
    assert client.get("/api/v1/scenarios/"+saved["id"],headers=ha).json()==saved
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","local")
    assert client.get(base).status_code==403
    assert client.post(base,json=PAYLOAD).status_code==403


def test_customer_limit(workspace,monkeypatch):
    client,ha,_,_=workspace
    monkeypatch.setattr(customers,"MAX_CUSTOMERS",1)
    assert client.post("/api/v1/customers",json=PAYLOAD,headers=ha).status_code==201
    assert client.post("/api/v1/customers",json={**PAYLOAD,"code":"B"},headers=ha).status_code==409
