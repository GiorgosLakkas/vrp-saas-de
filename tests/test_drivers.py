"""Driver credentials cannot enter company APIs; assignments scope route access."""
import time

from app.services import auth, storage, platform_admin
from test_planning import workspace
from test_dispatch import seed


def test_driver_access_lifecycle(workspace,monkeypatch):
    client,ha,hv,hb=workspace
    company=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    admin=auth.create_account(company,"Admin","admin")
    _,token=auth.issue_key(admin)
    hm={"Authorization":"Bearer "+token}
    base="/api/v1/drivers"
    assert client.get(base,headers=hv).status_code==403
    assert client.post(base,json={"name":"Driver"},headers=ha).status_code==403
    assert client.post(base,json={"name":"  "},headers=hm).status_code==422
    one=client.post(base,json={"name":"Driver A"},headers=hm).json()
    two=client.post(base,json={"name":"Driver B"},headers=hm).json()
    assert client.get(base,headers=hb).json()==[]
    assert client.post(base+"/"+one["id"]+"/credential",json={},headers=hb).status_code==404
    assert client.post(base+"/"+one["id"]+"/credential",json={},headers=ha).status_code==403
    issued=client.post(base+"/"+one["id"]+"/credential",json={"days":7},headers=hm).json()
    secret=issued["token"]
    hd={"Authorization":"Bearer "+secret}
    assert secret.startswith("rd_")
    assert auth.authenticate(secret) is None
    assert secret not in client.get(base,headers=hm).text
    assert "credential_digest" not in client.get(base,headers=hm).text
    for path in ["/api/v1/dispatches","/api/v1/scenarios","/api/v1/insights","/api/v1/runs","/api/v1/drivers"]:
        assert client.get(path,headers=hd).status_code==401
    driver_api="/api/v1/driver/routes"
    assert client.get(driver_api,headers=hm).status_code==401
    assert client.get(driver_api,headers=hd).json()["assignments"]==[]
    command,_,_=seed(company)
    released=client.post("/api/v1/dispatches",json=command,headers=ha)
    assert released.status_code==201,released.text
    release=released.json()
    url="/api/v1/dispatches/"+release["id"]
    endpoint=url+"/assignments"
    body={"driver_id":one["id"],"vehicle_id":"V1","revision":1}
    assert client.post(endpoint,json=body,headers=hb).status_code==404
    assert client.post(endpoint,json=body,headers=hv).status_code==403
    assert client.post(endpoint,json={**body,"vehicle_id":"missing"},headers=ha).status_code==404
    assigned=client.post(endpoint,json=body,headers=ha)
    assert assigned.status_code==201,assigned.text
    item=assigned.json()
    assert client.post(endpoint,json=body,headers=ha).json()==item
    assert client.post(endpoint,json={**body,"driver_id":two["id"]},headers=ha).status_code==409
    route_url=driver_api+"/"+item["id"]
    detail=client.get(route_url,headers=hd).json()
    assert detail["route"]["stop_ids"]==["A"]
    assert "snapshot" not in detail and "response" not in detail
    assert "solver_config" not in str(detail)
    assert len(client.get(driver_api,headers=hd).json()["assignments"])==1
    secret2=client.post(base+"/"+two["id"]+"/credential",json={},headers=hm).json()["token"]
    hd2={"Authorization":"Bearer "+secret2}
    assert client.get(route_url,headers=hd2).status_code==404
    assert client.get(driver_api,headers=hd2).json()["assignments"]==[]
    rotated=client.post(base+"/"+one["id"]+"/credential",json={},headers=hm).json()["token"]
    assert client.get(route_url,headers=hd).status_code==401
    hd={"Authorization":"Bearer "+rotated}
    assert client.get(route_url,headers=hd).status_code==200
    revoke=endpoint+"/"+item["id"]+"/revoke"
    assert client.post(revoke,headers=ha).status_code==200
    assert client.get(route_url,headers=hd).status_code==404
    replacement=client.post(endpoint,json={**body,"driver_id":two["id"]},headers=ha).json()
    assert replacement["id"]!=item["id"]
    assert client.get(driver_api+"/"+replacement["id"],headers=hd2).status_code==200
    assert client.post(url+"/cancel",json={"revision":1},headers=ha).status_code==200
    assert client.get(driver_api+"/"+replacement["id"],headers=hd2).status_code==404
    assert client.get(driver_api,headers=hd2).json()["assignments"]==[]
    with storage.connect() as db:
        db.execute("UPDATE drivers SET credential_expires_at=? WHERE id=?",(int(time.time())-1,one["id"]))
    assert client.get(driver_api,headers=hd).status_code==401
    assert client.delete(base+"/"+two["id"]+"/credential",headers=hm).status_code==200
    assert client.get(driver_api,headers=hd2).status_code==401
    new=client.post(base+"/"+two["id"]+"/credential",json={},headers=hm).json()["token"]
    assert client.post(base+"/"+two["id"]+"/disable",headers=hm).status_code==200
    assert client.get(driver_api,headers={"Authorization":"Bearer "+new}).status_code==401
    assert client.post(base+"/"+two["id"]+"/credential",json={},headers=hm).status_code==409
    valid=client.post(base+"/"+one["id"]+"/credential",json={},headers=hm).json()["token"]
    platform_admin.set_active(company,False,operator_label="test")
    assert client.get(driver_api,headers={"Authorization":"Bearer "+valid}).status_code==401
    platform_admin.set_active(company,True,operator_label="test")
    assert client.get(driver_api,headers={"Authorization":"Bearer "+valid}).status_code==401
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","local")
    assert client.get(driver_api,headers=hd).status_code==401
