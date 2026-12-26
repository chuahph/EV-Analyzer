"""The Car Health card's readings (app/car_extras.py)."""
from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import car_extras, state
from app.api import routes
from app.config import get_settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models import CarDay, Drive, Vehicle
from app.sync import now_local

ROOT, VIN = Path(__file__).resolve().parent.parent, "CARHEALTH00000001"


@pytest.fixture
def car(monkeypatch):
    init_db()
    s = get_settings()
    monkeypatch.setattr(s, "app_passcode", "")
    monkeypatch.setattr(s, "charge_soon_min", 10.0)
    monkeypatch.setattr(routes, "_extras_charging", {})
    monkeypatch.setattr(routes, "_readings", {"n": 0, "at": 0.0})
    monkeypatch.setattr(car_extras, "now_local", lambda: now_local().replace(hour=14))
    told = []
    monkeypatch.setattr(routes.notifications, "notify", lambda s, title, body, tag=None: told.append((tag, body)) or 0)
    keys = (state.TELEMETRY_LATEST_KEY, state.TELEMETRY_SHADOW_KEY, state.TELEMETRY_CHARGE_SHADOW_KEY,
            state.TELEMETRY_USAGE_KEY, state.scoped(state.CAR_EXTRAS_KEY, VIN))

    def wipe(db):
        for v in db.query(Vehicle).filter_by(vin=VIN):
            db.query(CarDay).filter_by(vehicle_id=v.id).delete()
            db.query(Drive).filter_by(vehicle_id=v.id).delete()
            db.delete(v)
        for k in keys:
            state.put(db, k, "")
        db.commit()

    with SessionLocal() as db:
        wipe(db)
        v = Vehicle(vin=VIN, name="Test car")
        db.add(v)
        db.commit()
        monkeypatch.setattr(routes, "_first_vehicle", lambda session: session.get(Vehicle, v.id))
        yield TestClient(app), told, v.id
        db.rollback()
        wipe(db)


def _send(client, ago=0.0, signals=None, **fields):
    def val(v):
        kind = ("tireLocationValue" if isinstance(v, dict) else "booleanValue" if isinstance(v, bool)
                else "invalid" if v is None else "stringValue" if isinstance(v, str) else "doubleValue")
        return {kind: True if v is None else v}
    rec = {"vin": VIN, "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago)),
           "data": [{"key": k, "value": val(v)} for k, v in fields.items()]}
    r = client.post("/api/telemetry", json={"records": [rec], **({"signals": signals} if signals else {})})
    assert r.status_code == 200, r.text


PARKED = {"Gear": "ShiftStateP", "DetailedChargeState": "DetailedChargeStateDisconnected", "BatteryLevel": 62.0,
          "Soc": 62.0, "Odometer": 1000.0, "EnergyRemaining": 40.0}


def test_only_what_the_car_sent_is_shown(car):
    client, told, _ = car
    assert client.get("/api/car-extras").json() == {}
    _send(client, **PARKED)
    assert client.get("/api/car-extras").json() == {}
    _send(client, TpmsPressureFl=2.9, TpmsPressureFr=2.875, TpmsPressureRl=2.9, TpmsPressureRr=None,
          Version="2026.44.3 abc123", ModuleTempMax=41.5, BrickVoltageMax=3.912, BrickVoltageMin=3.9)
    d = client.get("/api/car-extras").json()
    assert set(d) == {"tyres", "software", "heat", "cells"}
    assert d["tyres"]["each"]["fl"] == {"bar": 2.9, "psi": 42, "warning": None, "lost_bar": None}
    assert "rr" not in d["tyres"]["each"]                      # invalid: no reading, not 0
    assert d["software"]["version"] == "2026.44.3"
    assert (d["cells"]["mv"], d["cells"]["soc"], d["heat"]["top_c"]) == (12, 62.0, 42)
    assert told == []


def test_teslas_own_tyre_warning_is_told_once(car):
    client, told, _ = car
    _send(client, **PARKED, TpmsPressureFl=2.3, TpmsSoftWarnings={"frontLeft": True, "frontRight": False})
    _send(client, TpmsSoftWarnings={"frontLeft": True})
    assert [t for t, _ in told] == ["tyre-warning"] and "front left" in told[0][1]
    assert client.get("/api/car-extras").json()["tyres"]["each"]["fl"]["warning"] == "low"
    _send(client, TpmsHardWarnings={"front_left": True})
    assert len(told) == 2 and "Do not drive far" in told[1][1]
    _send(client, TpmsSoftWarnings={"frontLeft": False}, TpmsHardWarnings={})
    _send(client, TpmsSoftWarnings={"rearRight": True})
    assert len(told) == 3 and "rear right" in told[2][1]


