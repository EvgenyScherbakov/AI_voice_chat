from fastapi.testclient import TestClient


def test_health(client: TestClient):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_login_success(client: TestClient):
    r = client.post("/api/auth/login", json={"username": "demo", "password": "demo123"})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["user"]["username"] == "demo"
    # cookie set
    assert "session" in r.cookies


def test_login_wrong_password(client: TestClient):
    r = client.post("/api/auth/login", json={"username": "demo", "password": "bad"})
    assert r.status_code == 401
    body = r.json()
    assert body["detail"] == "Неверный логин или пароль"
    # no details leak
    assert "password" not in body["detail"].lower() or "неверный" in body["detail"].lower()


def test_me_requires_auth(client: TestClient):
    r = client.get("/api/auth/me")
    assert r.status_code == 401


def test_me_after_login(auth_client: TestClient):
    r = auth_client.get("/api/auth/me")
    assert r.status_code == 200
    data = r.json()
    assert data["username"] == "demo"
    assert "display_name" in data


def test_logout(auth_client: TestClient):
    r = auth_client.post("/api/auth/logout")
    assert r.status_code == 200
    # after logout, me should fail
    r2 = auth_client.get("/api/auth/me")
    assert r2.status_code == 401


def test_chat_requires_auth(client: TestClient):
    r = client.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 401
