"""Company-admin API role, tenancy, audit and credential lifecycle contracts."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import auth


@pytest.fixture
def setup(monkeypatch,tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path/"company.db"))
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","required")
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN","https://routepilot.test")
    a,b=auth.create_organization("A"),auth.create_organization("B")
    def account(org,role):
        account_id=auth.create_account(org,role,role)
        key_id,token=auth.issue_key(account_id)
        return account_id,key_id,token
    with TestClient(app,base_url="https://routepilot.test") as client:
        yield client, account(a,"admin"), account(a,"dispatcher"), account(b,"admin"), account(b,"viewer")


def bearer(token):
    return {"Authorization":"Bearer "+token}


def test_admin_lifecycle_and_tenant_boundaries(setup):
    client,admin,dispatcher,foreign_admin,foreign_viewer=setup
    base="/api/v1/company"
    h=bearer(admin[2])
    assert client.get(base+"/members").status_code==401
    for user in (dispatcher,foreign_viewer):
        assert client.get(base+"/members",headers=bearer(user[2])).status_code==403
        assert client.post(base+"/members",json={"name":"Unauthorized"},headers=bearer(user[2])).status_code==403
    assert client.post(base+"/members",json={"name":"Invalid","role":"admin"},headers=h).status_code==422
    assert client.post(base+"/members",json={"name":"Invalid","organization_id":"spoofed"},headers=h).status_code==422
    assert client.post(base+"/members/"+foreign_viewer[0]+"/disable",headers=h).status_code==404
    assert client.post(base+"/members/"+admin[0]+"/disable",headers=h).status_code==403
    created=client.post(base+"/members",json={"name":"New dispatcher","role":"dispatcher","days":7},headers=h)
    assert created.status_code==201,created.text
    assert created.headers["cache-control"]=="no-store"
    data=created.json()
    member=data["account_id"]
    key=data["key_id"]
    token=data["token"]
    url=base+"/members/"+member
    assert client.get("/api/v1/auth/me",headers=bearer(token)).json()["role"]=="dispatcher"
    session,_=auth.create_session(token)
    assert auth.session_actor(session).role=="dispatcher"
    assert client.post(url+"/role",json={"role":"viewer"},headers=h).status_code==200
    assert auth.session_actor(session).role=="viewer"
    assert client.post("/api/v1/optimize",json={},headers=bearer(token)).status_code==403
    assert client.post(url+"/keys",json={"days":3},headers=bearer(foreign_admin[2])).status_code==404
    second=client.post(url+"/keys",json={"days":3},headers=h)
    assert second.status_code==201
    second_token=second.json()["token"]
    assert auth.authenticate(second_token) is not None
    members=client.get(base+"/members",headers=h)
    assert token not in members.text and second_token not in members.text and "digest" not in members.text
    assert foreign_viewer[0] not in members.text
    assert client.post(url+"/keys/"+dispatcher[1]+"/revoke",headers=h).status_code==404
    assert client.post(url+"/keys/"+key+"/revoke",headers=h).status_code==200
    assert auth.authenticate(token) is None and auth.session_actor(session) is None
    assert auth.authenticate(second_token) is not None
    assert client.post(url+"/disable",headers=h).status_code==200
    assert auth.authenticate(second_token) is None
    assert auth.create_session(second_token) is None
    assert client.post(url+"/keys",json={"days":3},headers=h).status_code==409
    audit=client.get(base+"/audit",headers=h).json()
    assert {row["action"] for row in audit}=={"member_created","role_changed_to_viewer","key_issued","key_revoked","member_disabled"}
    assert all(row["actor_id"]==admin[0] and row["target_id"]==member for row in audit)
    assert client.get(base+"/audit",headers=bearer(foreign_admin[2])).json()==[]


def test_cookie_admin_requires_origin_and_local_mode_is_not_admin(setup,monkeypatch):
    client,admin,*_=setup
    origin={"Origin":"https://routepilot.test"}
    assert client.post("/session/login",json={"token":admin[2]},headers=origin).status_code==200
    assert client.get("/api/v1/company/members").status_code==200
    assert client.post("/api/v1/company/members",json={"name":"Blocked"}).status_code==403
    assert client.post("/api/v1/company/members",json={"name":"Allowed"},headers=origin).status_code==201
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","local")
    assert client.get("/api/v1/company/members").status_code==403
