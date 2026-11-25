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
