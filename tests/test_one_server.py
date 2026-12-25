"""The one-server setup: its checklist, its status for the box, its scripts."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import one_server, state
from app.config import get_settings
from app.database import SessionLocal, init_db

ROOT = Path(__file__).resolve().parent.parent
VIN = "5YJ3E1EA7KF000009"


@pytest.fixture
def box(monkeypatch, tmp_path):
    monkeypatch.setenv("EV_ONE_SERVER", "1")
    monkeypatch.setenv("EV_STATE_DIR", str(tmp_path))
    s = get_settings()
    monkeypatch.setattr(s, "tesla_partner_domain", "my-ev.xyz")
    monkeypatch.setattr(s, "app_passcode", "hello1234")
    monkeypatch.setattr(s, "sync_key", "k" * 48)
    one_server._paired.clear()
    init_db()
    yield tmp_path


@pytest.fixture
def client(box):
    from app.main import app
    with TestClient(app) as c:
        yield c


def _status(client):
    r = client.get("/api/setup/status", headers={"x-sync-key": "k" * 48})
    assert r.status_code == 200
    return r.json()


def test_status_needs_the_passcode_or_the_boxs_key(client):
    assert client.get("/api/setup/status").status_code == 401
    assert client.get("/api/setup/status", headers={"x-sync-key": "wrong"}).status_code == 401
    # The box's key reads the status; it does not open the page or ask for a send.
    h = {"x-sync-key": "k" * 48}
    assert client.get("/setup", headers=h, follow_redirects=False).status_code == 303
    assert client.post("/api/setup/connect", headers=h).status_code == 401


def test_new_install_opens_on_the_checklist(client, monkeypatch):
    monkeypatch.setattr(state, "active_token", lambda s: "")
    client.post("/login", data={"passcode": "hello1234"})
    r = client.get("/", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/setup")
    assert client.get("/?look", follow_redirects=False).status_code == 200
    assert _status(client)["linked"] is False
    monkeypatch.delenv("EV_ONE_SERVER")
    assert client.get("/", follow_redirects=False).status_code == 200


def test_status_follows_the_key_and_the_box(client, box, monkeypatch):
    monkeypatch.setattr(state, "active_token", lambda s: "tok")
    monkeypatch.setattr(state, "active_vin", lambda s: VIN)
    answer = {"key_paired_vins": [], "unpaired_vins": [VIN]}

    class R:
        def raise_for_status(self): ...
        def json(self): return {"response": answer}

    monkeypatch.setattr(one_server.httpx, "post", lambda *a, **k: R())
    st = _status(client)
    assert (st["linked"], st["paired"], st["arriving"]) == (True, False, False)
    answer.update(key_paired_vins=[VIN], unpaired_vins=[])
    assert _status(client)["paired"] is False      # asked of Tesla at most every 20 s
    one_server._paired.clear()
    assert _status(client)["paired"] is True
    (box / "connect.json").write_text('{"state":"sent","text":"ok","at":1}')
    assert _status(client)["car"]["state"] == "sent"
    (box / "connect.json").write_text("not json")
    assert _status(client)["car"]["state"] is None
    client.post("/login", data={"passcode": "hello1234"})
    assert client.post("/api/setup/connect").json() == {"ok": True}
    assert (box / "connect.request").exists()


def test_tesla_not_answering_is_unknown_not_unapproved(box, monkeypatch):
    def boom(*a, **k):
        raise one_server.httpx.ConnectError("no")
    monkeypatch.setattr(one_server.httpx, "post", boom)
    with SessionLocal() as s:
        assert one_server.key_paired(s, VIN) is None


def test_a_failed_tesla_sign_in_comes_back_to_the_checklist(client, monkeypatch):
    client.post("/login", data={"passcode": "hello1234"})
    r = client.get("/api/link/oauth/callback?error=access_denied", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/setup?why=Tesla+sign-in+failed")
    monkeypatch.delenv("EV_ONE_SERVER")
    assert client.get("/api/link/oauth/callback?error=x", follow_redirects=False).status_code == 400


def test_setup_scripts_parse_and_only_make_the_free_server():
    d = ROOT / "scripts" / "setup"
    for f in ("cloud.sh", "server.sh", "ev"):
        subprocess.run(["bash", "-n", str(d / f)], check=True)
    cloud = (d / "cloud.sh").read_text()
    assert cloud.count("instances create") == 1
    for need in ("--machine-type=e2-micro", "--boot-disk-type=pd-standard",
                 "--boot-disk-size=30GB", "REGION=us-central1", "--network-tier=STANDARD"):
        assert need in cloud


def test_sqlite_file_uses_a_write_ahead_log(monkeypatch, tmp_path):
    from app import database
    monkeypatch.setattr(get_settings(), "database_url", f"sqlite:///{tmp_path}/t.db")
    with database._make_engine().connect() as c:
        assert c.exec_driver_sql("pragma journal_mode").scalar() == "wal"
