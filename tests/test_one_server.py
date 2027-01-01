"""The one-server setup: its checklist, its status for the box, its scripts."""
from __future__ import annotations

import json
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


@pytest.fixture
def old_app(monkeypatch):
    """An install on Render, about to hand its settings to its receiver box."""
    from app import move_out
    from app.main import app
    monkeypatch.delenv("EV_ONE_SERVER", raising=False)
    s = get_settings()
    for k, v in {"app_passcode": "hello1234", "sync_key": "k" * 48,
                 "tesla_client_id": "id-1", "tesla_client_secret": "sec-1"}.items():
        monkeypatch.setattr(s, k, v)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/db")
    monkeypatch.setenv("GOOGLE_MAPS_KEY", "AIza1")
    monkeypatch.setenv("SOME_OTHER_SECRET", "no")
    monkeypatch.setitem(move_out._allowed, "until", 0.0)
    init_db()
    return TestClient(app, follow_redirects=False)


def test_the_settings_need_both_the_boxs_key_and_a_tap(old_app):
    url, key = "/api/move/settings", {"X-Sync-Key": "k" * 48}
    assert old_app.get(url).status_code == 401
    assert old_app.get(url + "?key=" + "k" * 48).status_code == 403  # header only
    assert old_app.get(url, headers=key).status_code == 202
    # No tap without the passcode, and the passcode alone gets no settings.
    assert old_app.post("/allow").status_code == 303
    assert old_app.get(url, headers=key).status_code == 202
    old_app.post("/login", data={"passcode": "hello1234"})
    assert "Allow the move" in old_app.get("/allow").text
    assert "Allowed" in old_app.post("/allow", data={"history": "1"}).text
    assert old_app.get(url).status_code == 403
    d = old_app.get(url, headers=key).json()
    assert d["TESLA_CLIENT_SECRET"] == "sec-1" and d["COPY_FROM"].startswith("postgresql")
    assert d["extra"]["GOOGLE_MAPS_KEY"] == "AIza1" and "SOME_OTHER_SECRET" not in d["extra"]
    assert old_app.get(url, headers=key).status_code == 202  # good for one answer


def test_the_tap_runs_out_and_can_leave_the_history(old_app, monkeypatch):
    from app import move_out
    url, key = "/api/move/settings", {"X-Sync-Key": "k" * 48}
    old_app.post("/login", data={"passcode": "hello1234"})
    old_app.post("/allow")
    assert old_app.get(url, headers=key).json()["COPY_FROM"] == ""
    old_app.post("/allow")
    now = move_out.time.monotonic()
    monkeypatch.setattr(move_out.time, "monotonic", lambda: now + move_out.ALLOWED_SEC + 1)
    assert old_app.get(url, headers=key).status_code == 202


def test_a_short_passcode_is_not_carried_to_the_open_internet(old_app, monkeypatch):
    monkeypatch.setattr(get_settings(), "app_passcode", "1234")
    r = old_app.get("/api/move/settings", headers={"X-Sync-Key": "k" * 48})
    assert r.status_code == 409 and "shorter than 6" in r.json()["detail"]