def test_a_slow_leak_is_one_tyre_against_the_others(car):
    client, told, vid = car
    today = now_local().date()
    with SessionLocal() as db:
        for k in range(1, 8):      # all four move together with the weather
            w = 0.1 * (k % 3)
            db.add(CarDay(vehicle_id=vid, day=today - timedelta(days=k), tyre_fl=2.9 + w, tyre_fr=2.9 + w,
                          tyre_rl=2.85 + w, tyre_rr=2.9 + w))
        db.commit()
    cold = dict(TpmsPressureFl=2.6, TpmsPressureFr=2.6, TpmsPressureRl=2.55)
    _send(client, **PARKED, **cold, TpmsPressureRr=2.6)
    assert told == []                                          # a cold day is no leak
    _send(client, TpmsPressureRr=2.4)
    _send(client, TpmsPressureRr=2.375)
    assert [t for t, _ in told] == ["tyre-leak"] and "rear right" in told[0][1]
    assert client.get("/api/car-extras").json()["tyres"]["each"]["rr"]["lost_bar"] >= 0.12


def test_cells_are_read_only_at_rest_and_together(car):
    client, _, _ = car
    _send(client, **{**PARKED, "Gear": "ShiftStateD", "VehicleSpeed": 40.0}, BrickVoltageMax=3.95, BrickVoltageMin=3.80)
    _send(client, **{**PARKED, "VehicleSpeed": 0.0})
    assert "cells" not in client.get("/api/car-extras").json()  # under load
    _send(client, BrickVoltageMax=4.0, BrickVoltageMin=0.0)     # nonsense
    assert "cells" not in client.get("/api/car-extras").json()
    _send(client, BrickVoltageMax=3.91, BrickVoltageMin=3.9)
    assert client.get("/api/car-extras").json()["cells"]["mv"] == 10


def test_charging_says_when_it_ends_and_warns_once(car, monkeypatch):
    client, told, _ = car
    on = {**PARKED, "DetailedChargeState": "DetailedChargeStateCharging"}
    _send(client, **on, TimeToFullCharge=1.5)
    c = client.get("/api/car-extras").json()["charge"]
    assert 88 <= c["minutes"] <= 90 and told == []
    _send(client, TimeToFullCharge=0.15)
    _send(client, TimeToFullCharge=0.10)
    assert [t for t, _ in told] == ["charge-soon"]
    _send(client, DetailedChargeState="DetailedChargeStateComplete")
    assert "charge" not in client.get("/api/car-extras").json()
    # Another session, at night: shown, not told.
    monkeypatch.setattr(car_extras, "now_local", lambda: now_local().replace(hour=2))
    _send(client, DetailedChargeState="DetailedChargeStateCharging", TimeToFullCharge=0.1)
    assert len(told) == 1 and "charge" in client.get("/api/car-extras").json()


def test_software_ready_and_wh_per_km_around_a_change(car):
    client, told, vid = car
    today = now_local().date()
    with SessionLocal() as db:
        for k in range(60, 0, -1):
            db.add(CarDay(vehicle_id=vid, day=today - timedelta(days=k), software="2026.40" if k > 25 else "2026.44"))
            t = datetime.now() - timedelta(days=k)
            db.add(Drive(vehicle_id=vid, start_time=t, end_time=t + timedelta(minutes=20), distance_km=20.0,
                         duration_min=20, start_soc=60, end_soc=55, energy_used_kwh=3.0 if k > 25 else 2.8))
        db.commit()
    s = client.get("/api/car-extras").json()["software"]
    assert (s["version"], s["before"], s["after"]) == ("2026.44", 150, 140)
    _send(client, **PARKED, SoftwareUpdateVersion="2026.48.1")
    _send(client, SoftwareUpdateVersion="2026.48.1")
    assert [t for t, _ in told] == ["software"]
    assert client.get("/api/car-extras").json()["software"]["ready"] == "2026.48.1"
    _send(client, SoftwareUpdateVersion=" ", Version="2026.48.1 xyz")
    assert client.get("/api/car-extras").json()["software"]["ready"] is None


def test_regen_is_the_counters_rise(car):
    client, _, vid = car
    with SessionLocal() as db:
        db.add(CarDay(vehicle_id=vid, day=now_local().date() - timedelta(days=10), regen_kwh=1000.0))
        db.commit()
    _send(client, **PARKED, LifetimeEnergyGainedRegen=1025.5)
    assert client.get("/api/car-extras").json()["regen"] == {"kwh": 25.5, "days": 10}


