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
    assert len(client.get(driver_api+"?delivery_date=2026-12-01",headers=hd).json()["assignments"])==1
    assert client.get(driver_api+"?delivery_date=2026-12-02",headers=hd).json()["assignments"]==[]
    assert client.get(driver_api+"?delivery_date=invalid",headers=hd).status_code==422
    assert set(detail["route"]["stops_detail"][0])=={"id","sequence","lat","lon","demand","service_seconds","earliest_seconds","latest_seconds","arrival_seconds","start_service_seconds","departure_seconds"}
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


def test_driver_browser_session_boundary(workspace,monkeypatch):
    client,ha,_,_=workspace
    owner=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    admin=auth.create_account(owner,"Admin","admin")
    _,token=auth.issue_key(admin)
    hm={"Authorization":"Bearer "+token}
    base="/api/v1/drivers"
    driver=client.post(base,json={"name":"Session driver"},headers=hm).json()
    path=base+"/"+driver["id"]+"/credential"
    secret=client.post(path,json={},headers=hm).json()["token"]
    url="/api/v1/driver/session/login"
    origin={"Origin":"http://localhost:8000"}
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN","http://localhost:8000")
    assert client.post(url,json={"token":secret}).status_code==403
    assert client.post(url,json={"token":token},headers=origin).status_code==401
    assert secret not in client.post(url,json={"token":secret,"extra":True},headers=origin).text
    response=client.post(url,json={"token":secret},headers=origin)
    assert response.status_code==200,response.text
    cookie=response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/api/v1/driver" in cookie
    assert secret not in cookie and secret not in response.text
    routes="/api/v1/driver/routes"
    assert client.get(routes).json()["driver"]["id"]==driver["id"]
    assert client.get("/api/v1/dispatches").status_code==401
    assert client.get(routes,headers=hm).status_code==401
    assert client.post("/api/v1/driver/session/logout").status_code==403
    assert client.post("/api/v1/driver/session/logout",headers=origin).status_code==200
    assert client.get(routes).status_code==401
    assert client.post(url,json={"token":secret},headers=origin).status_code==200
    old=client.cookies.get("routepilot_driver_session")
    secret2=client.post(path,json={},headers=hm).json()["token"]
    assert client.get(routes).status_code==401
    assert client.post(url,json={"token":secret2},headers=origin).status_code==200
    assert client.get(routes).status_code==200
    with storage.connect() as db:
        db.execute("UPDATE driver_sessions SET expires_at=0 WHERE driver_id=?",(driver["id"],))
    assert client.get(routes).status_code==401
    assert client.post(url,json={"token":secret2},headers=origin).status_code==200
    platform_admin.set_active(owner,False,operator_label="test")
    assert client.get(routes).status_code==401
    platform_admin.set_active(owner,True,operator_label="test")
    assert client.get(routes).status_code==401
    assert client.post(url,json={"token":secret2},headers=origin).status_code==401
