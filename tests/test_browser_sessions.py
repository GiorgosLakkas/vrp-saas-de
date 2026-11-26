"""Browser sign-in, cookie scope, CSRF and legacy API regression checks."""
from fastapi.testclient import TestClient
import pytest

from app.main import app
from app.services import auth, storage


@pytest.fixture
def session_client(monkeypatch, tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "required")
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN", "https://routepilot.test")
    org = auth.create_organization("Company")
    account = auth.create_account(org, "Dispatcher", "dispatcher")
    key, token = auth.issue_key(account)
    with TestClient(app, base_url="https://routepilot.test") as client:
        yield client, org, key, token


def test_login_cookie_origin_logout_and_revocation(session_client):
    client, org, key, token = session_client
    origin = {"Origin": "https://routepilot.test"}
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.get("/login").status_code == 200
    assert client.get("/session/workspace").status_code == 401
    assert client.post("/session/login", json={"token": token}).status_code == 403
    assert client.post("/session/login", json={"token": token},
                       headers={"Origin": "https://other.test"}).status_code == 403
    assert client.post("/session/login", json={"token": "wrong"}, headers=origin).status_code == 401
    response = client.post("/session/login", json={"token": token}, headers=origin)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert all(flag in cookie.lower() for flag in ("httponly", "secure", "samesite=strict"))
    assert token not in cookie and token not in response.text
    assert response.headers["cache-control"] == "no-store"
    session = client.cookies.get(auth.SESSION_COOKIE)
    with storage.connect() as db:
        row = db.execute("SELECT token_digest FROM browser_sessions").fetchone()
        assert row["token_digest"] == auth.digest(session)
        assert row["token_digest"] != session
    assert client.get("/session/workspace").json()["organization_id"] == org
    assert client.get("/api/v1/profiles").status_code == 200
    assert client.delete("/api/v1/profiles/1").status_code == 403
    assert client.delete("/api/v1/profiles/1", headers=origin).status_code == 404
    # Explicit bearer clients do not need browser Origin headers.
    assert client.delete("/api/v1/profiles/1", headers={"Authorization": "Bearer " + token}).status_code == 404
    assert client.post("/session/logout", headers=origin).status_code == 200
    assert auth.session_actor(session) is None
    assert client.get("/api/v1/profiles").status_code == 401
    assert client.post("/session/login", json={"token": token}, headers=origin).status_code == 200
    auth.revoke_key(key)
    assert client.get("/api/v1/profiles").status_code == 401


def test_browser_origin_requires_tls_off_loopback(monkeypatch):
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN", "http://example.test")
    with pytest.raises(RuntimeError):
        auth.browser_origin()
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN", "http://localhost:8000")
    assert auth.browser_origin() == "http://localhost:8000"


def test_local_workspace_unchanged(monkeypatch):
    monkeypatch.delenv("ROUTEPILOT_SUPPORT_EMAIL", raising=False)
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "local")
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE", "isolated")
    with TestClient(app) as client:
        assert client.get("/session/workspace").json() == {
            "authenticated": False, "role": "admin", "organization_id": None, "async_jobs": True,
        }
        assert client.get("/").status_code == 200


def test_support_contact_configuration(monkeypatch):
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE","local")
    with TestClient(app) as client:
        for value in ("","not-an-email","support@example.test?bcc=other@example.test","a@b.c\nBcc: secret@example.test"):
            monkeypatch.setenv("ROUTEPILOT_SUPPORT_EMAIL",value)
            assert "support_email" not in client.get("/session/workspace").json()
        monkeypatch.setenv("ROUTEPILOT_SUPPORT_EMAIL","support+beta@example.test")
        assert client.get("/session/workspace").json()["support_email"]=="support+beta@example.test"
