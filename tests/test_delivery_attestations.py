"""Optional handoff attestation is immutable, tenant-scoped and atomic."""
from test_execution import setup_release, command
from test_planning import workspace


def test_handoff_attestation(workspace):
    client,ha,hv,hb,first,second,_,release,_,url,route=setup_release(workspace)
    hd={"Authorization":"Bearer "+first}
    hd2={"Authorization":"Bearer "+second}
    path=route+"/events"
    body={**command("delivered"),"handoff_method":"recipient_handoff"}
    assert client.post(path,json={**body,"status":"arrived"},headers=hd).status_code==422
    assert client.post(path,json={**body,"handoff_method":"signature"},headers=hd).status_code==422
    assert client.post(path,json={**body,"recipient_name":"Name"},headers=hd).status_code==422
    assert client.post(path,json=body,headers=hd2).status_code==404
    assert client.get(route+"/progress",headers=hd).json()["counts"]["pending"]==1
    response=client.post(path,json=body,headers=hd)
    assert response.status_code==201,response.text
    event=response.json()
    assert event["handoff_method"]=="recipient_handoff"
    assert client.post(path,json=body,headers=hd).json()==event
    for method in (None,"reception_desk"):
        assert client.post(path,json={**body,"handoff_method":method},headers=hd).status_code==409
    assert client.post(path,json={**body,"request_key":"new-delivery-key-001","expected_version":1},headers=hd).status_code==409
    plain=client.get(route+"/progress",headers=hd).json()
    assert "handoff_method" not in plain["stops"][0]
    assert client.get(route+"/progress?include_attestations=true",headers=hd).json()["stops"][0]["handoff_method"]=="recipient_handoff"
    assert "delivery_attestations" not in client.get(url+"/progress",headers=ha).json()
    company=url+"/progress?include_attestations=true"
    assert client.get(company,headers=hb).status_code==404
    assert client.get(company,headers=hd).status_code==401
    result=client.get(company,headers=hv).json()
    assert result["delivery_attestations"]==[{"event_id":event["id"],"method":"recipient_handoff","stop_sequence":1}]
    assert result["counts"]["delivered"]==1
    assert client.get(url,headers=ha).json()==release
    assert client.post(url+"/cancel",headers=ha,json={"revision":1}).status_code==200
    assert client.post(path,json=body,headers=hd).status_code==404
    assert client.get(company,headers=ha).json()["delivery_attestations"]==result["delivery_attestations"]


def test_legacy_delivery_remains_unattested(workspace):
    client,ha,_,_,first,_,_,_,_,url,route=setup_release(workspace)
    hd={"Authorization":"Bearer "+first}
    body=command("delivered")
    response=client.post(route+"/events",json=body,headers=hd)
    assert response.status_code==201
    assert "handoff_method" not in response.json()
    assert client.post(route+"/events",json={**body,"handoff_method":"authorized_dropoff"},headers=hd).status_code==409
    assert client.get(url+"/progress?include_attestations=true",headers=ha).json()["delivery_attestations"]==[]
