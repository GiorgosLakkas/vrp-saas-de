"""Location check-in access, minimization, expiry and withdrawal."""
from app.services import auth, location_share
from test_execution import setup_release
from test_planning import workspace


def test_location_checkin_controls(workspace,monkeypatch):
    client,ha,hv,hb,first,_,_,release,_,url,route=setup_release(workspace)
    owner=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    body={"latitude":48.123456,"longitude":11.987654,"accuracy_m":12.0}
    endpoint=route+"/location"
    hd={"Authorization":"Bearer "+first}
    origin={"Origin":"http://localhost:8000"}
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN","http://localhost:8000")
    monkeypatch.setattr(location_share,"operational_date",lambda:release["delivery_date"])
    monkeypatch.delenv("ROUTEPILOT_LOCATION_PILOT_ORG",raising=False)
    location_share.clear()
    try:
        assert "geolocation=()" in client.get("/driver").headers["Permissions-Policy"]
        assert client.post("/api/v1/driver/session/login",json={"token":first},headers=origin).status_code==200
        assert client.post(endpoint,json=body,headers=origin).status_code==404
        monkeypatch.setenv("ROUTEPILOT_LOCATION_PILOT_ORG",owner)
        assert "geolocation=(self)" in client.get("/driver").headers["Permissions-Policy"]
        assert "geolocation=()" in client.get("/").headers["Permissions-Policy"]
        assert client.get(route).json()["location_sharing"] is True
        assert client.post(endpoint,json=body,headers=hd).status_code==403
        assert client.post(endpoint,json=body).status_code==403
        assert client.post(endpoint,json={**body,"accuracy_m":1001},headers=origin).status_code==422
        assert client.post(endpoint,json=body,headers=origin).status_code==200
        path=url+"/progress?include_locations=true"
        assert "location_checkins" not in client.get(url+"/progress",headers=ha).json()
        assert "location_checkins" not in client.get(path,headers=hv).json()
        assert client.get(path,headers=hb).status_code==404
        point=client.get(path,headers=ha).json()["location_checkins"][0]
        assert point["latitude"]==48.123 and point["longitude"]==11.988
        assert point["accuracy_m"]==112 and "session" not in point
        assert client.delete(endpoint,headers=origin).status_code==200
        assert client.get(path,headers=ha).json()["location_checkins"]==[]
        assert client.post(endpoint,json=body,headers=origin).status_code==200
        with location_share._lock:
            for item in location_share._entries.values():
                item["expires"]=0
        location_share.sweep()
        assert client.get(path,headers=ha).json()["location_checkins"]==[]
        assert client.post(endpoint,json=body,headers=origin).status_code==200
        assert client.post("/api/v1/driver/session/logout",headers=origin).status_code==200
        assert client.get(path,headers=ha).json()["location_checkins"]==[]
    finally:
        location_share.clear()


def test_location_removed_from_reads_after_assignment_revocation(workspace,monkeypatch):
    client,ha,_,_,first,_,_,release,assignment,url,route=setup_release(workspace)
    owner=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    monkeypatch.setenv("ROUTEPILOT_LOCATION_PILOT_ORG",owner)
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN","http://localhost:8000")
    monkeypatch.setattr(location_share,"operational_date",lambda:release["delivery_date"])
    origin={"Origin":"http://localhost:8000"}
    payload={"latitude":48.123,"longitude":11.987,"accuracy_m":20}
    location_share.clear()
    try:
        assert client.post("/api/v1/driver/session/login",headers=origin,json={"token":first}).status_code==200
        assert client.post(route+"/location",headers=origin,json=payload).status_code==200
        path=url+"/progress?include_locations=true"
        assert len(client.get(path,headers=ha).json()["location_checkins"])==1
        assert client.post(url+"/assignments/"+assignment["id"]+"/revoke",headers=ha).status_code==200
        assert client.get(path,headers=ha).json()["location_checkins"]==[]
        assert client.post(route+"/location",headers=origin,json=payload).status_code==404
        assert client.post(url+"/cancel",headers=ha,json={"revision":1}).status_code==200
        assert client.get(path,headers=ha).json()["location_checkins"]==[]
    finally:
        location_share.clear()
