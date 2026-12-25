"""The one-server setup: its checklist, its status for the box, its scripts."""
from __future__ import annotations

import os
import subprocess
import sys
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
    one_server._asking_since.clear()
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
    # Signed in but nothing from the car yet: still the checklist.
    monkeypatch.setattr(state, "active_token", lambda s: "tok")
    monkeypatch.setattr(state, "active_vin", lambda s: VIN)
    monkeypatch.setattr(one_server, "_arriving", lambda s, v: False)
    assert client.get("/", follow_redirects=False).status_code == 303
    monkeypatch.setattr(one_server, "_arriving", lambda s, v: True)
    assert client.get("/", follow_redirects=False).status_code == 200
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


def test_the_guides_agree_on_the_setup_line_and_its_examples():
    line = "bash &lt;(curl -sL https://chuahph.github.io/EV-Analyzer/setup)"
    page = (ROOT / "app/static/docs/quick-setup.html").read_text()
    guide = (ROOT / "app/static/index.html").read_text()
    cloud = (ROOT / "scripts/setup/cloud.sh").read_text()
    for text in (page, guide):
        assert line in text
        for example in ("https://my-ev.xyz/api/link/oauth/callback", "203.0.113.25",
                        "BlueCar-2468", "telemetry"):
            assert example in text
        # The example shows the questions as the script really asks them.
        for q in ("Your web name, e.g. my-ev.xyz", "Tesla Client ID",
                  "Tesla Client Secret (hidden as you paste)",
                  "Make up a passcode for your app (6 or more)"):
            assert q in text and q in cloud


def test_a_car_tesla_skipped_is_not_taken_as_connected():
    """Tesla answers 200 and names a car it left out under skipped_vehicles."""
    s = (ROOT / "scripts/telemetry/02-configure-vehicle.sh").read_text()
    sent = s.index("skipped_vehicles? //")
    assert s.index("fields sent:") < sent < s.index('say "Checking whether the car has it yet"')
    for reason in ("missing_key", "max_configs", "unsupported_firmware", "unsupported_hardware"):
        assert f'die "{reason}: ' in s


def test_an_unapproved_key_is_asked_about_less_and_less(box, monkeypatch):
    """Every question to Tesla may cost: at once a minute for ever, a sign-in
    left without approving the key would run up a bill."""
    clock, asked = [1000.0], []

    class R:
        def raise_for_status(self): ...
        def json(self): return {"response": {"unpaired_vins": [VIN]}}

    monkeypatch.setattr(one_server.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(one_server.httpx, "post", lambda *a, **k: asked.append(clock[0]) or R())
    with SessionLocal() as s:
        for _ in range(24 * 60):           # the box, once a minute for a day
            assert one_server.key_paired(s, VIN) is False
            clock[0] += 60
    assert 15 < len(asked) < 70
    one_server.setup_page()                # looking again: asked at once
    n = len(asked)
    with SessionLocal() as s:
        one_server.key_paired(s, VIN)
    assert len(asked) == n + 1


def test_the_car_is_told_to_trust_more_than_todays_certificate():
    d = ROOT / "scripts" / "telemetry"
    two, one = (d / "02-configure-vehicle.sh").read_text(), (d / "01-vm-setup.sh").read_text()
    assert "ISRG_Root_*.crt" in two and "/etc/tesla/car-trusts.pem" in two
    assert "openssl verify -CAfile /etc/tesla/car-trusts.pem" in one


def _run_copy(src, dst):
    env = {**os.environ, "COPY_FROM": f"sqlite:///{src}", "DATABASE_URL": f"sqlite:///{dst}"}
    return subprocess.run([sys.executable, "-m", "app.copy_db"], cwd=ROOT, env=env,
                          capture_output=True, text=True)


def test_moving_copies_the_history_but_not_the_tesla_sign_in(tmp_path):
    src, dst = tmp_path / "old.db", tmp_path / "new.db"
    from sqlalchemy import create_engine, insert, select

    from app import models
    from app.database import Base
    eng = create_engine(f"sqlite:///{src}")
    Base.metadata.create_all(eng)
    settings = Base.metadata.tables["settings"]
    with eng.begin() as c:
        for k in (state.TOKEN_KEY, state.REFRESH_KEY, "rates"):
            c.execute(insert(settings).values(key=k, value="v"))
        c.execute(insert(models.Vehicle.__table__).values(id=1, vin=VIN))
    r = _run_copy(src, dst)
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("copied 0 trips")
    with create_engine(f"sqlite:///{dst}").connect() as c:
        assert set(c.execute(select(settings.c.key)).scalars()) == {"rates"}
        assert c.execute(select(models.Vehicle.__table__.c.vin)).scalar() == VIN
    again = _run_copy(src, dst)
    assert again.returncode != 0 and "nothing copied" in again.stderr


def test_the_move_script_is_served_and_keeps_the_code_readable(client):
    client.cookies.clear()
    r = client.get("/move")
    assert r.status_code == 200 and r.text.startswith("#!/usr/bin/env bash")
    subprocess.run(["bash", "-n", str(ROOT / "scripts/setup/move.sh")], check=True)
    # A private umask while fetching the code leaves the container, which runs
    # as another user, unable to read it. Only secrets are written under 077.
    bare = [ln for ln in r.text.splitlines() if ln.startswith("umask")]
    assert bare and all(ln.startswith("umask 022") for ln in bare)
