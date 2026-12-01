"""Explicitly linked booking outcomes and deliberate follow-up."""
import pytest
from app.services import auth,drivers
from test_dispatch import seed
from test_booking_allocations import booking
from test_execution import command as event_command
from test_planning import workspace


def allocated(workspace):
    client,ha,hv,hb=workspace
    actor=auth.authenticate(ha["Authorization"].split()[1])
    owner=actor.organization_id
    item=booking(client,ha)
    source,_,_=seed(owner)
    result=client.post("/api/v1/dispatches",headers=ha,json={
        **source,"booking_allocations":[{"order_id":item["id"],"booking_revision":1}]})
    assert result.status_code==201,result.text
    release=result.json()
    admin=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(admin,"Driver")
    token=drivers.issue_credential(admin,driver["id"],7)["token"]
    url="/api/v1/dispatches/"+release["id"]
    assigned=client.post(url+"/assignments",headers=ha,json={
        "vehicle_id":"V1","driver_id":driver["id"],"revision":1})
    assert assigned.status_code==201,assigned.text
    event_url="/api/v1/driver/routes/"+assigned.json()["id"]+"/events"
    return item,release,url,event_url,{"Authorization":"Bearer "+token}


def ledger(client,headers,day="2026-12-01"):
    response=client.get("/api/v1/delivery-orders?delivery_date="+day,headers=headers)
    assert response.status_code==200,response.text
    return response.json()


@pytest.mark.parametrize("status,reason",[
    ("delivered",None),("failed","customer_closed"),("skipped","other")])
def test_linked_outcome(workspace,status,reason):
    client,ha,hv,hb=workspace
    item,release,url,path,hd=allocated(workspace)
    assert "outcome" not in ledger(client,ha)[0]
    assert client.post(path,headers=hd,json=event_command()).status_code==201
    assert "outcome" not in ledger(client,ha)[0]
    body=event_command(status,1,"linked-terminal-key-001",reason)
    if status=="delivered":
        body["handoff_method"]="recipient_handoff"
    response=client.post(path,headers=hd,json=body)
    assert response.status_code==201,response.text
    event=response.json()
    assert client.post(path,headers=hd,json=body).json()==event
    order=ledger(client,hv)[0]
    assert order["status"]=="open" and order["revision"]==1
    assert order["outcome"]=={"outcome":status,"event_id":event["id"],"reason":reason,
                              "handoff_method":body.get("handoff_method"),"recorded_at":event["recorded_at"]}
    assert ledger(client,hb)==[]
    assert client.post(url+"/cancel",headers=ha,json={"revision":1}).status_code==200
    assert ledger(client,ha)[0]["outcome"]==order["outcome"]
    follow="/api/v1/delivery-orders/"+item["id"]+"/follow-up"
    close={"action":"closed_no_retry","confirm_reviewed":True}
    if status=="delivered":
        assert client.post(follow,headers=ha,json=close).status_code==409
    else:
        response=client.post(follow,headers=ha,json=close)
        assert response.status_code==201,response.text
        assert client.post(follow,headers=ha,json=close).json()==response.json()
        assert ledger(client,ha)[0]["followup"]["action"]=="closed_no_retry"


def test_cancelled_unknown_retry_preserves_original(workspace):
    client,ha,hv,hb=workspace
    item,release,url,path,hd=allocated(workspace)
    assert client.post(path,headers=hd,json=event_command()).status_code==201
    assert client.post(url+"/cancel",headers=ha,json={"revision":1}).status_code==200
    original=ledger(client,ha)[0]
    assert original["outcome"]["outcome"]=="cancelled_unresolved"
    assert original["outcome"]["event_id"] is None
    assert client.post(path,headers=hd,json=event_command("delivered",1,"late-terminal-key-001")).status_code==404
    endpoint="/api/v1/delivery-orders/"+item["id"]+"/follow-up"
    body={"action":"retry_created","confirm_reviewed":True,"confirm_not_delivered":True,
          "delivery_date":"2026-12-02","reference":"A-R1"}
    assert client.post(endpoint,headers=ha,json={**body,"confirm_not_delivered":False}).status_code==422
    assert client.post(endpoint,headers=ha,json={**body,"delivery_date":"2026-12-01"}).status_code==409
    assert client.post(endpoint,headers=hv,json=body).status_code==403
    assert client.post(endpoint,headers=hb,json=body).status_code==404
    # The original location survives deletion of the reusable directory entry.
    assert client.delete("/api/v1/customers/"+item["customer_id"]+"?revision=1",headers=ha).status_code==204
    response=client.post(endpoint,headers=ha,json=body)
    assert response.status_code==201,response.text
    result=response.json()
    assert client.post(endpoint,headers=ha,json=body).json()==result
    assert client.post(endpoint,headers=ha,json={**body,"reference":"A-R2"}).status_code==409
    assert client.post(endpoint,headers=ha,json={"action":"closed_no_retry","confirm_reviewed":True}).status_code==409
    child=ledger(client,ha,"2026-12-02")[0]
    assert child["id"]==result["retry_order_id"] and child["retry_of"]["order_id"]==item["id"]
    for field in ("lat","lon","customer_address","customer_id","demand","service_seconds","priority"):
        assert child[field]==item[field]
    assert "allocation" not in child and "outcome" not in child
    assert ledger(client,ha)[0]["outcome"]==original["outcome"]
    child_url="/api/v1/delivery-orders/"+child["id"]
    assert client.post(child_url+"/cancel",headers=ha,json={"revision":1}).status_code==200
    assert client.delete(child_url+"?revision=2",headers=ha).status_code==409
