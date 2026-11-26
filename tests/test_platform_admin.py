"""Suspended tenants lose HTTP access; platform operations are not HTTP routes."""
from fastapi.testclient import TestClient
from app.main import app
from app.services import platform_admin as operator


def test_suspension_blocks_api_and_browser_without_reviving_old_keys(tmp_path,monkeypatch):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL",raising=False)
    monkeypatch.setenv("DATABASE_PATH",str(tmp_path/"operator.db"))
    monkeypatch.setenv("ROUTEPILOT_DEPLOYMENT_MODE","development")
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","required")
    monkeypatch.setenv("ROUTEPILOT_JOB_STORE","memory")
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE","thread")
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN","http://localhost")
    a=operator.onboard("A","Admin",operator_label="test")
    b=operator.onboard("B","Admin",operator_label="test")
    ha={"Authorization":"Bearer "+a["token"]}
    hb={"Authorization":"Bearer "+b["token"]}
    with TestClient(app,base_url="http://localhost") as client:
        assert client.get("/api/v1/subscription",headers=ha).status_code==200
        assert client.post("/session/login",json={"token":a["token"]},headers={"Origin":"http://localhost"}).status_code==200
        assert client.get("/session/workspace").status_code==200
        assert client.get("/api/v1/platform/companies",headers=ha).status_code==404
        operator.set_active(a["organization_id"],False,operator_label="test")
        assert client.get("/api/v1/subscription",headers=ha).status_code==401
        assert client.get("/session/workspace").status_code==401
        assert client.get("/api/v1/company/members",headers=ha).status_code==401
        assert client.get("/api/v1/subscription",headers=hb).status_code==200
        operator.set_active(a["organization_id"],True,operator_label="test")
        assert client.get("/api/v1/subscription",headers=ha).status_code==401
        assert client.get("/session/workspace").status_code==401
        fresh=operator.issue_account_key(a["organization_id"],a["account_id"],operator_label="test")
        assert client.get("/api/v1/subscription",headers={"Authorization":"Bearer "+fresh["token"]}).status_code==200
