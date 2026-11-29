"""Company follow-up decisions do not mutate driver events or plans."""
from test_execution import setup_release, command
from test_planning import workspace


def test_exception_decision_api(workspace):
    client,ha,hv,hb,first,_,_,release,_,url,route=setup_release(workspace)
    hd={"Authorization":"Bearer "+first}
    arrived=client.post(route+"/events",headers=hd,json=command()).json()
    body={"action":"retry_planned"}
    path=lambda event:url+"/exceptions/"+event+"/decision"
    assert client.post(path(arrived["id"]),headers=ha,json=body).status_code==409
    failed=client.post(route+"/events",headers=hd,json=command("failed",1,"event-request-key-002","other")).json()
    endpoint=path(failed["id"])
    assert client.post(endpoint,headers=hv,json=body).status_code==403
    assert client.post(endpoint,headers=hb,json=body).status_code==404
    assert client.post(endpoint,headers=hd,json=body).status_code==401
    assert client.post(endpoint,headers=ha,json={"action":"delivered"}).status_code==422
    assert client.post(endpoint,headers=ha,json={**body,"actor_id":"fake"}).status_code==422
    assert client.post(path("missing"),headers=ha,json=body).status_code==404
    prior=client.get(url+"/progress",headers=ha).json()
    driver_prior=client.get(route+"/progress",headers=hd).json()
    result=client.post(endpoint,headers=ha,json=body)
    assert result.status_code==201,result.text
    decision=result.json()
    assert decision["event_id"]==failed["id"] and decision["action"]=="retry_planned"
    assert client.post(endpoint,headers=ha,json=body).json()==decision
    assert client.post(endpoint,headers=ha,json={"action":"closed_no_retry"}).status_code==409
    assert client.get(url+"/progress",headers=ha).json()==prior
    assert client.get(route+"/progress",headers=hd).json()==driver_prior
    path_read=url+"/progress?include_decisions=true"
    assert client.get(path_read,headers=hv).json()["exception_decisions"]==[decision]
    assert client.get(path_read,headers=hb).status_code==404
    assert client.get(url,headers=ha).json()==release
    assert client.post(url+"/cancel",headers=ha,json={"revision":1}).status_code==200
    assert client.post(endpoint,headers=ha,json=body).status_code==409
    assert client.get(path_read,headers=ha).json()["exception_decisions"]==[decision]
