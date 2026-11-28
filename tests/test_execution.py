"""Durable delivery event transitions, access control and replay behavior."""
from datetime import datetime

from app.services import auth, drivers, storage
from test_planning import workspace
from test_dispatch import seed


def setup_release(workspace):
    client,ha,hv,hb=workspace
    owner=auth.authenticate(ha["Authorization"].split()[1]).organization_id
    admin=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    one=drivers.create_driver(admin,"Driver A")
    two=drivers.create_driver(admin,"Driver B")
    first=drivers.issue_credential(admin,one["id"],7)["token"]
    second=drivers.issue_credential(admin,two["id"],7)["token"]
    command,_,_=seed(owner)
    response=client.post("/api/v1/dispatches",json=command,headers=ha)
    assert response.status_code==201,response.text
    release=response.json()
    url="/api/v1/dispatches/"+release["id"]
    body={"driver_id":one["id"],"vehicle_id":"V1","revision":1}
    response=client.post(url+"/assignments",json=body,headers=ha)
    assert response.status_code==201,response.text
    assignment=response.json()
    route="/api/v1/driver/routes/"+assignment["id"]
    return client,ha,hv,hb,first,second,two,release,assignment,url,route


def command(status="arrived",version=0,key="event-request-key-001",reason=None):
    return {"stop_sequence":1,"expected_version":version,"status":status,
            "reason":reason,"request_key":key}


def test_execution_lifecycle(workspace):
    client,ha,hv,hb,first,second,two,release,assignment,url,route=setup_release(workspace)
    hd={"Authorization":"Bearer "+first}
    hd2={"Authorization":"Bearer "+second}
    endpoint=route+"/events"
    assert client.get(route+"/progress",headers=hd2).status_code==404
    assert client.post(endpoint,json=command(),headers=hd2).status_code==404
    assert client.post(endpoint,json=command(),headers=ha).status_code==401
    assert client.get(url+"/progress",headers=hb).status_code==404
    assert client.get(url+"/progress",headers=hd).status_code==401
    initial=client.get(route+"/progress",headers=hd).json()
    assert initial["counts"]["pending"]==1 and initial["stops"][0]["version"]==0
    assert client.post(endpoint,json=command("failed"),headers=hd).status_code==422
    assert client.post(endpoint,json=command("delivered",reason="other"),headers=hd).status_code==422
    assert client.post(endpoint,json={**command(),"stop_sequence":2},headers=hd).status_code==404
    assert client.post(endpoint,json={**command(),"recorded_at":"2020-01-01"},headers=hd).status_code==422
    response=client.post(endpoint,json=command(),headers=hd)
    assert response.status_code==201,response.text
    arrived=response.json()
    assert arrived["version"]==1 and arrived["order_id"]=="A"
    assert datetime.fromisoformat(arrived["recorded_at"]).utcoffset().total_seconds()==0
    assert client.post(endpoint,json=command(),headers=hd).json()==arrived
    assert client.post(endpoint,json=command("delivered"),headers=hd).status_code==409
    assert client.post(endpoint,json=command("arrived",1,"event-request-key-002"),headers=hd).status_code==409
    assert client.post(endpoint,json=command("delivered",0,"event-request-key-002"),headers=hd).status_code==409
    # Reassignment must preserve progress and reject the old driver's writes.
    assert client.post(url+"/assignments/"+assignment["id"]+"/revoke",headers=ha).status_code==200
    assert client.post(endpoint,json=command(),headers=hd).status_code==404
    replacement=client.post(url+"/assignments",json={"driver_id":two["id"],"vehicle_id":"V1","revision":1},headers=ha).json()
    route2="/api/v1/driver/routes/"+replacement["id"]
    progress=client.get(route2+"/progress",headers=hd2).json()
    assert progress["counts"]["arrived"]==1
    assert assignment["id"] not in str(progress)
    failed=command("failed",1,"event-request-key-003","customer_closed")
    response=client.post(route2+"/events",json=failed,headers=hd2)
    assert response.status_code==201,response.text
    assert response.json()["version"]==2
    assert client.post(route2+"/events",json=failed,headers=hd2).json()==response.json()
    assert client.post(route2+"/events",json=command("delivered",2,"event-request-key-004"),headers=hd2).status_code==409
    overview=client.get(url+"/progress",headers=hv).json()
    assert overview["counts"]["failed"]==1 and overview["resolved"]==1 and overview["all_resolved"]
    assert [event["assignment_id"] for event in overview["events"]]==[assignment["id"],replacement["id"]]
    assert client.get(url,headers=ha).json()==release
    assert client.post(url+"/cancel",json={"revision":1},headers=ha).status_code==200
    assert client.post(route2+"/events",json=failed,headers=hd2).status_code==404
    assert client.get(route2+"/progress",headers=hd2).status_code==404
    assert client.get(url+"/progress",headers=ha).json()["dispatch_status"]=="cancelled"


