"""Planning drafts: validation, ownership, role boundaries and revisions."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import auth, planning


def draft(name="Monday"):
    return {"name": name, "scenario": {
        "depot": {"lat": 48.135, "lon": 11.582},
        "vehicles": [{"id": "V1", "capacity": 10}],
        "orders": [{"id": "A", "lat": 48.137, "lon": 11.584, "demand": 20}],
    }}


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "planning.db"))
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "required")
    org = auth.create_organization("A")
    other = auth.create_organization("B")

    def headers(owner, role):
        account = auth.create_account(owner, role, role)
        _, token = auth.issue_key(account)
        return {"Authorization": "Bearer " + token}

    with TestClient(app) as client:
        yield client, headers(org, "dispatcher"), headers(org, "viewer"), headers(other, "admin")


def test_draft_lifecycle_and_tenant_boundaries(workspace, monkeypatch):
    client, ha, hv, hb = workspace
    base = "/api/v1/scenarios"
    assert client.get(base).status_code == 401
    # Drafts may be incomplete or impossible to optimize; solve validation remains strict.
    created = client.post(base, json=draft(), headers=ha)
    assert created.status_code == 201, created.text
    item = created.json()
    url = base + "/" + item["id"]
    assert item["revision"] == 1
    assert item["scenario"]["scenario_name"] == "Monday"
    assert client.post("/api/v1/optimize", json=item["scenario"], headers=ha).status_code == 422
    assert client.get(url, headers=hv).json() == item
    assert client.get(base, headers=hb).json() == []
    assert client.get(url, headers=hb).status_code == 404
    updated = draft("Tuesday")
    updated["scenario"]["orders"] = []
    updated["revision"] = 1
    assert client.post(url, json=updated, headers=hb).status_code == 404
    assert client.post(url, json=updated, headers=hv).status_code == 403
    assert client.delete(url + "?revision=1", headers=hb).status_code == 404
    assert client.delete(url + "?revision=1", headers=hv).status_code == 403
    response = client.post(url, json=updated, headers=ha)
    assert response.status_code == 200, response.text
    assert response.json()["revision"] == 2
    assert response.json()["scenario"]["orders"] == []
    assert client.post(url, json=updated, headers=ha).status_code == 409
    assert client.delete(url + "?revision=1", headers=ha).status_code == 409
    assert client.get(url, headers=ha).json()["name"] == "Tuesday"
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "local")
    assert client.get(base).json() == []
    assert client.get(url).status_code == 404
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "required")
    assert client.delete(url + "?revision=2", headers=ha).status_code == 204
    assert client.get(url, headers=ha).status_code == 404


def test_draft_validation_and_quota(workspace, monkeypatch):
    client, ha, _, _ = workspace
    base = "/api/v1/scenarios"
    bad = draft()
    bad["scenario"]["orders"] *= 2
    assert client.post(base, json=bad, headers=ha).status_code == 422
    bad = draft()
    bad["organization_id"] = "spoof"
    assert client.post(base, json=bad, headers=ha).status_code == 422
    bad = draft()
    bad["scenario"]["vehicles"][0]["id"] = "UNASSIGNED"
    assert client.post(base, json=bad, headers=ha).status_code == 422
    monkeypatch.setattr(planning, "MAX_SCENARIOS", 1)
    assert client.post(base, json=draft(), headers=ha).status_code == 201
    assert client.post(base, json=draft(), headers=ha).status_code == 409


def test_weekly_schedule_generation_and_scope(workspace):
    client, ha, hv, hb = workspace
    base = "/api/v1/scenarios"
    payload = draft("Bakery")
    payload["scenario"]["orders"].append({"id":"B","lat":48.13,"lon":11.58,"demand":1})
    item = client.post(base, json=payload, headers=ha).json()
    url = base + "/" + item["id"]
    assert item["weekly_schedule"] == {}
    schedule = {"revision":1,"schedule":{"A":[4,0],"B":[2]}}
    for headers, status in ((hv,403),(hb,404)):
        assert client.post(url+"/weekly-schedule",json=schedule,headers=headers).status_code == status
    for invalid in ({"X":[0]},{"A":[0,0]},{"A":[7]},{"A":[]},{"A":[True]}):
        assert client.post(url+"/weekly-schedule",json={"revision":1,"schedule":invalid},headers=ha).status_code == 422
    saved = client.post(url+"/weekly-schedule",json=schedule,headers=ha)
    assert saved.status_code == 200, saved.text
    assert saved.json()["weekly_schedule"] == {"A":[0,4],"B":[2]}
    assert saved.json()["revision"] == 2
    assert "_weekly_schedule" not in saved.json()["scenario"]
    assert client.post(url+"/weekly-schedule",json=schedule,headers=ha).status_code == 409
    preview = url+"/delivery-preview?revision=2&delivery_date=2026-11-30"
    assert client.get(preview,headers=hb).status_code == 404
    data = client.get(preview,headers=hv).json()
    assert data["weekday"] == 0 and data["order_count"] == 1
    assert [o["id"] for o in data["scenario"]["orders"]] == ["A"]
    assert data["scenario"]["vehicles"] == saved.json()["scenario"]["vehicles"]
    assert data["scenario"]["scenario_name"] == "Bakery - 2026-11-30"
    assert client.get(preview,headers=ha).json() == data
    assert len(client.get(base,headers=ha).json()) == 1
    assert client.get(url+"/delivery-preview?revision=2&delivery_date=2026-12-01",headers=ha).json()["order_count"] == 0
    assert client.get(url+"/delivery-preview?revision=1&delivery_date=2026-11-30",headers=ha).status_code == 409
    assert client.get(url+"/delivery-preview?revision=2&delivery_date=bad",headers=ha).status_code == 422
    payload["revision"] = 2
    payload["scenario"]["orders"] = [payload["scenario"]["orders"][1]]
    updated = client.post(url,json=payload,headers=ha).json()
    assert updated["weekly_schedule"] == {"B":[2]}
    cleared = client.post(url+"/weekly-schedule",json={"revision":3,"schedule":{}},headers=ha).json()
    assert cleared["weekly_schedule"] == {} and cleared["revision"] == 4


def test_drafts_reject_nonfinite_values(workspace):
    client, ha, _, _ = workspace
    payload = draft()
    payload["scenario"]["vehicles"][0]["capacity"] = "Infinity"
    assert client.post("/api/v1/scenarios",json=payload,headers=ha).status_code == 422
    assert client.get("/api/v1/scenarios",headers=ha).json() == []
