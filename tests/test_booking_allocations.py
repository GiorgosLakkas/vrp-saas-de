"""Explicit booking-to-release allocation; no inferred historical fulfillment."""
from app.services import auth
from test_dispatch import seed
from test_planning import workspace


def booking(client,headers,**changes):
    customer=client.post("/api/v1/customers",headers=headers,json={
        "code":"A","name":"Bakery","address":"Test address","lat":48.14,"lon":11.59,"service_seconds":60}).json()
    response=client.post("/api/v1/delivery-orders",headers=headers,json={
        "customer_id":customer["id"],"reference":"A","delivery_date":"2026-12-01",
        "demand":3,**changes})
    assert response.status_code==201,response.text
    return response.json()


def test_explicit_allocation(workspace):
    client,ha,hv,hb=workspace
    owner=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    command,_,_=seed(owner)
    item=booking(client,ha)
    other=booking(client,hb)
    base="/api/v1/dispatches"
    source={k:command[k] for k in ("scenario_id","scenario_revision","source_run_id","delivery_date")}
    assert client.post(base+"/booking-preview",headers=hv,json=source).status_code==403
    assert client.post(base+"/booking-preview",headers=hb,json=source).status_code==404
    preview=client.post(base+"/booking-preview",headers=ha,json=source)
    assert preview.status_code==200,preview.text
    links=preview.json()["allocations"]
    assert links==[{"order_id":item["id"],"booking_revision":1,"reference":"A","vehicle_id":"V1","stop_sequence":1}]
    link={"order_id":item["id"],"booking_revision":1}
    for invalid in ([],[{**link,"booking_revision":2}], [dict(link,order_id=other["id"])],[link,link]):
        assert client.post(base,headers=ha,json={**command,"booking_allocations":invalid}).status_code==409
    assert client.get(base,headers=ha).json()==[]
    response=client.post(base,headers=ha,json={**command,"booking_allocations":[link]})
    assert response.status_code==201,response.text
    release=response.json()
    assert release["snapshot"]["booking_allocations"]==links
    assert client.post(base,headers=ha,json={**command,"booking_allocations":[link]}).json()==release
    ledger="/api/v1/delivery-orders?delivery_date=2026-12-01"
    allocated=client.get(ledger,headers=hv).json()[0]
    assert allocated["allocation"]["dispatch_id"]==release["id"]
    assert allocated["allocation"]["dispatch_status"]=="released"
    assert "allocation" not in client.get(ledger,headers=hb).json()[0]
    order="/api/v1/delivery-orders/"+item["id"]
    assert client.post(order,headers=ha,json={"delivery_date":"2026-12-02","demand":3,"revision":1}).status_code==409
    assert client.post(order+"/cancel",headers=ha,json={"revision":1}).status_code==409
    assert client.post(base+"/"+release["id"]+"/cancel",headers=ha,json={"revision":1}).status_code==200
    assert client.get(ledger,headers=ha).json()[0]["allocation"]["dispatch_status"]=="cancelled"
    assert client.post(base,headers=ha,json={**command,"request_key":"second-release-key-001","booking_allocations":[link]}).status_code==409


def test_booking_changed_after_review(workspace):
    client,ha,_,_=workspace
    owner=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    command,_,_=seed(owner)
    item=booking(client,ha)
    order="/api/v1/delivery-orders/"+item["id"]
    updated=client.post(order,headers=ha,json={"delivery_date":"2026-12-01","demand":4,"revision":1})
    assert updated.status_code==200,updated.text
    response=client.post("/api/v1/dispatches",headers=ha,json={**command,"booking_allocations":[{"order_id":item["id"],"booking_revision":1}]})
    assert response.status_code==409
    assert client.get("/api/v1/dispatches",headers=ha).json()==[]
