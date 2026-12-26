"""Tyres, charging finish, cell balance, car software, regen and battery heat.

Readings the car sends slowly and nothing else in the app needs. They are kept
apart on purpose: no trip, charge, energy or cost figure reads anything here, and
a fault here never costs a batch of the car's data (see routes, where take() is
called). What the car never sends is left out of the page, not shown empty.

Each reading's newest value sits in one small JSON per car; one row a day
(CarDay) is the history.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import timedelta
from statistics import median
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import state
from .models import CarDay, Drive
from .sync import _dt, now_local

TYRES = {"TpmsPressureFl": "fl", "TpmsPressureFr": "fr", "TpmsPressureRl": "rl", "TpmsPressureRr": "rr"}
TYRE_NAMES = {"fl": "front left", "fr": "front right", "rl": "rear left", "rr": "rear right"}
FIELDS = frozenset((*TYRES, "TpmsSoftWarnings", "TpmsHardWarnings", "TimeToFullCharge",
                    "BrickVoltageMax", "BrickVoltageMin", "Version", "SoftwareUpdateVersion",
                    "LifetimeEnergyGainedRegen", "ModuleTempMax"))
# One tyre against the other three: heat and weather move all four together, a
# leak only one. The car sends steps of about 0.025 bar.
LEAK_BAR, LEAK_CLEAR_BAR, LEAK_MIN_DAYS = 0.12, 0.06, 3
CELL_PAIR_SEC = 600.0            # highest and lowest cell read this close together
EFFICIENCY_DAYS, EFFICIENCY_MIN_KM = 30, 100.0
QUIET_FROM, QUIET_TO = 23, 7     # "nearly charged" does not wake anyone
# Tesla's own example: 1,000 readings cost $0.00667. Each account gets $10 a month.
READINGS_PER_USD, FREE_USD = 150_000.0, 10.0

Notify = Callable[[str, str, str], Any]


def _load(session: Session, vin: str) -> dict:
    try:
        d = json.loads(state.get(session, state.scoped(state.CAR_EXTRAS_KEY, vin)) or "{}")
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def _num(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if low <= v <= high else None


def _warned(value: Any) -> list[str]:
    """Which tyres a Tesla tyre warning names: {"frontLeft": true, ...}."""
    if not isinstance(value, dict):
        return []
    short = {"frontleft": "fl", "frontright": "fr", "rearleft": "rl", "rearright": "rr"}
    return sorted({short[k] for name, on in value.items()
                   if on is True and (k := str(name).replace("_", "").lower()) in short})


def _names(tyres: list[str]) -> str:
    return " and ".join(TYRE_NAMES[t] for t in tyres)


def _day(session: Session, vehicle_id: int, ts: float) -> CarDay:
    day = _dt(ts).date()
    row = session.scalars(select(CarDay).where(CarDay.vehicle_id == vehicle_id, CarDay.day == day)).first()
    if row is None:
        row = CarDay(vehicle_id=vehicle_id, day=day)
        session.add(row)
        session.flush()
    return row


def leaking(rows: list[CarDay]) -> list[tuple[str, float]]:
    """Tyres that lost air against the other three: (tyre, bar), newest row
    against the usual of the three weeks before it. rows oldest first."""
    def rel(r: CarDay) -> dict[str, float] | None:
        p = {t: getattr(r, f"tyre_{t}") for t in TYRE_NAMES}
        if any(v is None for v in p.values()):
            return None
        return {t: p[t] - sum(v for u, v in p.items() if u != t) / 3.0 for t in p}

    if not rows or (now := rel(rows[-1])) is None:
        return []
    since = rows[-1].day - timedelta(days=21)
    before = [x for r in rows[:-1] if r.day >= since and (x := rel(r)) is not None]
    if len(before) < LEAK_MIN_DAYS:
        return []
    out = [(t, round(median(b[t] for b in before) - now[t], 2)) for t in now]
    return [(t, lost) for t, lost in out if lost >= LEAK_CLEAR_BAR]


def take(session: Session, vehicle, vin: str, records: list[dict], *, parked: bool, charging: bool,
         soc: float | None, soon_min: float, notify: Notify) -> None:
    """Keep what a batch brought. records: [{"ts": epoch, "fields": {...}}]."""
    d = _load(session, vin)
    before = json.dumps(d)
    v, flags = d.setdefault("v", {}), d.setdefault("flags", {})
    got: set[str] = set()
    for r in records:
        for k in FIELDS & r["fields"].keys():
            if k not in v or r["ts"] >= float(v[k][1]):
                v[k] = [r["fields"][k], r["ts"]]
                got.add(k)

    def once(flag: str, key: Any, title: str, body: str) -> None:
        """Tell it once per key; an empty key arms it again."""
        if key and flags.get(flag) != key:
            notify(title, body, flag)
        flags[flag] = key

    if got & (TYRES.keys() | {"LifetimeEnergyGainedRegen", "ModuleTempMax", "Version"}):
        row = _day(session, vehicle.id, max(float(v[k][1]) for k in got))
        for k, t in TYRES.items():
            # The day's lowest: nearest to the tyre cold.
            if k in got and (p := _num(v[k][0], 0.3, 6.0)) is not None:
                old = getattr(row, f"tyre_{t}")
                setattr(row, f"tyre_{t}", p if old is None else min(old, p))
        if "LifetimeEnergyGainedRegen" in got and (x := _num(v["LifetimeEnergyGainedRegen"][0], 0.01, 1e7)):
            row.regen_kwh = x
        if "ModuleTempMax" in got and (x := _num(v["ModuleTempMax"][0], -40, 95)) is not None:
            row.pack_max_c = x if row.pack_max_c is None else max(row.pack_max_c, x)
        if "Version" in got and str(v["Version"][0] or "").strip():
            row.software = str(v["Version"][0]).split()[0][:40]
        session.flush()
        if got & TYRES.keys():
            rows = session.scalars(select(CarDay).where(
                CarDay.vehicle_id == vehicle.id, CarDay.day <= row.day,
                CarDay.day >= row.day - timedelta(days=21)).order_by(CarDay.day)).all()
            lost = leaking(rows)
            big = [(t, x) for t, x in lost if x >= LEAK_BAR]
            if big:
                once("tyre-leak", big[0][0], "A tyre is losing air",
                     f"{vehicle.name}: the {TYRE_NAMES[big[0][0]]} tyre has dropped {big[0][1]:.2f} bar "
                     f"({big[0][1] * 14.504:.0f} psi) against the others. Check it for a nail or a slow leak.")
            elif not lost:
                flags["tyre-leak"] = ""

    if got & {"TpmsSoftWarnings", "TpmsHardWarnings"}:
        hard = _warned(v.get("TpmsHardWarnings", [None])[0])
        soft = _warned(v.get("TpmsSoftWarnings", [None])[0])
        tyres = hard or soft
        once("tyre-warning", ("hard:" if hard else "soft:") + ",".join(tyres) if tyres else "",
             "Tyre pressure is very low" if hard else "Tyre pressure needs a check",
             f"{vehicle.name} reports the {_names(tyres)} tyre." + (" Do not drive far on it." if hard else ""))

    if parked and not charging and got & {"BrickVoltageMax", "BrickVoltageMin"} \
            and "BrickVoltageMax" in v and "BrickVoltageMin" in v:
        (hi, t1), (lo, t0) = v["BrickVoltageMax"], v["BrickVoltageMin"]
        hi, lo = _num(hi, 2.0, 4.6), _num(lo, 2.0, 4.6)
        if hi and lo and 0.0 <= hi - lo <= 0.5 and abs(t1 - t0) <= CELL_PAIR_SEC:
            row = _day(session, vehicle.id, max(t0, t1))
            day, cells = row.day.isoformat(), d.get("cells") or {}
            if cells.get("day") != day:
                cells = {"day": day, "mv": []}
            cells["mv"] = (cells["mv"] + [round((hi - lo) * 1000, 1)])[-60:]
            d["cells"] = cells
            row.cell_mv, row.cell_soc = median(cells["mv"]), soc

    if "SoftwareUpdateVersion" in got:
        new = str(v["SoftwareUpdateVersion"][0] or "").strip()[:40]
        once("software", new, "Car software update ready",
             f"{vehicle.name} can install {new}. Start it from the car or the Tesla app.")

    eta = finish(v) if charging else None
    if not charging:
        flags["charge-soon"] = ""
    elif eta and soon_min > 0 and flags.get("charge-soon") != "told":
        left, hour = (eta - time.time()) / 60.0, now_local().hour
        if 0 <= left <= soon_min and QUIET_TO <= hour < QUIET_FROM:
            once("charge-soon", "told", "Nearly charged",
                 f"{vehicle.name} is done at about {_dt(eta):%H:%M}, in {max(round(left), 1)} min.")
    d["charging"] = bool(charging)
    if json.dumps(d) != before:
        state.put(session, state.scoped(state.CAR_EXTRAS_KEY, vin), json.dumps(d))


def finish(v: dict) -> float | None:
    """When the car expects to be charged to its limit (epoch)."""
    if "TimeToFullCharge" not in v:
        return None
    hours, ts = _num(v["TimeToFullCharge"][0], 0.01, 60.0), float(v["TimeToFullCharge"][1])
    return ts + hours * 3600.0 if hours else None


def show(session: Session, vehicle) -> dict:
    """What the page shows; a part the car has never sent is absent."""
    d, now = _load(session, vehicle.vin), time.time()
    v, out = d.get("v") or {}, {}
    rows = session.scalars(select(CarDay).where(CarDay.vehicle_id == vehicle.id)
                           .order_by(CarDay.day.desc()).limit(365)).all()[::-1]
    month = [r for r in rows if r.day >= now_local().date() - timedelta(days=30)]

    p = {t: _num(v[k][0], 0.3, 6.0) for k, t in TYRES.items() if k in v}
    if any(x is not None for x in p.values()):
        warned = {t: "low" for t in _warned(v.get("TpmsSoftWarnings", [None])[0])}
        warned |= {t: "very low" for t in _warned(v.get("TpmsHardWarnings", [None])[0])}
        leak = {t: x for t, x in leaking(rows) if x >= LEAK_BAR}
        out["tyres"] = {"at": max(float(v[k][1]) for k in TYRES if k in v),
                        "each": {t: {"bar": round(x, 2), "psi": round(x * 14.504), "warning": warned.get(t),
                                     "lost_bar": leak.get(t)} for t, x in p.items() if x is not None}}

    eta = finish(v)
    if d.get("charging") and eta and now - 900 < eta and now - float(v["TimeToFullCharge"][1]) < 3600:
        out["charge"] = {"eta": eta, "minutes": max(round((eta - now) / 60.0), 0)}

    cells = [r for r in rows if r.cell_mv is not None]
    if cells:
        first, last = cells[:7], cells[-7:]
        out["cells"] = {"mv": round(median(r.cell_mv for r in last)), "soc": cells[-1].cell_soc,
                        "days": len(cells), "since": cells[0].day.isoformat(),
                        "then_mv": round(median(r.cell_mv for r in first)) if len(cells) >= 30 else None}

    soft = [r for r in rows if r.software]
    if soft or "SoftwareUpdateVersion" in v:
        s: dict[str, Any] = {"version": soft[-1].software if soft else None, "since": None, "ready": None}
        ready = str(v.get("SoftwareUpdateVersion", [""])[0] or "").strip()
        if ready and ready.split()[0] != s["version"]:
            s["ready"] = ready
        change = next((b.day for a, b in reversed(list(zip(soft, soft[1:]))) if a.software != b.software), None)
        if change:
            s["since"] = change.isoformat()
            s["before"], s["after"] = _efficiency(session, vehicle.id, change)
        out["software"] = s

    regen = [r for r in month if r.regen_kwh]
    if len(regen) >= 2 and regen[-1].regen_kwh > regen[0].regen_kwh:
        out["regen"] = {"kwh": round(regen[-1].regen_kwh - regen[0].regen_kwh, 1),
                        "days": (regen[-1].day - regen[0].day).days}

    heat = [r for r in month if r.pack_max_c is not None]
    if heat:
        top = max(heat, key=lambda r: r.pack_max_c)
        out["heat"] = {"last_c": round(heat[-1].pack_max_c), "last_day": heat[-1].day.isoformat(),
                       "top_c": round(top.pack_max_c), "top_day": top.day.isoformat()}
    return out


def _efficiency(session: Session, vehicle_id: int, change) -> tuple[int | None, int | None]:
    """Wh/km in the 30 days before the car's software changed, and after it."""
    def wh(a, b) -> int | None:
        q = session.execute(select(Drive.distance_km, Drive.energy_used_kwh).where(
            Drive.vehicle_id == vehicle_id, Drive.start_time >= a, Drive.start_time < b,
            Drive.distance_km > 0.5, Drive.energy_used_kwh > 0)).all()
        km = sum(r[0] for r in q)
        return round(sum(r[1] for r in q) * 1000 / km) if km >= EFFICIENCY_MIN_KM else None

    from datetime import datetime
    day = datetime(change.year, change.month, change.day)
    span = timedelta(days=EFFICIENCY_DAYS)
    return wh(day - span, day), wh(day + timedelta(days=1), day + span)


def count(session: Session, readings: int, notify: Notify) -> None:
    """Add to this month's number of readings, which is what Tesla bills by."""
    if not 0 < readings < 1_000_000:
        return
    u, month = usage(session), time.strftime("%Y-%m", time.gmtime())
    if u.get("month") != month:
        u = {"month": month, "n": 0, "from": now_local().date().isoformat()}
    u["n"] += int(readings)
    if u["n"] / READINGS_PER_USD >= FREE_USD * 0.8 and not u.get("told"):
        u["told"] = True
        notify("Tesla data use is high",
               f"This month's readings come to about US${u['n'] / READINGS_PER_USD:.2f}; Tesla takes US$10 off each "
               "month. To use less, turn off the extra car data in Settings.", "tesla-usage")
    state.put(session, state.TELEMETRY_USAGE_KEY, json.dumps(u))


def usage(session: Session) -> dict:
    try:
        u = json.loads(state.get(session, state.TELEMETRY_USAGE_KEY) or "{}")
    except ValueError:
        u = {}
    return u if isinstance(u, dict) and isinstance(u.get("n"), int) else {}
