import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Ensure backend package is importable
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Set env before importing app modules
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ.setdefault("COOKIE_SECURE", "false")
os.environ.setdefault("AI_API_KEY", "")
os.environ.setdefault("AI_FOLDER_ID", "")

from backend.app.main import app  # noqa: E402
from backend.app import auth as auth_module  # noqa: E402


@pytest.fixture()
def users_file(tmp_path, monkeypatch):
    # Create a users.json with a known user: demo / demo123
    import bcrypt
    pw_hash = bcrypt.hashpw(b"demo123", bcrypt.gensalt(rounds=4)).decode("utf-8")
    data = [{"username": "demo", "password_hash": pw_hash, "display_name": "Демо-пользователь"}]
    p = tmp_path / "users.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(auth_module.settings, "users_file", str(p))
    # also patch the module-level settings reference used by _users_path
    return p


@pytest.fixture()
def client(users_file):
    return TestClient(app)


@pytest.fixture()
def auth_client(client):
    r = client.post("/api/auth/login", json={"username": "demo", "password": "demo123"})
    assert r.status_code == 200
    return client