def test_execution_cookie_csrf_and_direct_completion(workspace,monkeypatch):
    client,ha,_,_,first,_,_,_,_,url,route=setup_release(workspace)
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN","http://localhost:8000")
    origin={"Origin":"http://localhost:8000"}
    assert client.post("/api/v1/driver/session/login",json={"token":first},headers=origin).status_code==200
    body=command("delivered")
    assert client.post(route+"/events",json=body).status_code==403
    assert client.post(route+"/events",json=body,headers={"Origin":"http://evil.test"}).status_code==403
    assert client.post(route+"/events",json=body,headers=origin).status_code==201
    assert client.get(route+"/progress").json()["counts"]["delivered"]==1
    assert client.post("/api/v1/driver/session/logout",headers=origin).status_code==200
    assert client.post(route+"/events",json=body,headers=origin).status_code==401


def seed_recovery_dispatch(owner):
    """Synthetic partially executed release plus a credential that will be revoked."""
    from app.api.dispatch import DispatchRelease
    from app.api.drivers import DeliveryEvent
    from app.services import dispatch, execution
    actor=auth.Principal(owner,auth.create_account(owner,"Recovery admin","admin"),"admin")
    driver=drivers.create_driver(actor,"Recovery driver")
    secret=drivers.issue_credential(actor,driver["id"],7)["token"]
    session,_=drivers.create_session(secret)
    access=drivers.SessionAccess(auth.digest(session))
    release_command,_,_=seed(owner)
    release=dispatch.release(actor,DispatchRelease.model_validate(release_command))
    assignment=drivers.assign(actor,release["id"],"V1",driver["id"],1)
    arrived=DeliveryEvent.model_validate(command())
    event=execution.report(access,assignment["id"],arrived)
    return {"actor":actor,"driver":driver,"secret":secret,"access":access,
            "release":release,"assignment":assignment,"event":event,
            "progress":execution.company_progress(actor,release["id"])}


def advance_recovery_source(fixture):
    """The source moves beyond the backup; these changes must not be assumed restored."""
    from app.api.drivers import DeliveryEvent
    from app.services import execution
    execution.report(fixture["access"],fixture["assignment"]["id"],
                     DeliveryEvent.model_validate(command("delivered",1,"post-backup-event-001")))
    drivers.revoke_credential(fixture["actor"],fixture["driver"]["id"])


def verify_recovery_dispatch(fixture):
    """Verify point-in-time state, then exercise the offline credential fence."""
    import pytest
    from fastapi import HTTPException
    from app.api.drivers import DeliveryEvent
    from app.services import dispatch, execution, platform_admin
    actor=fixture["actor"]
    owner=actor.organization_id
    release_id=fixture["release"]["id"]
    assignment_id=fixture["assignment"]["id"]
    assert dispatch.get_release(actor,release_id)==fixture["release"]
    assert drivers.list_assignments(actor,release_id)==[fixture["assignment"]]
    assert execution.company_progress(actor,release_id)==fixture["progress"]
    restored=execution.driver_progress(fixture["access"],assignment_id)
    assert restored["counts"]["arrived"]==1 and restored["counts"]["delivered"]==0
    # Backup contains the prior credential/session even if revoked on source.
    assert execution.driver_progress(auth.digest(fixture["secret"]),assignment_id)==restored
    platform_admin.set_active(owner,False,operator_label="restore-drill")
    platform_admin.set_active(owner,True,operator_label="restore-drill")
    for access in (fixture["access"],auth.digest(fixture["secret"])):
        with pytest.raises(HTTPException) as exc:
            execution.driver_progress(access,assignment_id)
        assert exc.value.status_code==401
    # Explicit operator recovery: fresh credential after reconciliation.
    new_secret=drivers.issue_credential(actor,fixture["driver"]["id"],1)["token"]
    access=auth.digest(new_secret)
    assert execution.driver_progress(access,assignment_id)==restored
    # Replay of an event present in the archive is safe even after rotation.
    assert execution.report(access,assignment_id,DeliveryEvent.model_validate(command()))==fixture["event"]
    # Simulate operator-confirmed reconciliation of the missing outcome.
    finish=DeliveryEvent.model_validate(command("delivered",1,"post-backup-event-001"))
    event=execution.report(access,assignment_id,finish)
    assert execution.report(access,assignment_id,finish)==event
    recovered=execution.company_progress(actor,release_id)
    assert recovered["counts"]["delivered"]==1 and len(recovered["events"])==2
    assert dispatch.get_release(actor,release_id)==fixture["release"]