def test_a_fault_here_never_costs_the_cars_data(car, monkeypatch):
    client, _, _ = car
    monkeypatch.setattr(car_extras, "take", lambda *a, **k: 1 / 0)
    _send(client, **PARKED, TpmsPressureFl=2.9)                # answered 200
    with SessionLocal() as db:
        assert json.loads(state.get(db, state.TELEMETRY_LATEST_KEY))[VIN]["TpmsPressureFl"] == 2.9
    client.post("/api/telemetry", json={"records": [{"vin": VIN, "createdAt": "x", "data": [{"key": None}, 5]}],
                                        "signals": "many"})


def test_the_months_readings_are_counted_and_a_high_month_is_told(car):
    client, told, _ = car
    assert client.get("/api/settings").json()["usage"] is None
    _send(client, **PARKED, signals=300_000)
    u = client.get("/api/settings").json()["usage"]
    assert (u["readings"], u["usd"], u["free_usd"]) == (300_000, 2.0, 10.0)
    routes._readings["at"] = 0.0
    _send(client, signals=950_000, Soc=61.0)
    routes._readings["at"] = 0.0
    _send(client, signals=10, Soc=60.0)
    assert [t for t, _ in told] == ["tesla-usage"]


def _list(extras):
    """The list 02-configure-vehicle.sh would send the car."""
    text = (ROOT / "scripts/telemetry/02-configure-vehicle.sh").read_text()
    a, b = text.index('EXTRA_FIELDS=""'), text.index("# Belt and braces behind the level file")
    fields = re.search(r'    "fields": \{.*?\n    \}\n', text, re.S).group(0)
    sh = ("die() { exit 9; }; say() { :; }\nFAST_GEAR=1 FAST_DRIVE=1 FAST_LOC=1 FAST_LEVEL=10 FAST_RANGE=10\n"
          + text[a:b] + "\ncat <<EOF\n{" + fields + "}\nEOF\n")
    out = subprocess.run(["bash", "-euc", sh], capture_output=True, text=True, check=True,
                         env={"PATH": "/usr/bin:/bin", "TELEMETRY_EXTRAS": extras}).stdout
    return json.loads(out)["fields"]


def test_the_switch_changes_only_the_extra_readings():
    on, off = _list("1"), _list("0")
    extra = set(on) - set(off)
    assert extra == car_extras.FIELDS - set(car_extras.TYRES)
    assert set(off) < set(on) and "BMSState" in off and "PackVoltage" in off
    assert all(on[k] == off[k] for k in off) and all(on[k]["interval_seconds"] >= 60 for k in extra)


def test_extras_are_switched_from_settings(car, monkeypatch, tmp_path):
    from app import one_server
    client, _, _ = car
    monkeypatch.setenv("EV_ONE_SERVER", "1")
    monkeypatch.setenv("EV_STATE_DIR", str(tmp_path))
    assert client.get("/api/settings").json()["extras"] is None
    assert client.post("/api/settings/extras?on=false").status_code == 409
    (tmp_path / "update.json").write_text('{"state":"done","tools":"x"}')
    monkeypatch.setattr(one_server, "tools_new", lambda told: False)
    assert client.get("/api/settings").json()["extras"] is True
    assert client.post("/api/settings/extras?on=false").json() == {"extras": False}
    assert (tmp_path / "extras.off").exists() and (tmp_path / "connect.request").exists()
    assert client.get("/api/settings").json()["extras"] is False
    monkeypatch.setattr(one_server, "driving", lambda s: True)
    assert client.post("/api/settings/extras?on=true").status_code == 409
    monkeypatch.setattr(one_server, "driving", lambda s: False)
    client.post("/api/settings/extras?on=true")
    assert not (tmp_path / "extras.off").exists()


def test_the_bridge_counts_what_got_through(monkeypatch):
    import importlib.util
    import sys
    import types
    monkeypatch.setitem(sys.modules, "zmq", sys.modules.get("zmq") or types.ModuleType("zmq"))
    if "requests" not in sys.modules:
        pytest.importorskip("requests")
    spec = importlib.util.spec_from_file_location("bridge_count", ROOT / "scripts/telemetry/bridge.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    b.APP_URL, b._readings, sent, up = "http://app", 7, [], [False]
    monkeypatch.setattr(b.time, "sleep", lambda s: None)

    def post(url, **k):
        sent.append(k["json"]["signals"])
        return types.SimpleNamespace(status_code=200 if up[0] else 500, text="")
    monkeypatch.setattr(b.requests, "post", post)
    assert b.post([{"a": 1}]) is False and b._readings == 7
    b._down_until, up[0] = 0.0, True
    assert b.post([{"a": 1}]) is True and (sent[-1], b._readings) == (7, 0)