@pytest.mark.parametrize("busy_for", [0, 1, 3])
def test_waiting_for_ubuntus_own_updates_carries_on_after(busy_for, tmp_path):
    # It waited, then ended the whole setup without a word: the wait's last
    # test was false, and under `set -e` that was the script's last step.
    src = (ROOT / "scripts/telemetry/01-vm-setup.sh").read_text()
    fn = src[src.index("wait_for_apt() {"):]
    fn = fn[:fn.index("\n}") + 2]
    f = tmp_path / "w.sh"
    f.write_text("set -euo pipefail\nn=0\nfuser() { n=$((n+1)); [ $n -le %d ]; }\n"
                 "sleep() { :; }\ndie() { echo \"$1\"; exit 1; }\n%s\nwait_for_apt\necho on\n"
                 % (busy_for, fn))
    r = subprocess.run(["bash", str(f)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.endswith("on\n"), r.stdout + r.stderr


def test_readings_copied_from_another_server_are_not_the_car_sending(client, box, monkeypatch):
    # A moved install said "The car is sending" about a car with no signal: the
    # old server's last readings had come across with the history.
    import json

    from app.api import routes
    monkeypatch.setattr(state, "active_token", lambda s: "tok")
    monkeypatch.setattr(state, "active_vin", lambda s: VIN)
    monkeypatch.setattr(one_server, "key_paired", lambda s, v: True)
    monkeypatch.setattr(routes, "_LIVE_MEM", {})

    def heard(ts):
        with SessionLocal() as s:
            state.put(s, state.TELEMETRY_LATEST_KEY, json.dumps({VIN: {"Soc": 50}}))
            state.put(s, state.TELEMETRY_SEEN_KEY, json.dumps({"last_record_ts_by_vin": {VIN: ts}}))
            s.commit()
    try:
        heard(1000.0)
        st = _status(client)
        assert (st["arriving"], st["ready"], st["history"]) == (False, False, True)
        (box / "connect.json").write_text('{"state":"sent","text":"ok","at":2000}')
        assert _status(client)["arriving"] is False
        # The app itself still opens on the dashboard: there is a history.
        client.post("/login", data={"passcode": "hello1234"})
        assert client.get("/", follow_redirects=False).status_code == 200
        heard(2005.0)
        assert _status(client)["ready"] is True
        heard(1000.0)
        routes._LIVE_MEM[VIN] = {"Location": {"latitude": 5.3, "longitude": 100.3}}
        assert _status(client)["arriving"] is False   # put there by a restart
        routes._LIVE_MEM[VIN]["_t"] = 2005.0
        assert _status(client)["arriving"] is True
    finally:
        with SessionLocal() as s:
            state.put(s, state.TELEMETRY_LATEST_KEY, "")
            state.put(s, state.TELEMETRY_SEEN_KEY, "")
            s.commit()


def test_the_charts_page_is_what_its_script_writes():
    # Edited in scripts/build_flow.py, never in the page.
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_flow", ROOT / "scripts/build_flow.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.OUT.read_text(encoding="utf-8") == mod.PAGE


def test_every_guide_file_the_setup_guide_links_to_is_there():
    import re
    html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
    names = set(re.findall(r"/static/docs/([\w.-]+)", html))
    assert {"quick-setup.html", "how-it-works.html", "app-tour.mp4", "user-guide.pdf"} <= names
    assert [n for n in names if not (ROOT / "app/static/docs" / n).is_file()] == []


def test_the_trend_alerts_run_by_themselves_once_a_morning(box, monkeypatch):
    # Nothing called /api/alerts/check on a one-server install: the outside
    # cron that did was switched off with the rest.
    from datetime import datetime

    from app.api import routes
    calls, clock = [], [datetime(2026, 12, 26, 8, 59)]
    monkeypatch.setattr(routes, "alerts_check", lambda **kw: calls.append(kw["days"]))
    monkeypatch.setattr(routes.sync_mod, "now_local", lambda: clock[0])
    with SessionLocal() as s:
        state.put(s, state.ALERTS_CHECK_DAY_KEY, "")
        assert routes._auto_check_alerts(s) is False          # too early
        clock[0] = datetime(2026, 12, 26, 9, 5)
        assert routes._auto_check_alerts(s) is True
        assert routes._auto_check_alerts(s) is False          # once a day
        clock[0] = datetime(2026, 12, 27, 14, 0)
        monkeypatch.setattr(routes, "alerts_check", lambda **kw: 1 / 0)
        assert routes._auto_check_alerts(s) is False          # a fault stays here
        monkeypatch.delenv("EV_ONE_SERVER")
        clock[0] = datetime(2026, 12, 28, 14, 0)
        assert routes._auto_check_alerts(s) is False          # a cron does it there
        state.put(s, state.ALERTS_CHECK_DAY_KEY, "")
        s.commit()
    assert calls == [30]


def test_a_drive_under_way_is_reported_until_the_car_goes_quiet(client, monkeypatch):
    import time

    from app.api import routes
    monkeypatch.setattr(state, "active_token", lambda s: "tok")
    monkeypatch.setattr(state, "active_vin", lambda s: VIN)
    monkeypatch.setattr(one_server, "key_paired", lambda s, v: True)
    trip = [{"ts": 1}]
    monkeypatch.setattr(routes, "_shadow_open", lambda s, v: (trip[0], None))
    monkeypatch.setattr(routes, "_LIVE_MEM", {VIN: {"_t": time.time() - 60}})
    assert _status(client)["driving"] is True
    routes._LIVE_MEM[VIN]["_t"] = time.time() - 3600          # lost signal long ago
    assert _status(client)["driving"] is False
    routes._LIVE_MEM[VIN]["_t"], trip[0] = time.time(), None  # parked, still sending
    assert _status(client)["driving"] is False


def _box(tmp_path, when="never"):
    """scripts/setup/ev on a pretend server: its folders under tmp_path, and
    every program that would touch the real one replaced by a note in log."""
    for d in ("etc", "src/scripts/setup", "src/scripts/telemetry", "data", "bin", "run", "units", "lib", "bridge"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "etc" / "running").write_text("a" * 40)
    (tmp_path / "etc" / "branch").write_text("main")
    (tmp_path / "etc" / "sync.key").write_text("k")
    text = (ROOT / "scripts" / "setup" / "ev").read_text().replace('"$(id -u)" -eq 0', "0 -eq 0")
    for a, b in (("/etc/ev-analyzer", "etc"), ("/opt/ev-analyzer", "src"), ("/var/lib/ev-analyzer", "data"),
                 ("/usr/local/lib/ev-analyzer", "lib"), ("/usr/local/bin/ev", "ev"), ("/run/ev-", "run/ev-"),
                 ("/var/log/", "run/"), ("/etc/systemd/system", "units"), ("/opt/tesla-bridge", "bridge"),
                 ("/var/run/reboot-required", "run/reboot-required")):
        text = text.replace(a, f"{tmp_path}/{b}")
    (tmp_path / "ev").write_text(text)
    (tmp_path / "src/scripts/setup/ev").write_text(text)
    for f in ("02-configure-vehicle.sh", "bridge.py"):
        t = (ROOT / "scripts" / "telemetry" / f).read_text()
        for d in ("lib", "src/scripts/telemetry"):
            (tmp_path / d / f).write_text(t)
    (tmp_path / "bridge/bridge.py").write_text("old")
    log = tmp_path / "log"
    stubs = {
        "git": f'case "$*" in *rev-parse*) echo {"b" * 40};; esac',
        "docker": f'echo "docker-$1" >> {log}',
        "systemctl": f'echo "systemctl-$1" >> {log}',
        "sleep": ":", "fuser": "exit 1", "sysctl": ":", "free": "echo Mem: 4096",   # big enough to need no swap
        # The app's status: driving from the start, or once the build is done.
        "curl": f"""case "$*" in *"-K -"*) cat >/dev/null;; esac
          case "$*" in *setup/status*)
          case {when} in never) d=false;; before) d=true;; down) exit 7;;
            during) grep -q build {log} 2>/dev/null && d=true || d=false;; esac
          echo "{{\\"driving\\":$d}}";; esac""",
    }
    for name, body in stubs.items():
        f = tmp_path / "bin" / name
        f.write_text("#!/bin/bash\n" + body + "\n")
        f.chmod(0o755)

    def run(*args):
        log.write_text("")
        r = subprocess.run(["bash", str(tmp_path / "ev"), *args], capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
                                "SWAPFILE": f"{tmp_path}/swapfile", "SYSCTL_CONF": f"{tmp_path}/sysctl.conf", "FSTAB": f"{tmp_path}/fstab"})
        assert r.returncode == 0, r.stderr
        said = tmp_path / "data" / "update.json"
        return log.read_text().split(), json.loads(said.read_text()) if said.exists() else {}
    return run


@pytest.mark.parametrize("when,arg,restarted,state_", [
    ("never", "auto", True, "done"), ("before", "auto", False, "driving"),
    ("during", "auto", False, "driving"), ("before", "", True, "done"), ("down", "auto", True, "done")])
def test_an_automatic_update_waits_for_the_end_of_a_drive(tmp_path, when, arg, restarted, state_):
    did, said = _box(tmp_path, when)("update", *([arg] if arg else []))
    assert ("docker-run" in did) is restarted
    assert ((tmp_path / "etc" / "running").read_text().strip() == "b" * 40) is restarted
    assert said["state"] == state_
    if when == "during":
        assert "docker-build" in did


def test_the_apps_buttons_reach_the_server(tmp_path, monkeypatch):
    run, ask = _box(tmp_path), tmp_path / "data" / "update.request"
    monkeypatch.setattr(one_server, "_SCRIPTS", tmp_path / "src" / "scripts")

    did, said = run("connect")
    assert "docker-run" not in did and said == {}          # nobody asked
    ask.write_text("update")
    did, said = run("connect")
    assert "docker-run" in did and said["state"] == "done" and not ask.exists()
    assert not one_server.tools_new(said)
    # The timer leaves the server's own tools alone; a tap brings them.
    new = (tmp_path / "src/scripts/setup/ev").read_text() + "# newer\n"
    (tmp_path / "src/scripts/setup/ev").write_text(new)
    (tmp_path / "src/scripts/telemetry/bridge.py").write_text("# newer\n")
    _, said = run("update", "auto")
    assert said["state"] == "current" and one_server.tools_new(said)
    assert (tmp_path / "ev").read_text() != new
    ask.write_text("update")
    did, said = run("connect")
    assert (tmp_path / "ev").read_text() == new and not one_server.tools_new(said)
    assert (tmp_path / "bridge/bridge.py").read_text() == "# newer\n"
    assert "ev update auto" in (tmp_path / "units/ev-update.service").read_text()
    # Restarting the app, and the server; anything else is ignored.
    ask.write_text("restart")
    assert run("connect")[0] == ["docker-restart"]
    ask.write_text("reboot")
    did, said = run("connect")
    assert did == ["systemctl-reboot"] and said["state"] == "rebooting"
    assert run("connect")[1]["state"] == "done"
    ask.write_text("$(touch x); rm")
    assert run("connect")[0] == [] and not ask.exists()


def test_one_tap_brings_back_the_swap_a_restart_lost(tmp_path):
    """An older script made the swap file but never listed it in fstab: after
    a restart the 1 GB server ran with none, and stopped answering."""
    run, tab, file = _box(tmp_path), tmp_path / "fstab", tmp_path / "swapfile"
    for name, body in {
            "free": "echo Mem: 953",
            "df": "echo h; echo x x x 9000",
            "fallocate": 'echo fallocate >> LOG; touch "$3"', "mkswap": "echo mkswap >> LOG",
            "swapon": 'case "$1" in --show*) cat ON 2>/dev/null;; *) echo swapon >> LOG; echo "$1" > ON;; esac'}.items():
        f = tmp_path / "bin" / name
        f.write_text("#!/bin/bash\n" + body.replace("LOG", f"{tmp_path}/log").replace("ON", f"{tmp_path}/on") + "\n")
        f.chmod(0o755)
    tab.write_text("LABEL=root / ext4 defaults 0 1\n")
    file.touch()                                      # there, but off and unlisted
    (tmp_path / "src/scripts/setup/ev").write_text((tmp_path / "ev").read_text() + "# newer\n")
    (tmp_path / "data" / "update.request").write_text("update")
    did, said = run("connect")
    assert "swapon" in did and "fallocate" not in did and "mkswap" not in did
    line = f"{file} none swap sw 0 0"
    assert tab.read_text().splitlines().count(line) == 1 and "LABEL=root" in tab.read_text()
    assert said["state"] == "done"
    did, _ = run("refresh")                           # already right: nothing done twice
    assert "swapon" not in did and tab.read_text().splitlines().count(line) == 1
    # A server that never had one gets it.
    file.unlink(); (tmp_path / "on").unlink(); tab.write_text("")
    did, _ = run("refresh")
    # And it is for the busy moments: the app stays in memory.
    assert "docker-update" in did and "vm.swappiness = 10" in (tmp_path / "sysctl.conf").read_text()
    assert [d for d in did if d in ("fallocate", "mkswap", "swapon")] == ["fallocate", "mkswap", "swapon"]
    assert line in tab.read_text()


def test_one_tap_turns_googles_ops_agent_off_once(tmp_path):
    run, ctl = _box(tmp_path), tmp_path / "bin" / "systemctl"
    (tmp_path / "bin/free").write_text("#!/bin/bash\necho Mem: 953\n")
    (tmp_path / "bin/swapon").write_text(f"#!/bin/bash\necho {tmp_path}/swapfile\n")
    (tmp_path / "bin/swapon").chmod(0o755)
    (tmp_path / "swapfile").touch()

    def agent(there):
        ctl.write_text(f"""#!/bin/bash
echo "$*" | tr ' ' '_' >> {tmp_path}/log
case "$*" in is-enabled*ops-agent*) exit {0 if there else 1};; esac""")
        return [x for x in run("refresh")[0] if "ops-agent" in x and "is-enabled" not in x]
    assert agent(False) == []                         # a server without it
    off = agent(True)
    assert off == ["disable_--now_google-cloud-ops-agent.service", "stop_google-cloud-ops-agent*"]
    assert agent(True) == []                          # turned on again by hand: left on


def test_new_telemetry_reaches_the_car_from_one_tap(tmp_path):
    """A field added to what the car sends: Update now fetches the new list and
    sends it to the car, with nothing typed on the server."""
    run, ask = _box(tmp_path), tmp_path / "data" / "update.request"
    lib, src = (tmp_path / d / "02-configure-vehicle.sh" for d in ("lib", "src/scripts/telemetry"))
    (tmp_path / "bin/curl").write_text("""#!/bin/bash
case "$*" in *"-K -"*) cat >/dev/null;; esac   # as the real one reads its settings
case "$*" in *setup/status*) echo '{"driving":false,"linked":true,"paired":true}';; esac
""")
    sent = tmp_path / "sent"
    lib.write_text(f"echo old >> {sent}\n")
    (tmp_path / "etc/connected").write_text("1")          # the car has the old list
    src.write_text(lib.read_text())
    ask.write_text("update")
    run("connect")
    assert not sent.exists()                               # nothing new for the car
    src.write_text(f"echo new >> {sent}\n")
    run("update", "auto")
    run("connect")
    assert not sent.exists()                               # the timer leaves it for a tap
    ask.write_text("update")
    run("connect")
    run("connect")
    assert sent.read_text() == "new\n"                    # once, in the same minute
    assert json.loads((tmp_path / "data/connect.json").read_text())["state"] == "sent"


def test_the_extra_readings_switch_reaches_the_list_for_the_car(tmp_path):
    run = _box(tmp_path)
    (tmp_path / "bin/curl").write_text("""#!/bin/bash
case "$*" in *"-K -"*) cat >/dev/null;; esac   # as the real one reads its settings
case "$*" in *setup/status*) echo '{"driving":false,"linked":true,"paired":true}';; esac
""")
    (tmp_path / "lib/02-configure-vehicle.sh").write_text(f"echo $TELEMETRY_EXTRAS >> {tmp_path}/sent\n")
    run("connect")
    (tmp_path / "data/extras.off").write_text("off")
    run("connect")                                         # nothing asked: nothing sent
    (tmp_path / "data/connect.request").write_text("1")
    run("connect")
    assert (tmp_path / "sent").read_text().split() == ["1", "0"]


def test_new_telemetry_waits_while_the_car_is_driven(tmp_path):
    run = _box(tmp_path, "before")
    (tmp_path / "src/scripts/telemetry/02-configure-vehicle.sh").write_text("echo new\n")
    run("refresh")
    assert not (tmp_path / "etc/resend").exists()
    assert (tmp_path / "lib/02-configure-vehicle.sh").read_text() != "echo new\n"


@pytest.mark.parametrize("when,needed,reboots", [("never", True, True), ("never", False, False), ("before", True, False)])
def test_the_server_restarts_at_night_only_when_ubuntu_asks_and_nobody_drives(tmp_path, when, needed, reboots):
    run = _box(tmp_path, when)
    if needed:
        (tmp_path / "run" / "reboot-required").write_text("")
    assert ("systemctl-reboot" in run("night")[0]) is reboots


def test_a_waiting_update_is_told_once_by_day_and_not_during_a_drive(client, box, monkeypatch):
    from datetime import datetime

    from app import notifications, sync
    from app.api import routes
    from app.database import SessionLocal

    sent, hour, drives = [], [8], [False]
    monkeypatch.setattr(notifications, "notify", lambda s, title, body, tag=None: sent.append(tag))
    monkeypatch.setattr(sync, "now_local", lambda: datetime(2026, 12, 27, hour[0], 5))
    monkeypatch.setattr(one_server, "driving", lambda s: drives[0])

    def look():
        with SessionLocal() as s:
            return routes._tell_tools_waiting(s)

    hour[0] = 10
    (box / "update.json").write_text(json.dumps({"state": "done", "tools": one_server._my_tools()}))
    assert not look()                                    # nothing waits
    (box / "update.json").write_text('{"state":"done","tools":"old"}')
    for h in (8, 21):
        hour[0] = h
        assert not look()                                # nobody is woken
    hour[0], drives[0] = 10, True
    assert not look()
    drives[0] = False
    (box / "update.request").write_text("update")
    assert not look()                                    # already tapped
    (box / "update.request").unlink()
    assert look() and not look() and sent == ["server-update"]
    monkeypatch.setattr(one_server, "_my_tools", lambda: "newer")
    assert look() and len(sent) == 2                     # the next one is told again


def test_the_server_buttons_need_the_passcode_and_a_parked_car(client, box, monkeypatch):
    key = {"x-sync-key": "k" * 48}
    assert client.post("/api/server/update", headers=key).status_code == 401
    client.post("/login", data={"passcode": "hello1234"})
    assert client.get("/api/server").json()["can"] is False   # its tools are older than the buttons
    assert client.post("/api/server/update").status_code == 404
    (box / "update.json").write_text('{"state":"done","text":"ok","at":1,"tools":"x"}')
    st = client.get("/api/server").json()
    assert st["can"] and st["tools_new"] and not st["waiting"]
    assert client.post("/api/server/update").json()["ok"] and (box / "update.request").read_text() == "update"
    assert client.get("/api/server").json()["waiting"]
    assert client.post("/api/server/rm").status_code == 422
    monkeypatch.setattr(one_server, "driving", lambda s: True)
    assert client.post("/api/server/reboot").status_code == 409
    assert (box / "update.request").read_text() == "update"
    assert client.post("/api/server/update?anyway=true").status_code == 200
    assert (box / "update.request").read_text() == "update-anyway"
