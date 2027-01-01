"""REST API endpoints."""
from __future__ import annotations

import copy
import hmac
import json as _json_mod
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import DateTime, func, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

from .. import alerts, auth, notifications, pricing_prefs, roads, services, state, tariff, vin as vin_mod
# sync imports nothing from the app, so this is safe at module level (several
# functions below still import it locally; those bindings are just local names
# for the same module). Needed up here for now_local/to_epoch, which anything
# comparing against a stored timestamp has to go through — see sync.now_local.
from .. import sync as sync_mod
from .. import navroute
from ..analysis import has_valid_energy, haversine_km, percentile
from ..analysis import narrative as narrative_engine
from ..analysis import battery as battery_analysis
from ..analysis import charging as charging_analysis
from ..analysis import driving as driving_analysis
from ..analysis import efficiency as efficiency_analysis
from ..analysis import recommendations as recommendations_engine
from ..analysis import service as service_analysis
from ..config import get_settings
from .. import database as db
from ..database import engine, get_session
from ..importer import ImportError_, parse_upload
from ..models import (ArrivalTailSample, BatteryReading, CarPhoto, Charge, Drive, ParkPhoto, Place, TraceChunk,
                      SecurityEvent, ServiceRecord, Vehicle)
from ..schemas import ChargeOut, DriveOut, VehicleOut

# Held by the telemetry ingest and by _settle_shadows, the two writers of the
# shadow and trips stores. Both are plain `def` routes, which FastAPI runs on a
# thread pool, so a sync tick settling a trip and a telemetry batch stepping
# the same shadow could each read the store, change it, and write it back —
# the later write silently undoing the earlier one. One process serves this
# app, so a process lock is the whole fix. Re-entrant because the ingest's own
# calls can reach _settle_shadows.
_SHADOW_LOCK = threading.RLock()
# Longer than any ingest batch takes, including one that sends a notification
# (10 s network timeout).
SHADOW_LOCK_WAIT_SEC = 15.0


def _holding_shadow_lock(fn):
    """Run ``fn`` under _SHADOW_LOCK — for the admin paths that also
    read-modify-write the trips store (purge, restore, drop, recover), so a
    telemetry batch landing mid-run cannot be overwritten by them or they by
    it. Taken before the function touches the database, so it never waits on
    the lock while holding a row the ingest wants."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _SHADOW_LOCK:
            return fn(*args, **kwargs)
    return wrapper


router = APIRouter(prefix="/api", tags=["analytics"])


def _trim_rate_kw(past_drives: list, past_charges: list,
                  capacity_kwh: float) -> float | None:
    """The standby rate to charge a trimmed tail at, in kW.

    Delegates so that this and vampire_drain's own add-back share one
    definition — see driving.parked_rate_kw. Energy taken off a trip here has
    to be the energy put back on the gap there, and two rates would leak at
    the boundary.
    """
    return driving_analysis.parked_rate_kw(past_drives, past_charges, capacity_kwh)

# A vehicle_data() read is itself an activity signal to the car — it resets
# Tesla's own inactivity countdown, delaying sleep, regardless of how the
# request got triggered. /api/sync may now be called every minute or so (an
# external cron, an uptime monitor), far more often than a car naturally needs
# reading. Outside an active trip or a just-woke escalation window, don't read
# more often than settings.sync_poll_interval_min (config.py) — hitting
# /api/sync more often than that does NOT force more frequent reads, the
# endpoint decides for itself.

# If /api/sync hasn't written a last_status update in this long, something's
# wrong upstream of the app itself — the external cron has stopped firing, or
# a request is failing before it even gets far enough to record a status
# (e.g. a database write failure). A healthy 1-minute cron refreshes this
# every tick regardless of whether the car itself is reachable, so a gap
# this large is a real signal, not normal jitter.
CRON_STALE_MIN = 10.0
# How many of a source's own intervals may pass before its word is stale.
# Two would flag on one missed tick, which a cron service does routinely; at
# three a genuinely stopped cron still shows within a couple of intervals.
CRON_STALE_FACTOR = 3.0

# How long "offline" (as opposed to a clean "asleep") must be sustained before
# an open trip is closed on it. Some accounts/cars report a genuinely-sleeping
# car as "offline" rather than "asleep", so treating only "asleep" as
# definitive left those cars' trips open indefinitely. This threshold is long
# enough that a momentary signal gap mid-drive (a tunnel, a dead zone) will
# already have recovered, short enough that a real stop still closes promptly.
UNREACHABLE_CLOSE_MIN = 3.0


# The tick log is run-length encoded — a run is an unbroken stretch of ticks
# that all did the same thing, so an overnight of "found it asleep" is one
# entry rather than five hundred.
#
# Bounded by SERIALISED SIZE rather than run count. Capping the count instead
# let 120 runs of ~75 characters build a 9 KB value against what was then a
# VARCHAR(2048) column; every write failed, and since this is written on every
# sync path it took /api/sync down for thirteen hours — the instrument added
# to explain a gap in polling causing a much larger one.
#
# Setting.value is TEXT now, so this is no longer the database's limit but a
# deliberate one: how much history is worth carrying. The first value chosen
# after that outage, 1800, bought about 37 MINUTES — "read" and "idle"
# alternate every tick while the car is awake and never coalesce, so active
# polling burns runs fast. That is useless for diagnosing anything reported
# later the same day, which is the normal case. A quiet car compresses to
# almost nothing, so this is generous only in the window where it has to be.
#
# 40000 was sized for the one-minute cron. At thirty minutes the worst case —
# every tick its own ~85-character run — is about 4 KB a day, so 40000 held
# ten days, and the whole value is read and rewritten on every tick: ~80 KB of
# database traffic a tick, ~115 MB a month for a log whose readers use three
# days (sync_cost needs one whole day between two partial ones). 16000 keeps
# four days at the worst case and more whenever ticks coalesce.
SYNC_LOG_MAX_CHARS = 16000

# A hole between two runs longer than this means no tick ran at all — the app
# never got the request. That is a different fault from every outcome the log
# records (all of which mean the tick DID run), and the only one the log finds
# by absence rather than by writing something. Same threshold the dashboard
# already calls a stale status.
SYNC_SILENCE_MIN = CRON_STALE_MIN


def _log_tick(session: Session, outcome: str, detail: str | None = None) -> None:
    """Record what this /api/sync tick actually did.

    LAST_STATUS_KEY is overwritten every tick, so after the fact there is no
    way to tell a cron that stopped firing from a car that was quietly asleep
    — both leave the same single row. Measured, trip 368: 12.4 hours with no
    reading at all, containing two real drives, and nothing anywhere to say
    whether the loop was skipping, sleeping, or simply not running.

    Run-length encoded because the interesting thing is never one tick, it is
    a stretch of them: {o: outcome, n: ticks, a: first ts, b: last ts}. One
    row per tick either way, the same write LAST_STATUS_KEY already costs.

    A GAP BETWEEN RUNS is the fourth outcome and the one no tick can write:
    it means the request never arrived.
    """
    import json as _json

    # Whole seconds. Sub-second precision says nothing about a poll loop and
    # costs 15 characters a run against a budget measured in hundreds.
    now = int(time.time())
    try:
        runs = _json.loads(state.get(session, state.SYNC_LOG_KEY) or "[]")
    except ValueError:
        runs = []
    entry = {"o": outcome, "n": 1, "a": now, "b": now}
    if detail:
        # Kept on the run, not just counted: "error" alone says a tick failed,
        # which is barely more useful than the silence it replaces. The reason
        # is the whole point, and it has to be readable from a phone without
        # host logs.
        # Short enough that one run can never on its own exceed the budget
        # below, however long the exception text.
        entry["e"] = detail[:200]
    if runs and runs[-1].get("o") == outcome and runs[-1].get("e") == entry.get("e"):
        runs[-1]["n"] = (runs[-1].get("n") or 0) + 1
        runs[-1]["b"] = now
    else:
        runs.append(entry)
    # Drop the oldest until it fits. The newest runs are the ones a diagnosis
    # needs, and losing the far end of the history is a cost worth paying to
    # keep this from ever failing a write again.
    payload = _json.dumps(runs)
    while len(payload) > SYNC_LOG_MAX_CHARS and len(runs) > 1:
        del runs[0]
        payload = _json.dumps(runs)
    try:
        state.put(session, state.SYNC_LOG_KEY, payload)
    except Exception:
        # Observability must not be able to break the thing it observes —
        # that is the entire lesson of this bug. Start the history over rather
        # than propagate: losing it costs a diagnosis, raising costs the sync.
        try:
            session.rollback()
            state.put(session, state.SYNC_LOG_KEY, _json.dumps([entry]))
        except Exception:
            pass


# How long the sleep back-off may keep suppressing work after the last tick
# that actually ran to completion. Comfortably more than one suspend window
# (settings.sleep_recheck_min, 10 min) so ordinary cycling is untouched, and
# short enough that a crash loop costs one hour of polling rather than a day.
SUSPEND_MAX_QUIET_MIN = 60.0


# How long a fitted set of quiet hours is trusted before being refitted. A
# person's routine changes over weeks, not minutes, and the fit is a scan of
# ninety days of drives — cheap, but not something to repeat on every tick of
# a loop that runs once a minute.
QUIET_HOURS_TTL_SEC = 24 * 3600

# Departures needed in the fitting window before any hour may be called dead.
# Below this, "never happened in this hour" is indistinguishable from "not
# yet", and acting on it would widen the blind window on the strength of no
# evidence at all.
QUIET_HOURS_MIN_DEPARTURES = 40
# How far back the fit looks. Ninety days was too long: it is a median over a
# routine, and a routine changes. Measured over one week in September, both
# morning departures fell in the 07:00 hour — trips 492 at 07:21 and 498 at
# 07:26, which lost 8.2 and 7.3 minutes to the back-off between them and
# produced the two largest blind heads in the sample. The ninety-day
# histogram rated that hour at 2 departures against the 06:00 hour's 22, so
# it ran wide while the hour it had replaced ran tight.
#
# Thirty days still spans four of every weekday and holds enough departures
# to clear the floor above, which comes down with it: sixty was two thirds of
# a ninety-day count, and the same fraction of a month is forty.
RECHECK_FIT_DAYS = 30
# A second, faster way into "busy", because thirty days is still a steady
# state and a routine can change overnight.
#
# Measured: three consecutive weekday mornings departed in the 07:00 hour —
# trips 492, 498 and 500, at 07:21, 07:26 and 07:28 — while the thirty-day
# histogram still rated that hour at 2 departures against the 06:00 hour's 13,
# because it was counting a routine that had already ended. Trip 500 came out
# 72% blind and 28% high on Wh/km. At one departure a weekday that hour needs
# two to three WEEKS to cross the ordinary threshold, and every morning until
# then costs the same.
#
# So an hour is also busy when it has departures on this many of the last
# RECHECK_RECENT_DAYS days. Distinct DAYS, not departures, because the
# question is whether something happens daily — three trips in one afternoon
# is an errand, three mornings running is a habit. Three of seven catches the
# habit while leaving the midday hours alone: on this car those run about two
# days in seven each, and tightening all of them would cost ten times what
# tightening the one that matters does.
RECHECK_RECENT_DAYS = 7
RECHECK_RECENT_MIN_DAYS = 3


def _fit_recheck_hours(session: Session, days: int, max_departures: int
                       ) -> tuple[list[int], list[int], int]:
    """When to recheck wide, when to recheck tight, and what the wide part costs.

    The window is RECHECK_FIT_DAYS, and short on purpose: this is a median over
    a routine, and a routine changes faster than a quarter. See that constant
    for the week that proved it.

    QUIET hours qualify when neither the hour NOR THE FOLLOWING ONE has more
    than ``max_departures``. The look-ahead is what makes a wider interval safe
    at the boundary: a recheck starting at 04:50 and running forty minutes
    reaches into 05:00, so 04:00 is only dead if 05:00 is too.

    BUSY hours are the ones at ``recheck_busy_multiple`` times the flat
    24-hour average, OR with departures on RECHECK_RECENT_MIN_DAYS of the last
    RECHECK_RECENT_DAYS days — see those constants for the three mornings that
    made the second rule necessary. They are the more important half. The sleep back-off
    arms when every car is quiet and runs to completion — a suppressed tick
    returns before it can clear the window — so a departure inside that window
    is unseen until it expires. Measured over 22 trips: every blind head had
    suppressed minutes at its start, every trip with none had no blind head,
    37.3 blind km against 63.4 suppressed minutes, an implied 35 km/h. The
    window IS the blind head. Buying it back everywhere is unaffordable;
    buying it back where the departures are costs a fraction of that.

    Busy needs no look-ahead of its own: the interval chosen for an hour is
    clamped at the boundary when the NEXT hour wants a tighter one (see
    _recheck_interval_min), which is exact and costs one extra recheck rather
    than a whole widened hour.

    Returns (quiet, busy, departures_at_risk) — the last being how many
    departures fell in an hour the quiet rule would widen, counting each
    qualifying hour and the one after it. That is the honest price of the
    saving, in the only unit that matters: trips that would have begun inside
    a longer blind window.

    Shared with /api/recheck-plan on purpose. The endpoint exists to explain
    what the loop does, and it can only do that while both read the same rule.
    """
    since = sync_mod.now_local() - timedelta(days=days)
    starts = session.scalars(
        select(Drive.start_time).where(Drive.start_time >= since)).all()
    by_hour = [0] * 24
    for ts in starts:
        if ts is not None:
            by_hour[ts.hour] += 1
    if len(starts) < QUIET_HOURS_MIN_DEPARTURES:
        return [], [], 0
    quiet = [h for h in range(24)
             if by_hour[h] <= max_departures and by_hour[(h + 1) % 24] <= max_departures]
    threshold = len(starts) / 24.0 * get_settings().recheck_busy_multiple
    # Distinct days per hour over the recent window, which is the fast path
    # into busy. Days rather than departures: three trips in one afternoon is
    # an errand, three mornings running is a habit, and only the second is
    # worth polling for.
    recent_since = sync_mod.now_local() - timedelta(days=RECHECK_RECENT_DAYS)
    recent_days: list[set] = [set() for _ in range(24)]
    for ts in starts:
        if ts is not None and ts >= recent_since:
            recent_days[ts.hour].add(ts.date())
    busy = [h for h in range(24)
            if by_hour[h] >= threshold
            or len(recent_days[h]) >= RECHECK_RECENT_MIN_DAYS]
    affected = {h for h in quiet} | {(h + 1) % 24 for h in quiet}
    return quiet, busy, sum(by_hour[h] for h in affected)


def _recheck_hours_now(session: Session) -> tuple[list[int], list[int]]:
    """The cached fit of (quiet, busy) hours, refitted at most once a day.

    Falls back to neither on any failure, which leaves the recheck flat at
    settings.sleep_recheck_min. That is the safe direction in both
    directions at once: no hour is widened on a fit that could not be read,
    and none is tightened either, so a broken cache costs accuracy nowhere and
    money nowhere.
    """
    import json as _json

    settings = get_settings()
    try:
        cached = _json.loads(state.get(session, state.QUIET_HOURS_KEY) or "{}")
    except ValueError:
        cached = {}
    if cached and time.time() - float(cached.get("at") or 0) < QUIET_HOURS_TTL_SEC:
        return ([int(h) for h in cached.get("hours") or []],
                [int(h) for h in cached.get("busy") or []])
    try:
        quiet, busy, risk = _fit_recheck_hours(
            session, RECHECK_FIT_DAYS, settings.recheck_quiet_max_departures)
        state.put(session, state.QUIET_HOURS_KEY, _json.dumps(
            {"hours": quiet, "busy": busy, "risk": risk, "at": time.time()}))
        return quiet, busy
    except Exception:  # noqa: BLE001 — an optimisation must never break the sync
        return [], []


def _recheck_interval_min(session: Session, when: datetime) -> float:
    """How long the back-off may hold, given the hour it is arming in.

    Wide where this car never departs, tight where it usually does, and the
    ordinary interval everywhere else.

    Then clamped at the hour boundary when the NEXT hour wants something
    tighter. A window armed at 05:58 under a ten-minute rule would otherwise
    run to 06:08 and blind the first eight minutes of the busiest hour of the
    morning. Clamping ends it at 06:00 instead, which costs one extra recheck
    at that boundary rather than widening or tightening a whole hour to cover
    for it — the cheapest possible fix for a problem that only exists in the
    last few minutes of an hour.
    """
    settings = get_settings()
    quiet, busy = _recheck_hours_now(session)

    def need(hour: int) -> float:
        if hour in busy:
            return settings.sleep_recheck_busy_min
        if hour in quiet:
            return max(settings.sleep_recheck_min, settings.sleep_recheck_quiet_min)
        return settings.sleep_recheck_min

    mins = need(when.hour)
    if need((when.hour + 1) % 24) < mins:
        to_boundary = 60.0 - (when.minute + when.second / 60.0)
        # Never below a minute: the cron ticks about that often, so a shorter
        # window buys nothing and only risks a burst of back-to-back rechecks
        # in the closing seconds of an hour.
        mins = min(mins, max(to_boundary, 1.0))
    return mins


def _mark_full_tick(session: Session, now_ts: float) -> None:
    """Record that a tick reached the end without raising.

    Written as late as possible on purpose: it is the evidence the sleep
    back-off is checked against (see SUSPEND_MAX_QUIET_MIN), and a marker set
    early would certify ticks that went on to crash — which is exactly the
    condition it exists to break out of.
    """
    state.put(session, state.FULL_TICK_KEY, str(now_ts))
    # And the same moment onto a short history, which is what "how often does
    # this cron run" is answered from. Trimmed to the last SYNC_TICKS_KEEP, so
    # a schedule change is reflected within that many ticks rather than being
    # averaged against however long the old one ran for.
    import json as _json

    try:
        ticks = _json.loads(state.get(session, state.SYNC_TICKS_KEY) or "[]") or []
        ticks = [float(t) for t in ticks if isinstance(t, (int, float))]
    except (ValueError, TypeError):
        ticks = []
    ticks.append(round(now_ts))
    state.put(session, state.SYNC_TICKS_KEY,
              _json.dumps(ticks[-SYNC_TICKS_KEEP:]))


def _log_tick_isolated(detail: str, session: Session | None = None) -> None:
    """Record a failed tick, as robustly as this can be done.

    Tries the request's own session first, rolled back so a poisoned
    transaction can't block the write. A brand new connection sounds safer and
    is not: on a connection-capped host (a free-tier Postgres) opening a second
    one mid-request is exactly when it may be refused, and this failing
    silently is how a real 500 left no trace at all. So the extra connection
    is the FALLBACK, for when the request had no usable session.

    Swallows its own failures either way: there is nothing useful left to do
    if neither can write, and raising here would replace the real error with a
    less interesting one.
    """
    if session is not None:
        try:
            session.rollback()
            _log_tick(session, "error", detail=detail)
            return
        except Exception:
            pass
    try:
        from ..database import SessionLocal

        with SessionLocal() as log_session:
            _log_tick(log_session, "error", detail=detail)
            log_session.commit()
    except Exception:
        pass


def _save_last_status(session: Session, vin: str, **fields) -> None:
    """Persist whichever source last determined what the car was doing.

    Written on every /api/sync tick (including "found it asleep") and on every
    telemetry batch, so the dashboard shows a near-live status straight from
    the database on page load without itself pinging anything.

    Also records how far apart that source's own writes actually fall, which
    is what makes "stale" mean something. The threshold used to be a fixed ten
    minutes, sized for a cron ticking every minute — at a thirty-minute cron
    the card would have read stale for twenty minutes in every thirty with
    nothing whatever wrong, and at four-hourly it would never have read
    anything else. Measured rather than configured, because the cron's rate is
    set on a website this app cannot see, and because the two sources run at
    rates three orders of magnitude apart: a streaming car writes every twenty
    seconds, a watchdog cron every few hours.
    """
    import json as _json

    key = state.scoped(state.LAST_STATUS_KEY, vin)
    try:
        prev = _json.loads(state.get(session, key) or "{}") or {}
    except ValueError:
        prev = {}
    source = fields.get("source") or "polled"
    cadence = dict(prev.get("cadence") or {})
    prev_ts = (prev.get("cadence_ts") or {}).get(source)
    now_ts = float(fields.get("ts") or 0.0)
    if prev_ts and now_ts > float(prev_ts):
        gap = now_ts - float(prev_ts)
        # Smoothed, and only over plausible gaps. A single long gap is the car
        # having been asleep, not the cron having slowed down, and letting one
        # of those set the threshold would mask a genuinely dead cron for
        # hours afterwards.
        if 1.0 <= gap <= 6 * 3600.0:
            was = float(cadence.get(source) or gap)
            cadence[source] = round(0.7 * was + 0.3 * gap, 1)
    cadence_ts = dict(prev.get("cadence_ts") or {})
    if now_ts:
        cadence_ts[source] = now_ts
    fields["cadence"] = cadence
    fields["cadence_ts"] = cadence_ts
    state.put(session, key, _json.dumps(fields))


def _first_vehicle(session: Session) -> Vehicle:
    # The car the dashboard follows (the active pick, else the linked car) takes
    # precedence over demo/imported rows.
    active_vin = state.active_vin(session)
    if active_vin:
        vehicle = session.scalars(
            select(Vehicle).where(Vehicle.vin == active_vin)
        ).first()
        if vehicle is not None:
            return vehicle
    vehicle = session.scalars(select(Vehicle).order_by(Vehicle.id)).first()
    if vehicle is None:
        raise HTTPException(404, "No vehicle data. Run the collector or seed demo data.")
    return vehicle


# How many trailing readings the capacity constant's degradation figure is a
# median of. Far wider than the Battery Health card's 12, because the two want
# opposite things: the card should follow the pack, while this number scales
# every kWh and Wh/km the app reports, so it moving is indistinguishable from
# the car's energy use changing.
#
# At 12 it moved 69.7 -> 69.4 -> 69.9 -> 69.4 inside two days (recorded in the
# audit's own diagnostics), which is 0.7% of noise on every energy figure —
# two identical drives on consecutive days differing for no physical reason.
# A pack degrades on the order of 0.1% a month, so a window of weeks costs
# nothing in responsiveness and cuts that scatter by about five times.
CAPACITY_RECENT_N = 300


def _retract_estimated_tail(drive, km: float, sec: float) -> None:
    """Take back `km` (and its `sec`) of a trip's estimated arrival tail.

    Used wherever a later reading knows better than the estimate did: a poll
    that can finally measure the ground, or simply an odometer that moved less
    than the estimate claimed. Distance, energy and the clock all came from one
    assumption, so they all go back together — unwinding only the distance
    would leave a trip whose Wh/km and average speed silently changed.
    """
    if km <= 0 or drive.distance_km <= km:
        return
    new_dist = round(drive.distance_km - km, 1)
    if drive.energy_used_kwh and drive.distance_km > 0:
        drive.energy_used_kwh = round(
            drive.energy_used_kwh * new_dist / drive.distance_km, 2)
    drive.distance_km = new_dist
    if drive.end_odo_km is not None:
        drive.end_odo_km = round(drive.end_odo_km - km, 3)
    drive.end_est_km = round((drive.end_est_km or 0.0) - km, 3) or None
    if sec > 0 and drive.duration_min:
        drive.end_time = drive.end_time - timedelta(seconds=sec)
        drive.duration_min = round(max(drive.duration_min - sec / 60.0, 0.0), 1)
    if drive.duration_min and drive.duration_min > 0:
        drive.avg_speed_kmh = round(new_dist / (drive.duration_min / 60.0), 1)


# Measured arrivals needed at a place before its median is trusted to estimate.
# One is a reading, not a habit — and the whole point of this replacement is
# that it uses what a car park has actually shown rather than what a model
# supposes. Two is the smallest set a median can disagree with itself over.
PLACE_TAIL_MIN_SAMPLES = 2


def _place_tail_km(session: Session, place: str) -> float | None:
    """The median arrival tail this place has actually shown, or None.

    The tail is a property of the car park — a ramp and a slot, or a surface
    bay with signal to the door — which is why this is keyed on place and not
    on anything about the drive. None until a place has enough measurements,
    and None is a real answer: across four arrivals, no estimate at all beat
    the speed model that used to guess one (0.208 km of error against 0.200).
    Reported now rather than applied — the estimator it fed belonged to the
    polled sleep-close, and what replaced that measures the ground instead.
    """
    if not place:
        return None
    # A figure this place has been TOLD outranks the fit, because the fit
    # cannot see what it is missing. It medians the tails a poll happened to
    # catch, and a tail goes unmeasured precisely when the signal died before
    # the car stopped — so the long ones leave no sample at all. Measured
    # against the car's own trip meter at Home: 0.585 km and 0.4 km, against a
    # fitted 0.275. Nothing in the sample set was wrong; the sample set was
    # the wrong sample set.
    told = session.scalars(
        select(Place).where(func.lower(Place.name) == place.strip().lower())
    ).first()
    if told is not None and (told.arrival_tail_km or 0) > 0:
        return round(told.arrival_tail_km, 3)
    vals = sorted(
        v for v in (_sample_place(session, s) == place and s.measured_km or None
                    for s in session.scalars(select(ArrivalTailSample)).all())
        if v is not None
    )
    if len(vals) < PLACE_TAIL_MIN_SAMPLES:
        return None
    return round(percentile(vals, 0.5), 3)


def _sample_place(session: Session, sample) -> str:
    """A sample's place, falling back to its drive's arrival for older rows.

    Samples written before place existed carry an empty one. The drive still
    knows where it ended, so the measurement is not lost — only unlabelled, and
    a read-time fallback recovers it without pretending the column was always
    there. New rows store it directly, which is what keeps a measurement alive
    after its trip is deleted.
    """
    if sample.place:
        return sample.place
    drive = session.get(Drive, sample.drive_id) if sample.drive_id else None
    return (drive.end_location if drive else "") or ""


def _record_tail_sample(session: Session, drive: Drive, est_km: float,
                        measured_km: float, **extra) -> None:
    """Keep one (predicted, measured) arrival pair, tagged with its place.

    One per arrival, replacing rather than appending. An arrival is a single
    event and can be measured more than once — the automatic fold-in may see
    it, and a check against the car's own screen may confirm it again, and
    that check can be repeated. Appending would let one car park's median be
    voted on twice by the same afternoon, which is exactly the kind of quiet
    double-count the boundary work has spent this long removing.
    """
    prior = session.scalars(
        select(ArrivalTailSample).where(ArrivalTailSample.drive_id == drive.id)
    ).all() if drive.id else []
    for old in prior:
        session.delete(old)
    session.add(ArrivalTailSample(
        vehicle_id=drive.vehicle_id, drive_id=drive.id,
        ts=sync_mod.now_local(), place=drive.end_location or "",
        est_km=round(est_km, 3), measured_km=round(measured_km, 3), **extra))


def _newest_readings(session: Session, vehicle_id: int, columns: tuple,
                     limit: int = 2000) -> list:
    """The most recent ``limit`` battery readings, returned oldest-first.

    battery.analyze() documents its input as oldest-first and takes the tail
    as "now", so the ordering and the limit have to agree: ORDER BY ts ASC
    with a LIMIT selects the OLDEST rows, and once a car passes the limit the
    "current" estimate silently freezes at whatever the pack looked like back
    then — degradation, battery health and the capacity constant with it.
    Sorting descending to pick the newest and reversing is what the callers
    all meant.
    """
    rows = session.execute(
        select(*columns)
        .where(BatteryReading.vehicle_id == vehicle_id)
        .order_by(BatteryReading.ts.desc())
        .limit(limit)
    ).all()
    return list(reversed(rows))


def _degradation_pct(session: Session, vehicle: Vehicle, settings) -> float | None:
    """The car's own range-based degradation estimate (% capacity lost vs
    new) — the same figure the Battery Health card shows, computed purely
    from range-projection history, independent of any charge-derived kWh
    figure. None while there isn't yet enough reading history.

    Runs on every sync tick (via _usable_capacity), so it selects only the
    two columns the estimate needs rather than hydrating up to 2000 full
    ORM rows a minute — the width of what crosses the wire to a remote
    Postgres matters more here than in a once-per-page-load path.
    """
    rows = _newest_readings(
        session, vehicle.id, (BatteryReading.soc, BatteryReading.range_km))
    vin_info = vin_mod.decode(vehicle.vin)
    spec_km = settings.battery_new_range_km or battery_analysis.new_range_for(
        vehicle.model, vehicle.trim, year=vin_info.get("year"))
    health = battery_analysis.analyze(
        [{"soc": soc, "range_km": range_km} for soc, range_km in rows],
        new_range_km=spec_km, recent_n=CAPACITY_RECENT_N)
    return health["degradation_pct"] if health.get("available") else None


# Charges needed before the measured pack figure outranks spec-minus-degradation.
# One wide session is a reading; a median wants enough to disagree with itself,
# and the EMA the sync keeps is seeded at 75.0 and only converges after a dozen
# or so — a median over stored rows carries no seed at all, which is why this
# recomputes rather than reading vehicle.battery_capacity_kwh.
MEASURED_CAPACITY_MIN_CHARGES = 4
# How far the measured figure may sit from the variant spec before it is
# treated as a bad reading rather than a small pack. Degradation of more than
# a fifth would be a warranty case, not a calibration.
MEASURED_CAPACITY_MAX_DRIFT = 0.20
# Pooled SoC points needed before the car's own screen readings outrank every
# other estimate. Both screen figures are rounded to a tenth, so the pooled
# precision is 0.05/points — fifty points is already 0.1%, an order of
# magnitude sharper than the charge side can manage, and this car reached 70.8
# on three readings. The precision is the reason to prefer it, and the reason
# there has to be a floor: one reading of a few points is worse than the
# median it would displace.
SCREEN_CAPACITY_MIN_POINTS = 50.0
# And how stale the newest reading may be. A pack's usable capacity moves over
# years, so this is generous — but not unbounded, because a figure that stops
# being refreshed should eventually hand back to the estimate that keeps
# measuring itself rather than pin the car to a number from a different year.
SCREEN_CAPACITY_MAX_AGE_DAYS = 120.0


def _measured_capacity(session: Session, vehicle: Vehicle) -> tuple[float | None, int]:
    """This car's usable pack as its own charging sessions measure it.

    Same rules as sync.implied_capacity_kwh, applied to the stored rows rather
    than one live session: a gain wide enough that whole-percent SoC does not
    dominate, the efficiency correction because a charger reports what went in
    rather than what reached the pack, and a sane clamp so one bad row cannot
    move the answer.

    "Same rules" has to keep being true. This is the third of three places
    that correction is applied and the last to be updated when it stopped
    being AC-only, so for one deploy the constant was right in the two places
    that DISPLAY capacity and wrong in the one that sets it — which reads
    exactly like the change not working.

    Median, not mean: a single mis-recorded session should not shift the figure
    every kWh and every ringgit is derived from.
    """
    # The cached whole history (see _FULL_HISTORY_CACHE) rather than its own
    # full-width read of every charge on every dashboard load.
    _, charges = _full_history(session, vehicle.id)
    vals: list[float] = []
    for c in charges:
        gain = (c.end_soc or 0) - (c.start_soc or 0)
        if gain < 15 or not c.energy_added_kwh:
            continue
        cap = c.energy_added_kwh / (gain / 100.0) * sync_mod.CHARGE_EFFICIENCY
        if 45.0 <= cap <= 95.0:
            vals.append(cap)
    if len(vals) < MEASURED_CAPACITY_MIN_CHARGES:
        return None, len(vals)
    return round(percentile(sorted(vals), 0.5), 1), len(vals)


def _screen_reading_fresh(screen: dict[str, Any]) -> bool:
    """Whether the newest screen reading is recent enough to lead.

    Unparseable counts as stale. The fallbacks below it keep measuring
    themselves, so handing back to them costs precision; trusting a timestamp
    that cannot be read costs correctness.
    """
    latest = screen.get("latest")
    if not latest:
        return False
    try:
        when = datetime.fromisoformat(latest)
    except (TypeError, ValueError):
        return False
    return (sync_mod.now_local() - when).days <= SCREEN_CAPACITY_MAX_AGE_DAYS


def _fleet_wh_per_km(session: Session, vehicle_id: int) -> float | None:
    """The median Wh/km of this car's own measured trips, or None.

    Used where a trip is too blind to be priced from itself. Measured trips
    only, and a median rather than a mean, for the same two reasons as
    /api/repair-missing-energy: a priced trip must never feed the rate that
    prices the next one, and one contaminated row must not move a figure every
    kWh and every ringgit derives from.
    """
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle_id)
        .order_by(Drive.start_time.desc()).limit(400)).all()
    rates = sorted(
        d.energy_used_kwh * 1000.0 / d.distance_km
        for d in drives
        if d.distance_km and d.energy_used_kwh
        and driving_analysis._data_quality(d) == "measured"
    )
    if len(rates) < PRICED_ENERGY_MIN_SAMPLES:
        return None
    return percentile(rates, 0.5)


def _new_capacity_kwh(vehicle: Vehicle) -> float | None:
    """The pack's usable capacity when new: the VIN's battery code first, then
    model and trim. What a measured capacity is set against for degradation."""
    vin_info = vin_mod.decode(vehicle.vin)
    # The VIN's model when the row still carries the placeholder name.
    model = (vehicle.model if vehicle.model not in (None, "", "Tesla")
             else vin_info.get("model") or vehicle.model)
    return battery_analysis.usable_capacity_for(
        model, vehicle.trim, vin_info.get("year"), vin_info.get("battery"))


def _capacity_health(capacity_kwh: float, source: str, new_kwh: float | None) -> dict | None:
    """Measured usable capacity against the same pack when new.

    A second reading of health beside the rated-range one: kWh rather than km,
    so it carries no range convention, wheel size or EPA figure. Only for a
    capacity the car itself measured — the spec against itself says nothing,
    and an override is a number someone typed.
    """
    if not new_kwh or not (source or "").startswith("measured"):
        return None
    health = capacity_kwh / new_kwh * 100.0
    return {"new_kwh": round(new_kwh, 1), "measured_kwh": round(capacity_kwh, 1),
            "source": source, "health_pct": round(health, 1),
            "degradation_pct": round(max(100.0 - health, 0.0), 1)}


def _usable_capacity(session: Session, vehicle: Vehicle, settings) -> tuple[float, str]:
    """Usable pack capacity (kWh) for turning a drive's range/SoC delta into
    kWh, plus where it came from.

    Primary method: the factory spec for this exact variant (model/badge/
    wheel from the trim, generation from the VIN year) minus the car's own
    measured degradation (from range-projection history, the same figure the
    Battery Health card shows) — this ties the capacity used for every kWh/%
    calculation to the same degradation signal already displayed elsewhere,
    instead of two unrelated numbers that can silently disagree (e.g. a car
    showing 7% degradation implying, via a noisy charge-derived figure, a
    pack far smaller than spec-minus-7% would say).

    Falls back to the measured charge EMA when degradation data isn't
    available yet (a freshly-linked car with little reading history), then
    spec alone, then a generic default. An explicit config override always
    wins outright.
    """
    if settings.battery_capacity_kwh and settings.battery_capacity_kwh > 0:
        return settings.battery_capacity_kwh, "override"
    spec = _new_capacity_kwh(vehicle)
    # The car's own charging sessions outrank the spec-derived figure, because
    # they measure THIS pack rather than infer it. Spec minus degradation was
    # preferred while the charge-derived number was thought to be the noisy
    # one; four readings off the car's own energy screen have since put the
    # spec path about 1% high every time, which is the wrong direction for a
    # figure every kWh and every ringgit is scaled by.
    #
    # Gated, not trusted blindly: enough sessions for a median to mean
    # something, and within MEASURED_CAPACITY_MAX_DRIFT of spec so a run of bad
    # rows cannot walk the constant away from physical sense. Below either bar
    # it falls through to exactly what it did before.
    # The car's own energy screen outranks even that. Every other estimate
    # here reaches the pack through the charge side and an efficiency
    # constant; this one is the discharge itself, measured by a pack model
    # that owes nothing to ours, and pooled it is an order of magnitude
    # sharper than the charge median — 0.07% against 1.4% on this car. Gated
    # on total SoC points rather than on a count of readings, because that is
    # what sets the precision, and clamped against spec like every other
    # figure so a mistyped panel cannot walk the constant away.
    screen = _screen_capacity(session)
    if (screen.get("kwh")
            and (screen.get("soc_points") or 0) >= SCREEN_CAPACITY_MIN_POINTS
            and _screen_reading_fresh(screen)
            # Plausible as a pack at all, which is the only check available
            # when the variant has no spec to compare against — and rows can
            # reach the store without passing the entry check, from an older
            # build or by hand.
            and 45.0 <= screen["kwh"] <= 95.0
            and (not spec
                 or abs(screen["kwh"] - spec) <= spec * MEASURED_CAPACITY_MAX_DRIFT)):
        return screen["kwh"], f"measured from {screen['readings']} screen readings"
    # Next, the pack as the stream measures it across a charge: EnergyRemaining
    # against the displayed %, each pair read at one instant. The same
    # discharge-free ratio the screen readings take by hand, so a new copy
    # stops reading every Long Range as the 75 kWh spec after its first charge
    # of 20 points, with no screenshot. Only paired sessions: an unpaired one
    # can end on a stale % (7 Oct read 1.1% high that way).
    stream = _stream_capacity(session)
    paired = sorted(r["implied_capacity_kwh"] for r in stream.get("rows") or []
                    if r.get("paired") and r.get("counts"))
    if paired:
        kwh = round(percentile(paired, 0.5), 1)
        if 45.0 <= kwh <= 95.0 and (not spec or abs(kwh - spec) <= spec * MEASURED_CAPACITY_MAX_DRIFT):
            n = len(paired)
            return kwh, f"measured from {n} streamed charge{'s' if n != 1 else ''}"
    measured, samples = _measured_capacity(session, vehicle)
    if measured and (not spec or abs(measured - spec) <= spec * MEASURED_CAPACITY_MAX_DRIFT):
        return measured, f"measured from {samples} charges"
    if spec:
        degradation = _degradation_pct(session, vehicle, settings)
        if degradation is not None:
            return round(spec * (1 - degradation / 100.0), 1), "spec - degradation"
    if vehicle.battery_capacity_kwh and vehicle.battery_capacity_kwh != 75.0:
        return vehicle.battery_capacity_kwh, "measured"
    return (spec or vehicle.battery_capacity_kwh or 75.0), ("variant spec" if spec else "default")


def _window(
    session: Session, vehicle_id: int, days: int,
    since: datetime | None = None, until: datetime | None = None,
):
    if since is None:
        # Stored start_time is naive MYT wall-clock, so the boundary has to be
        # too — datetime.now() would put it eight hours out on a UTC host and
        # slide every "last N days" window off by that much (see
        # sync.now_local).
        since = sync_mod.now_local() - timedelta(days=days)
    drive_q = select(Drive).where(Drive.vehicle_id == vehicle_id, Drive.start_time >= since)
    charge_q = select(Charge).where(Charge.vehicle_id == vehicle_id, Charge.start_time >= since)
    if until is not None:
        drive_q = drive_q.where(Drive.start_time < until)
        charge_q = charge_q.where(Charge.start_time < until)
    drives = session.scalars(drive_q.order_by(Drive.start_time)).all()
    charges = session.scalars(charge_q.order_by(Charge.start_time)).all()
    return list(drives), list(charges)


def _trip_cost_map(session: Session, vehicle_id: int, left: list | None = None) -> dict[int, dict]:
    """Every trip's cost, priced against the charge-layer history that
    actually supplied its energy (see driving_analysis.layered_trip_costs)
    rather than one flat "latest charge" rate applied to everything. Needs
    the vehicle's FULL history, not just whatever window is being displayed
    — an old trip's correct layer can depend on a charge from well before
    the window starts. A manual per-trip override (Drive.cost_override, set
    via /api/data/set-drive-cost for a trip the charge history can't reach)
    always wins over the computed figure.

    Only the columns the pricing reads. This runs on every dashboard load
    over the car's WHOLE history, so it grows with every trip, and whole Drive
    rows carry place names, coordinates and a speed-profile blob — most of
    each row, none of it needed to price anything.
    """
    from types import SimpleNamespace

    class _D(SimpleNamespace):
        # has_valid_energy() reads wh_per_km, which is a property on Drive.
        @property
        def wh_per_km(self) -> float:
            return (self.energy_used_kwh * 1000.0 / self.distance_km
                    if self.distance_km and self.distance_km > 0 else 0.0)

    drives_all = [
        _D(id=r.id, start_time=r.start_time, energy_used_kwh=r.energy_used_kwh or 0.0,
           distance_km=r.distance_km or 0.0, cost_override=r.cost_override)
        for r in session.execute(
            select(Drive.id, Drive.start_time, Drive.energy_used_kwh,
                   Drive.distance_km, Drive.cost_override)
            .where(Drive.vehicle_id == vehicle_id).order_by(Drive.start_time))]
    charges_all = [
        SimpleNamespace(id=r.id, end_time=r.end_time,
                        energy_added_kwh=r.energy_added_kwh, cost=r.cost)
        for r in session.execute(
            select(Charge.id, Charge.end_time, Charge.energy_added_kwh, Charge.cost)
            .where(Charge.vehicle_id == vehicle_id).order_by(Charge.start_time))]
    costs = driving_analysis.layered_trip_costs(drives_all, charges_all, left)
    for d in drives_all:
        if d.cost_override is not None:
            # A manual figure replaces the layer breakdown rather than sitting
            # beside it — the parts describe how the computed cost was reached,
            # and they no longer explain a number the user typed.
            costs[d.id] = {"cost": d.cost_override, "parts": []}
    return costs


def _idle_inducer(session: Session, vehicle_id: int, start_iso: str, end_iso: str) -> str | None:
    """What was likely running when the car parked into this idle gap, from
    BatteryReading rows logged before it fell asleep — the only part of the
    gap the app ever has visibility into (see BatteryReading.sentry_mode's
    docstring: sync deliberately stops polling once the car sleeps, so it
    can't know what a Sentry/climate toggle did hours into the gap).

    Only ever a positive detection ("Sentry Mode (maybe)"): a reading
    showing it off, or no reading at all for this gap, says nothing
    reliable about the rest of the (unobserved) gap, so it's never reported
    as a confirmed negative. Suffixed "(maybe)" rather than a flat "was on"
    for the same reason — sync polls periodically, not continuously, so a
    single reading can't tell a multi-hour run apart from a few-second
    automatic blip (e.g. a brief door-open waking the car into a quick
    cabin-check cycle); reported as a "was on" duration claim that's
    confirmed for the whole gap, it isn't. Kept short (this renders inline
    in a KPI card subtitle, where every character fights for one line)."""
    rows = session.scalars(
        select(BatteryReading).where(
            BatteryReading.vehicle_id == vehicle_id,
            BatteryReading.ts >= datetime.fromisoformat(start_iso),
            BatteryReading.ts <= datetime.fromisoformat(end_iso),
        )
    ).all()
    sentry = any(r.sentry_mode for r in rows)
    # cabin_overheat_protection ("Off"/"On"/"FanOnly") is the car's *setting*
    # for whether COP is allowed to run at all — most owners leave it "On"
    # permanently as a safety default, so checking that field alone would
    # flag COP as a drain cause on nearly every reading regardless of
    # whether it ever actually activated. cabin_overheat_protection_actively_
    # cooling is the live "is it really running right now" flag — that's the
    # one that means it actually drew power during this gap. When it's on,
    # skip the generic climate_on check entirely rather than reporting both,
    # since COP running is exactly what sets climate_on true in the first
    # place.
    cop = any(r.cabin_overheat_protection_actively_cooling for r in rows)
    climate = not cop and any(r.climate_on for r in rows)
    reasons = [r for r, hit in (
        ("Sentry Mode", sentry), ("cabin overheat protection", cop), ("climate", climate),
    ) if hit]
    if not reasons:
        return None
    # "(maybe)", not "was"/"were on" — see docstring: a single reading can't
    # confirm it ran for the gap's whole duration, only that it was observed
    # on at some point within it. Short and number-invariant (no was/were to
    # pick), since this renders inline in a KPI card subtitle already
    # crowded with the gap's own days/ended-at text.
    return f"{' & '.join(reasons)} (maybe)"


def _live_eta(session: Session, snap: dict, live: dict, capacity_kwh: float) -> dict | None:
    """Distance/time/projected-SoC to the nearest named place the car isn't
    already at, estimated from the live drive's own current position and pace.

    Deliberately not a routed ETA (no map/routing service involved) — just a
    straight-line distance at the drive's own average speed so far, which is
    honest about what it is: a rough "will I make it, and with how much
    battery" gut-check, not turn-by-turn navigation. Needs at least one named
    place (see Place/_geofence_name) to have anything to project toward.
    """
    lat, lon = snap.get("lat"), snap.get("lon")
    if lat is None or lon is None:
        return None
    cur_coords = f"{lat}, {lon}"
    best_place, best_km = None, None
    for p in session.query(Place).all():
        dist = haversine_km(cur_coords, f"{p.lat}, {p.lon}")
        if dist is None or dist <= p.radius_km:
            continue  # unknown, or already there
        if best_km is None or dist < best_km:
            best_place, best_km = p, dist
    if best_place is None:
        return None
    from .. import sync as sync_mod

    # A just-started drive has near-zero avg speed (tiny elapsed time) — fall
    # back to a typical city pace rather than projecting a near-infinite ETA.
    pace = live["avg_speed_kmh"] if live.get("avg_speed_kmh", 0) >= 5.0 else sync_mod.CITY_SPEED_KMH
    wh_per_km = live.get("driving_wh_per_km") or live.get("wh_per_km") or 0.0
    projected_soc = None
    if capacity_kwh and wh_per_km and live.get("soc") is not None:
        used_kwh = best_km * wh_per_km / 1000.0
        projected_soc = round(max(live["soc"] - used_kwh / capacity_kwh * 100.0, 0.0), 1)
    return {
        "place": best_place.name,
        "distance_km": round(best_km, 1),
        "eta_min": round(best_km / pace * 60.0),
        "projected_soc": projected_soc,
    }


_PLACE_CACHE: dict[str, tuple[str, str]] = {}

# How close two coordinates must be to count as the same physical spot for
# naming. A parked car's reported position drifts a few metres between polls,
# so the coords a trip *arrives* at and the ones the next trip *departs* from
# are rarely byte-identical — and an exact-match-only cache then does a second
# lookup that can legitimately return a different nearby business, leaving one
# stop labelled two different ways across consecutive trips (reported:
# "McDonald's Drive Thru" on arrival, a neighbouring company's name on
# departure 13 min later). 60 m is wide enough to absorb that drift and a
# typical car park, narrow enough not to merge genuinely adjacent shopfronts.
_SAME_PLACE_M = 60.0

# Nominatim's usage policy caps anonymous use at ~1 request/second; bursting
# past it earns 429s (or a block), and every failed lookup here degrades a
# trip's name to raw coordinates. Normal sync only ever does a couple of
# lookups per trip close, but bulk relabeling can queue dozens back-to-back,
# so the Nominatim branch of _place_and_area self-paces to this floor.
# (Google's API has real quotas of its own and doesn't need this.)
_NOMINATIM_MIN_INTERVAL_SEC = 1.0
_last_nominatim_at = 0.0

# A place-name service that did not answer is left alone this long. Each try
# waits up to 4 s, a trip needs three, and they are made while the trip is being
# saved: with the service down, the dashboard took 34 s to open and a batch from
# the car 27 s. The trip is saved without a name, and _backfill_names asks later.
GEO_REST_SEC = 120.0
_geo_rest_until: dict[str, float] = {}


def _geo_resting(service: str) -> bool:
    return time.monotonic() < _geo_rest_until.get(service, 0.0)


def _geo_failed(service: str) -> None:
    _geo_rest_until[service] = time.monotonic() + GEO_REST_SEC


def _label_from_google_geocode(data: dict) -> tuple[str, str]:
    """Turn a Google Geocoding API reverse payload into (label, area), in the
    same (specific spot, coarser area) shape _label_from_geocode returns for
    Nominatim, so callers don't need to know which provider answered.

    Google returns several results for the same point at different
    granularities, not reliably ordered specific-first — a POI/establishment
    result is searched for explicitly rather than trusting results[0].
    """
    results = data.get("results") or []
    poi = next(
        (r for r in results
         if "point_of_interest" in r.get("types", []) or "establishment" in r.get("types", [])),
        None,
    )
    best = poi or (results[0] if results else None)
    if not best:
        return "", ""
    comps = {t: c["long_name"] for c in best.get("address_components", []) for t in c.get("types", [])}
    route = (
        f"{comps['street_number']} {comps['route']}" if comps.get("route") and comps.get("street_number")
        else comps.get("route")
    )
    name = (
        comps.get("point_of_interest") or comps.get("premise") or route
        or comps.get("neighborhood") or comps.get("sublocality") or comps.get("locality") or ""
    )
    area = (
        comps.get("sublocality") or comps.get("locality")
        or comps.get("administrative_area_level_2") or comps.get("administrative_area_level_1") or ""
    )
    label = f"{name}, {area}" if name and area and name != area else (name or area)
    return label[:120], area[:120]


# How long the request now being answered may still spend on naming places
# (a moment on the monotonic clock; unset: no limit). A dashboard load waits
# for nobody's map service: what is not named in time is saved by its
# coordinates and named by the 30-minute check.
_GEO_UNTIL = threading.local()
SUMMARY_GEO_SEC = 1.5


def _geo_time_left() -> float:
    until = getattr(_GEO_UNTIL, "at", None)
    return 4.0 if until is None else min(4.0, until - time.monotonic())


def _google_reverse_geocode(lat: str, lon: str, api_key: str) -> tuple[str, str] | None:
    """(label, area) via Google's Geocoding API, or None on any failure/miss
    — the caller falls back to Nominatim, so a bad key or an exhausted quota
    degrades gracefully instead of blocking trip naming."""
    if _geo_resting("google"):
        return None
    try:
        resp = httpx.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={"latlng": f"{lat},{lon}", "key": api_key},
            timeout=max(0.2, _geo_time_left()),
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") != "OK":
            return None
        label, area = _label_from_google_geocode(data)
        return (label, area) if label else None
    except Exception:  # noqa: BLE001 — never let naming block trip logging
        _geo_failed("google")
        return None


def _label_from_geocode(data: dict) -> tuple[str, str]:
    """Turn a Nominatim reverse payload into (label, area).

    ``label`` prefers the most *specific* feature actually at the point — the
    named POI (mall, building, amenity) or the street, with house number when
    present — over the broader neighbourhood/suburb. That's what a person
    calls "the place", so it tracks the real position instead of naming an
    adjacent district; falls back down the granularity ladder so there's
    always a name. ``area`` is the coarser district/suburb it sits in, kept
    separately so callers that need a GPS-jitter-stable grouping key (e.g.
    "did I drive this same route before?") aren't stuck matching on the
    specific label, which can legitimately vary between visits to the same
    place (a different POI/building matched a few metres apart).
    """
    addr = data.get("address") or {}
    # The named feature Nominatim matched at this exact point (a POI/building),
    # then the specific address fields, in decreasing precision.
    poi = (
        data.get("name")
        or addr.get("amenity") or addr.get("shop") or addr.get("building")
        or addr.get("office") or addr.get("leisure") or addr.get("tourism")
    )
    road = addr.get("road")
    if road and addr.get("house_number"):
        road = f"{addr['house_number']} {road}"
    name = (
        poi or road or addr.get("neighbourhood") or addr.get("suburb")
        or addr.get("village") or addr.get("town") or addr.get("city") or ""
    )
    # The surrounding district/city, kept coarser than `name` so the two read
    # as "specific spot, general area" rather than repeating the same word.
    area = (
        addr.get("suburb") or addr.get("city_district") or addr.get("city")
        or addr.get("town") or addr.get("county") or ""
    )
    label = f"{name}, {area}" if name and area and name != area else (name or area)
    return label[:120], area[:120]


def _geofence_name(
    coords: str, session: Session | None, places: list[Place] | None = None,
) -> str | None:
    """Nearest user-defined Place (e.g. "Home", "Office") whose radius
    contains these coords, if any — checked before any network geocode so a
    user's own name for a place always wins over OSM's, and a well-known
    driveway/office never needs a lookup at all.

    ``places`` lets a bulk caller (auto-tag sweeping every trip) load the
    table once and reuse it, instead of one query per coordinate.

    Ties break on the lowest id, which is not decoration. Two rows for the
    same physical place is an ordinary state for this table to be in — this
    car has a pair at Padang Brown and another at Queens Waterfront — and
    with equal distances the winner was whichever the database happened to
    return first. That is not fixed across queries, so one car park could
    label itself two different ways on two page loads, and the per-place
    parked rate is fitted from trips grouped BY that label: the same place
    would split its own evidence in half and each half would be short of the
    hours the fit needs."""
    if not session or not coords or "," not in coords:
        return None
    best_name, best_key = None, None
    for p in (places if places is not None else session.query(Place).all()):
        d = haversine_km(coords, f"{p.lat}, {p.lon}")
        if d is None or d > p.radius_km:
            continue
        key = (d, p.id if p.id is not None else 0)
        if best_key is None or key < best_key:
            best_name, best_key = p.name, key
    return best_name


def _parked_rate_kw_for(session: Session, place: str | None, past_drives: list,
                        past_charges: list, capacity_kwh: float) -> float | None:
    """This car's parked draw at one place, in kW, best source first.

    One definition, because two consumers depend on it agreeing with itself:
    vampire_drain ADDS this back to a parked gap and the correction below
    SUBTRACTS it from the trip whose minutes were taken out of that gap. Two
    rates leave energy created or destroyed at the boundary — which is exactly
    what happened when the gap side learned about places and the trip side did
    not, and again, larger, once a place could be told a figure outright: 99.6
    parked minutes priced at the blended 78 W on one side and Home's 14 on the
    other is 0.1 kWh going missing from one trip.
    """
    if place:
        told = _place_parked_rates(session).get(place)
        if told:
            return told
        fitted = driving_analysis.place_standby_kw(
            past_drives, past_charges, capacity_kwh, place)
        if fitted is not None:
            return fitted
    return _trim_rate_kw(past_drives, past_charges, capacity_kwh)


def _place_parked_rates(session: Session) -> dict[str, float]:
    """Places whose parked draw was read off the car rather than fitted, in kW.

    See Place.parked_draw_w. The fit measures Sentry-armed parks well and
    Sentry-off ones not at all, so this is the only route to a right answer for
    home and work — and it needs setting once per place, not per park.
    """
    return {p.name: p.parked_draw_w / 1000.0
            for p in session.scalars(select(Place)) if p.parked_draw_w}


# How far back the Sentry index looks.
#
# It used to be "for ever", which is not a decision anyone made — it is what
# a query with no bound does. The cost is real and grows on its own: this
# loads on every dashboard read, and the bridge writes readings fast enough
# to reach 40,000 in about three weeks.
#
# Ninety days is a deliberate trade, not a tuning knob. Absence in this index
# means "the car was unreachable through that gap", and past the bound it
# would quietly come to mean "we stopped looking" — so the bound has to be
# far enough back that nothing is still being fitted from there. The parked
# rates are fitted from gaps in the recent history and the car's own draw
# changes with firmware and with what is left running; a reading from last
# spring is not evidence about this month's standby.
SENTRY_HISTORY_DAYS = 90

# Same pattern as _FULL_HISTORY_CACHE just above the dashboard read paths
# below, and for the same reason: this is a read-only classification of
# history that "already tolerates far more slop than" a couple of minutes
# (see _full_history's own docstring), not a figure any write path decides
# from. Found mattering via param/result-byte instrumentation (Sep 2026
# egress round): ten call sites read this per request in places, each one
# re-querying up to 90 days of battery_readings — narrow columns, but at
# ~3,400 rows that is a meaningful chunk of a single dashboard load, paid
# again on every reload even when nothing in that window could have changed.
_PARKED_READINGS_CACHE: dict[int, tuple[float, object]] = {}
_PARKED_READINGS_TTL_SEC = 120.0
# The rows behind it, topped up rather than re-read — see _parked_readings.
_PARKED_READINGS_ROWS: dict[int, tuple[float, list]] = {}
_PARKED_READINGS_FULL_SEC = 6 * 3600.0


def _parked_readings(session: Session, vehicle_id: int):
    """Every battery reading, for telling which parks had Sentry armed.

    A reading is written on any sentry_mode change, so this is enough to state
    each gap even where SoC never moved a whole point — see
    driving.gap_sentry_state. Bounded to SENTRY_HISTORY_DAYS: a gap older than
    that reads as unknown, and is then excluded from both the armed and the
    unarmed fit rather than guessed at.

    Two columns, not whole rows, and indexed here rather than by each caller.
    This is the car's ENTIRE reading history on every dashboard load and it
    only ever grows: at 40,000 readings, building ORM objects for all of them
    cost 415 ms of a 809 ms page, against 56 ms for every query on it put
    together — so the database was never the problem, materialising was. Of
    the twenty-odd columns on a reading this answers one question, needing ts
    and sentry_mode, and SentryIndex keeps nothing else anyway.

    Returning the index rather than a list also stops it being rebuilt: the
    summary asks three separate analyses about the same readings, and each of
    them sorted the whole history again to do it. Cached for
    _PARKED_READINGS_TTL_SEC on top of that, so the ten call sites across a
    dashboard load — and a page reloaded a minute later — share one query
    instead of paying for it again each time.
    """
    now = time.monotonic()
    cached = _PARKED_READINGS_CACHE.get(vehicle_id)
    if cached is not None and now - cached[0] < _PARKED_READINGS_TTL_SEC:
        return cached[1]
    since = sync_mod.now_local() - timedelta(days=SENTRY_HISTORY_DAYS)
    # Past the short TTL, only the readings added since are fetched: the full
    # 90 days was ~4,000 rows and 180 KB of database egress on every dashboard
    # open, to learn about the handful written since the last one. The whole
    # window is re-read every _PARKED_READINGS_FULL_SEC, which picks up the
    # rare reading written out of order (an import) or removed.
    old = _PARKED_READINGS_ROWS.get(vehicle_id)
    fresh = old is None or now - old[0] >= _PARKED_READINGS_FULL_SEC
    q = select(BatteryReading.ts, BatteryReading.sentry_state,
               BatteryReading.sentry_mode, BatteryReading.id).where(
        BatteryReading.vehicle_id == vehicle_id,
        BatteryReading.ts >= since,
        # A reading that knows nothing about Sentry answers nothing:
        # the index skips them when it reads a gap, so carrying them
        # only makes the list longer. Either column will do — a row
        # written since the stream carried the state has both, an
        # older one has only the flag.
        or_(BatteryReading.sentry_state.is_not(None),
            BatteryReading.sentry_mode.is_not(None)))
    # Topped up by row id, not time: telemetry batches arrive late (the car
    # holds its readings while its signal is weak) and are stored with the
    # car's own times, so a new row can be older than the newest one held.
    if fresh:
        rows = [tuple(r) for r in session.execute(q.order_by(BatteryReading.ts)).all()]
        full_at = now
    else:
        full_at, kept = old
        top = max((r[3] for r in kept), default=None)
        if top is not None:
            q = q.where(BatteryReading.id > top)
        rows = sorted([r for r in kept if r[0] >= since] + [
            tuple(r) for r in session.execute(q).all()], key=lambda r: r[0])
    _PARKED_READINGS_ROWS[vehicle_id] = (full_at, rows)
    index = driving_analysis.SentryIndex.from_sorted(
        (ts, driving_analysis.sentry_armed(state, flag))
        for ts, state, flag, _id in rows)
    _PARKED_READINGS_CACHE[vehicle_id] = (now, index)
    return index


# The whole-history query below, held for a short while rather than re-run on
# every request that wants a rate fit. It answers "what does this car
# generally do", a figure that moves on the timescale of drives and charges,
# not of dashboard loads — so a reader who checks the app five times in two
# minutes was paying for the same few hundred rows five times over, off a
# database billed on how many bytes it hands back. Keyed by vehicle_id,
# module-level rather than per-request: the point is to survive BETWEEN
# requests, which a cache built inside one (see _hist a few hundred lines
# down, which only dedupes calls within a single response) cannot do.
_FULL_HISTORY_CACHE: dict[int, tuple[float, list, list]] = {}
# An hour, because the cache is now dropped the moment a commit touches drives
# or charges (below), so the TTL is only a backstop for a write that goes
# around the ORM entirely. At 120 s nearly every dashboard visit refilled it,
# which is the car's entire drive history, full width, growing with every trip.
_FULL_HISTORY_TTL_SEC = 3600.0


def _register_history_invalidation() -> None:
    """Clear _FULL_HISTORY_CACHE after any commit that changed a drive or a
    charge — through the unit of work (add/edit/delete) or an ORM bulk
    UPDATE/DELETE, which is how services.py resets and purges. One process
    serves this app (run.py starts a single uvicorn worker), so clearing it
    here clears it everywhere it is read."""
    from sqlalchemy import event
    from sqlalchemy.orm import Session as _OrmSession

    def touched(session) -> None:
        session.info["history_dirty"] = True

    @event.listens_for(_OrmSession, "after_flush")
    def _flushed(session, _ctx):
        if any(isinstance(o, (Drive, Charge))
               for o in (*session.new, *session.dirty, *session.deleted)):
            touched(session)

    @event.listens_for(_OrmSession, "do_orm_execute")
    def _bulk(state_):
        mapper = state_.bind_mapper
        if ((state_.is_update or state_.is_delete or state_.is_insert)
                and mapper is not None and mapper.class_ in (Drive, Charge)):
            touched(state_.session)

    @event.listens_for(_OrmSession, "after_commit")
    def _committed(session):
        if session.info.pop("history_dirty", False):
            _FULL_HISTORY_CACHE.clear()

    @event.listens_for(_OrmSession, "after_rollback")
    def _rolled_back(session):
        session.info.pop("history_dirty", None)


_register_history_invalidation()


def _home_country(session: Session, vehicle_id: int) -> str:
    """The country most of this car's trips started in — the prefix a trip
    whose own country is not known yet borrows. "" when none is known."""
    from collections import Counter

    counts = Counter(
        (getattr(d, "country", "") or "").upper()
        for d in _full_history(session, vehicle_id)[0])
    counts.pop("", None)
    counts.pop("??", None)
    return counts.most_common(1)[0][0] if counts else ""


def _efficiency_peers(drives: list) -> list:
    """The trips efficiency is judged against: the streamed ones when there
    are any. Polled trips' boundaries are the ones the telemetry work spent
    months correcting — the same reason /api/driving-matrix starts at the
    cutover — so they would fit multipliers to figures already known wrong.
    All of them only when nothing was ever streamed (demo data, a new car).
    """
    streamed = [d for d in drives if (getattr(d, "source", "") or "") == "telemetry"]
    return streamed or list(drives)


def _full_history(session: Session, vehicle_id: int) -> tuple[list, list]:
    """Every drive and charge this car has, for fitting rates that describe the
    CAR rather than whatever window is on screen — see
    driving.vampire_drain's ``rate_history``.

    Cached for ``_FULL_HISTORY_TTL_SEC``: the rows returned are expunged from
    the session before caching, so a later request holding them cannot touch
    anything that would need one (a lazy ``.vehicle`` load, say) without SQLAlchemy
    raising loudly — the callers here only ever read plain columns, all of
    which loaded with the query, so expunging costs them nothing. A trip
    promoted in the last two minutes can be briefly missing from the fit this
    feeds; the fit describes a car's history, not its last two minutes, and
    already tolerates far more slop than that.
    """
    now = time.monotonic()
    cached = _FULL_HISTORY_CACHE.get(vehicle_id)
    if cached is not None and now - cached[0] < _FULL_HISTORY_TTL_SEC:
        return cached[1], cached[2]
    # Its own short session, not the caller's. Expunging from the caller's
    # session detached every Drive the request had ALREADY loaded — the
    # identity map hands back the same objects — so an edit made to one of
    # them after this call (purge, promotion and the summary all load trips
    # and then reach here through _usable_capacity) would silently never be
    # saved. A separate session leaves the caller's objects alone.
    with Session(session.get_bind(), expire_on_commit=False, autoflush=False) as own:
        drives = list(own.scalars(
            select(Drive).where(Drive.vehicle_id == vehicle_id)
            .order_by(Drive.start_time)))
        charges = list(own.scalars(
            select(Charge).where(Charge.vehicle_id == vehicle_id)))
        own.expunge_all()
    _FULL_HISTORY_CACHE[vehicle_id] = (now, drives, charges)
    return drives, charges



def _cached_place_near(coords: str) -> tuple[str, str] | None:
    """An already-resolved label for a coordinate within _SAME_PLACE_M of
    ``coords``, or None. Picks the closest match rather than the first, so a
    dense cache can't attach a slightly-further neighbour's name."""
    best: tuple[str, str] | None = None
    best_km = _SAME_PLACE_M / 1000.0
    for known, result in _PLACE_CACHE.items():
        km = haversine_km(coords, known)
        if km is not None and km <= best_km:
            best, best_km = result, km
    return best


def _place_and_area(coords: str, session: Session | None = None) -> tuple[str, str]:
    """Best-effort reverse geocode of a 'lat, lon' string to (label, area).

    Tries Google's Geocoding API first when GOOGLE_MAPS_API_KEY is set — its
    POI/business coverage is often noticeably better than OpenStreetMap's in
    areas Nominatim only has street-level data for. Falls back to Nominatim
    (no key required) when Google isn't configured or a lookup fails, and
    falls back further to the raw coordinates if both fail — which stay
    searchable in a maps app either way. A coordinate inside a user-defined
    geofence (see _geofence_name) short-circuits this entirely and uses the
    user's own name for both label and area.
    """
    geofenced = _geofence_name(coords, session)
    if geofenced:
        return geofenced, geofenced
    if not coords or "," not in coords:
        return coords, coords
    if coords in _PLACE_CACHE:
        return _PLACE_CACHE[coords]
    # Not an exact hit, but the same spot to within GPS drift? Reuse that
    # name rather than looking it up again — keeps one physical stop labelled
    # consistently across the trip that ends there and the one that starts
    # there (see _SAME_PLACE_M), and saves a paid geocode call besides.
    nearby = _cached_place_near(coords)
    if nearby:
        _PLACE_CACHE[coords] = nearby
        return nearby
    if _geo_time_left() < 0.2:
        return coords, coords
    lat, lon = (p.strip() for p in coords.split(",", 1))
    google_key = get_settings().google_maps_api_key
    google_result = _google_reverse_geocode(lat, lon, google_key) if google_key else None
    if google_result:
        result = google_result
    elif _geo_resting("osm"):
        return coords, coords
    else:
        global _last_nominatim_at
        wait = _NOMINATIM_MIN_INTERVAL_SEC - (time.monotonic() - _last_nominatim_at)
        if _geo_time_left() < max(wait, 0.0) + 0.2:
            return coords, coords
        if wait > 0:
            time.sleep(wait)
        _last_nominatim_at = time.monotonic()
        try:
            resp = httpx.get(
                "https://nominatim.openstreetmap.org/reverse",
                # zoom 18 = building/address level (16 stopped at neighbourhood, so
                # it named a broad district instead of the actual spot);
                # namedetails surfaces the matched feature's own name.
                params={
                    "format": "jsonv2", "lat": lat, "lon": lon,
                    "zoom": 18, "addressdetails": 1, "namedetails": 1,
                },
                headers={"User-Agent": "ev-analyzer/0.1"},
                timeout=max(0.2, _geo_time_left()),
            )
            resp.raise_for_status()
            label, area = _label_from_geocode(resp.json())
            result = (label or coords, area or coords)
        except Exception:  # noqa: BLE001 — never let naming block trip logging
            _geo_failed("osm")
            result = (coords, coords)
    # Cache an ANSWER, never a failure. The fallback returns the coordinates
    # themselves, and storing that made one timeout permanent: every later
    # lookup of the spot — including _cached_place_near for anything within
    # GPS drift of it — got the failure back without retrying.
    #
    # Measured live: two consecutive trips on 13 Aug reading "5.3354,
    # 100.2974" for the same physical stop, one as an arrival and the next as
    # a departure. One Nominatim timeout, two trips permanently unnamed, and
    # every future visit to that spot too.
    #
    # Not caching a miss costs at most one retry per trip closed, which is a
    # handful a day and already rate-limited above.
    if result != (coords, coords):
        _PLACE_CACHE[coords] = result
    return result


# Country answers, keyed by coordinates rounded to 0.01 degree (~1 km): a
# car's trips start from the same handful of places, so after the first week
# almost every lookup is answered here. Process memory only, which is fine —
# the answer is stored on the drive, so a restart never re-asks for old trips.
_COUNTRY_CACHE: dict[tuple[float, float], str] = {}


def _country_at(coords: str) -> str | None:
    """Two-letter country code at a "lat, lon", upper case; "??" when the
    lookup answered but named no country, or when there is nothing to look up
    (coordinates that do not parse — asking again will not change them); None
    only when the geocoder failed, so the caller retries later.

    A country-level (zoom 3) Nominatim reverse, which is light for the
    service and all this needs, behind the same one-request-per-second limit
    every other Nominatim call here respects.
    """
    try:
        lat, lon = (float(p.strip()) for p in (coords or "").split(",", 1))
    except ValueError:
        # Not None: the backfill stops at the first None to wait out a
        # geocoder that is down, and it goes newest first — so one drive with
        # unreadable coordinates blocked every drive older than it, for ever.
        return "??"
    key = (round(lat, 2), round(lon, 2))
    if key in _COUNTRY_CACHE:
        return _COUNTRY_CACHE[key]
    if _geo_resting("osm"):
        return None
    global _last_nominatim_at
    wait = _NOMINATIM_MIN_INTERVAL_SEC - (time.monotonic() - _last_nominatim_at)
    if wait > 0:
        time.sleep(wait)
    _last_nominatim_at = time.monotonic()
    try:
        resp = httpx.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 3,
                    "addressdetails": 1},
            headers={"User-Agent": "ev-analyzer/0.1"}, timeout=4.0)
        resp.raise_for_status()
        code = ((resp.json().get("address") or {}).get("country_code") or "").upper()
    except Exception:  # noqa: BLE001 — a missing prefix, never a failed trip
        _geo_failed("osm")
        return None
    code = code[:2] if len(code) >= 2 else "??"
    _COUNTRY_CACHE[key] = code
    return code


# How many drives one /api/sync tick may look a country up for. Enough to fill
# a history of a few hundred trips within a day of ticks, few enough that a
# tick never spends more than a few seconds on it at one request a second.
COUNTRY_BACKFILL_PER_TICK = 5


def _city_overrides(session: Session) -> list[dict]:
    """The owner's stored city stretches."""
    try:
        items = _json_mod.loads(state.get(session, state.ROAD_CITY_OVERRIDES_KEY) or "[]") or []
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    # The entry an earlier version shipped (see roads.SHIPPED_OVERRIDE_SUFFIX)
    # is retired wherever it is still stored: it marked the Lim Chong Eu
    # Expressway as city. Entries the owner added are never touched.
    kept = [it for it in items
            if not str(it.get("name") or "").endswith(roads.SHIPPED_OVERRIDE_SUFFIX)]
    if len(kept) != len(items):
        state.put(session, state.ROAD_CITY_OVERRIDES_KEY, _json_mod.dumps(kept))
    return kept


def _load_city_overrides(session: Session) -> list[dict]:
    items = _city_overrides(session)
    roads.set_city_overrides(items)
    return items


# Most stop observations kept for traffic-light learning, oldest dropped
# first. A few months of daily commuting; ~30 bytes each.
LEARNED_STOPS_MAX = 1500


def _learned_stops(session: Session) -> list:
    try:
        obs = _json_mod.loads(state.get(session, state.ROAD_LEARNED_STOPS_KEY) or "[]") or []
    except ValueError:
        return []
    return obs if isinstance(obs, list) else []


def _load_learned_signals(session: Session) -> int:
    signals = roads.learned_signals(_learned_stops(session))
    roads.set_learned_signals(signals)
    return len(signals)


def _learn_road_stops(session: Session, stops: list) -> None:
    """Add a closed trip's expressway stop positions to the learning store,
    and re-derive the learned traffic lights. Runs once per trip that stopped
    on an expressway-tagged road — never per batch."""
    obs = _learned_stops(session)
    for lat, lon, ts in stops:
        obs.append([lat, lon, sync_mod._dt(float(ts)).date().isoformat()])
    obs = roads.trim_learned_stops(obs, LEARNED_STOPS_MAX)
    state.put(session, state.ROAD_LEARNED_STOPS_KEY, _json_mod.dumps(obs, separators=(",", ":")))
    roads.set_learned_signals(roads.learned_signals(obs))


# How far "mark the road here as city" reaches from the point given.
CITY_OVERRIDE_RADIUS_DEFAULT_M = 400.0


@router.get("/road-overrides")
def road_overrides(session: Session = Depends(get_session)):
    """Road stretches marked as city whatever the map says. Each is judged
    city within roads.CITY_OVERRIDE_M of its lines — for new trips only: a
    trip's road split is fixed when it is recorded."""
    items = _load_city_overrides(session)
    learned = roads.learned_signals(_learned_stops(session))
    return {"learned_signals": [{"lat": round(a, 5), "lon": round(b, 5)} for a, b in learned],
            "overrides": [{"id": it.get("id"), "name": it.get("name"),
                           "added": it.get("added"),
                           "segments": sum(max(len(l) - 1, 0) for l in it.get("lines") or [])}
                          for it in items],
            "how": ("/api/road-overrides/add?at=<lat>,<lon>&radius_m=400&name=<label> "
                    "marks the expressway/trunk road within radius_m of a point as city; "
                    "/api/road-overrides/delete?id=<id> removes one")}


@router.api_route("/road-overrides/add", methods=["GET", "POST"])
def road_overrides_add(
    at: str = Query(..., description="lat,lon on the road, e.g. 5.3356,100.2978"),
    radius_m: float = Query(CITY_OVERRIDE_RADIUS_DEFAULT_M, ge=50, le=3000, allow_inf_nan=False),
    name: str = Query(""),
    session: Session = Depends(get_session),
):
    """Mark the expressway/trunk road around a point as city.

    Captures the segments of the loaded road map within ``radius_m`` of the
    point — so the road itself, as the map draws it, not a circle that would
    also swallow a real expressway passing nearby only because it is close.
    GET as well as POST so it can be tapped from a phone, like the other
    corrections.
    """
    try:
        lat, lon = (float(x.strip()) for x in at.split(",", 1))
    except ValueError:
        raise HTTPException(422, "at must be 'lat,lon', e.g. 5.3356,100.2978")
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise HTTPException(422, "at must be 'lat,lon'")
    lines = roads.network_lines_near(lat, lon, radius_m)
    if not lines:
        st = roads.status()
        raise HTTPException(
            404, "no expressway/trunk road on the map within that distance"
                 + ("" if st.get("state") == "loaded" else f" (road map {st.get('state')})"))
    items = _city_overrides(session)
    new_id = max([int(it.get("id") or 0) for it in items] + [0]) + 1
    items.append({"id": new_id, "name": name.strip()[:80] or f"near {lat:.4f},{lon:.4f}",
                  "added": sync_mod.now_local().isoformat(timespec="seconds"),
                  "at": [lat, lon], "radius_m": radius_m, "lines": lines})
    state.put(session, state.ROAD_CITY_OVERRIDES_KEY, _json_mod.dumps(items))
    roads.set_city_overrides(items)
    return {"added": new_id, "segments": len(lines),
            "note": "applies to trips recorded from now on"}


@router.api_route("/road-overrides/delete", methods=["GET", "POST"])
def road_overrides_delete(id: int = Query(...), session: Session = Depends(get_session)):
    items = _city_overrides(session)
    kept = [it for it in items if it.get("id") != id]
    if len(kept) == len(items):
        raise HTTPException(404, "no override with that id")
    state.put(session, state.ROAD_CITY_OVERRIDES_KEY, _json_mod.dumps(kept))
    roads.set_city_overrides(kept)
    return {"deleted": id, "remaining": len(kept)}


_BARE_COORDS = re.compile(r"^-?\d+(\.\d+)?, *-?\d+(\.\d+)?$")
_NAMELESS: set[str] = set()      # asked and answered: the map has no name there


def _backfill_names(session: Session, limit: int = COUNTRY_BACKFILL_PER_TICK) -> int:
    """Name the last month's trip ends that were saved as bare coordinates,
    because the place-name service did not answer when the trip was saved."""
    since = sync_mod.now_local() - timedelta(days=30)
    done = asked = 0
    for d in session.scalars(select(Drive).where(Drive.start_time >= since)
                             .order_by(Drive.start_time.desc())).all():
        for end in ("start", "end"):
            coords = getattr(d, f"{end}_coords") or ""
            if (not coords or coords in _NAMELESS
                    or not _BARE_COORDS.match((getattr(d, f"{end}_location") or "").strip())):
                continue
            if asked >= limit or _geo_resting("osm"):
                break
            asked += 1
            name, area = _place_and_area(coords, session)
            if name and name != coords:
                setattr(d, f"{end}_location", name)
                setattr(d, f"{end}_area", area or "")
                done += 1
            elif not _geo_resting("osm"):
                _NAMELESS.add(coords)
    if done:
        session.commit()
    return done


def _backfill_countries(session: Session, limit: int = COUNTRY_BACKFILL_PER_TICK) -> int:
    """Look up the country for a few drives that have coordinates and none
    yet. Newest first, so the trips on screen get their prefix soonest."""
    rows = session.scalars(
        select(Drive).where(Drive.country == "", Drive.start_coords != "")
        .order_by(Drive.start_time.desc()).limit(limit)).all()
    done = 0
    for d in rows:
        code = _country_at(d.start_coords)
        if code is None:
            break  # the geocoder is not answering; try again next tick
        d.country = code
        done += 1
    if done:
        session.commit()
    return done


def _place(coords: str, session: Session | None = None) -> str:
    """Specific place label only — for callers (Charge locations) that don't
    need the coarser route-grouping key."""
    return _place_and_area(coords, session)[0]


def _forward_geocode(query: str) -> tuple[float, float, str] | None:
    """Resolve a typed place/address to (lat, lon, label). Google's Geocoding
    API first when a key is set (better POI coverage), else Nominatim search —
    same free/paid split as reverse geocoding. None on any miss/failure."""
    query = (query or "").strip()
    if not query:
        return None
    key = get_settings().google_maps_api_key
    if key:
        try:
            resp = httpx.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": query, "key": key}, timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") == "OK" and data.get("results"):
                r = data["results"][0]
                loc = r["geometry"]["location"]
                return float(loc["lat"]), float(loc["lng"]), r.get("formatted_address", query)
        except Exception:  # noqa: BLE001 — fall through to Nominatim
            pass
    try:
        resp = httpx.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "jsonv2", "limit": 1, "addressdetails": 0},
            headers={"User-Agent": "ev-analyzer/0.1"}, timeout=5.0)
        resp.raise_for_status()
        hits = resp.json()
        if hits:
            h = hits[0]
            return float(h["lat"]), float(h["lon"]), h.get("display_name", query)[:120]
    except Exception:  # noqa: BLE001
        pass
    return None


# Straight-line distances undercount real roads; this is a rough motorway/
# arterial-network multiplier for the fallback when no routing API answers.
_ROAD_WINDING_FACTOR = 1.3


def _driving_distance_km(
    origin: str, dest: str, depart_epoch: int | None = None,
) -> tuple[float, str, float | None] | None:
    """(km, method, traffic_kmh) between two 'lat, lon' strings. Google
    Directions gives the real driving distance when a key is set; otherwise a
    straight-line estimate scaled by a road-winding factor. ``method`` is
    "driving" or "straight-line" so the UI can be honest about which it showed.
    None if even the straight line can't be computed.

    ``depart_epoch`` (unix seconds, must be in the future) additionally asks
    Google for ``duration_in_traffic`` — its prediction for that departure —
    and returns the average speed that implies for this route. That's the one
    thing the car's own history genuinely cannot know: history averages across
    every route driven at a given hour, and says nothing about whether *this*
    road is jammed at *that* time. Speed is returned rather than a Wh/km
    figure on purpose — converting speed to consumption is done from the
    driver's own measured speed/efficiency slope, not a Google assumption.
    traffic_kmh is None whenever the prediction isn't available.
    """
    key = get_settings().google_maps_api_key
    if key:
        try:
            o = origin.replace(" ", "")
            d = dest.replace(" ", "")
            params = {"origin": o, "destination": d, "key": key}
            if depart_epoch:
                params["departure_time"] = str(int(depart_epoch))
                params["traffic_model"] = "best_guess"
            resp = httpx.get(
                "https://maps.googleapis.com/maps/api/directions/json",
                params=params, timeout=6.0)
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") == "OK" and data.get("routes"):
                leg = data["routes"][0]["legs"][0]
                meters = leg["distance"]["value"]
                secs = (leg.get("duration_in_traffic") or {}).get("value")
                traffic_kmh = (
                    round(meters / 1000.0 / (secs / 3600.0), 1)
                    if secs and secs > 0 else None
                )
                return round(meters / 1000.0, 1), "driving", traffic_kmh
        except Exception:  # noqa: BLE001 — fall through to straight-line
            pass
    straight = haversine_km(origin, dest)
    if straight is None:
        return None
    return round(straight * _ROAD_WINDING_FACTOR, 1), "straight-line", None


def _build_info() -> dict:
    """Deployed version: git SHA (from the host's env) + image build time in MYT."""
    import os
    from pathlib import Path

    from ..sync import MYT

    sha = (os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("GITHUB_SHA") or "")
    sha = sha.strip()[:7] or None
    time_str = None
    for p in ("/app/.build_time", ".build_time"):
        try:
            ts = float(Path(p).read_text().strip())
            time_str = datetime.fromtimestamp(ts, MYT).strftime("%d %b %Y %H%M")
            break
        except (OSError, ValueError):
            continue
    return {"sha": sha, "time": time_str}


# Never call a cron stopped on less than this, however tight its schedule.
# A one-minute cron missing two beats is a blip; calling that an outage would
# make the flag mean nothing within a day.
SYNC_STALE_FLOOR_MIN = 15.0
# How many of its own beats a cron may miss before it is considered stopped.
# Two and a half rather than two: a provider that fires a little late must not
# be able to trip this by itself, and the fault being caught here (a job that
# has been disabled) does not come back on the third beat.
SYNC_STALE_BEATS = 2.5
# How many tick times to keep. Twelve is six hours at a thirty-minute cron —
# long enough that one late firing cannot move the median, short enough that
# changing the schedule is reflected within half a day rather than being
# averaged against however long the previous one ran for.
SYNC_TICKS_KEEP = 12


def _observed_tick_gap_min(session: Session) -> float | None:
    """The interval this deployment's /api/sync cron actually runs at.

    Measured rather than configured, because the app is not told: the schedule
    lives in an external cron service, the README's suggestion is only a
    suggestion, and the right interval genuinely varies (see the README on the
    two limits that pull against each other). Anything comparing against an
    assumed cadence is really asserting the user chose the assumed one.

    Read from a short list of tick times rather than from SYNC_LOG_KEY. The
    log looked like it could answer this and cannot: it is run-length encoded,
    so a stretch of identical outcomes collapses into one ``{o, n, a, b}``
    entry, and a single entry can span a schedule change. Its average gap is
    then a blend of every era it covers, weighted by how long each ran —
    measured live, a deployment whose cron had moved to 30 minutes still
    reported 1.0, because the log still held the months it spent at one
    minute. A dozen plain timestamps cannot blend two schedules.

    The median, not the mean, so a provider firing late or a missed beat moves
    it by nothing.
    """
    import json as _json

    try:
        ticks = sorted(
            float(t) for t in
            (_json.loads(state.get(session, state.SYNC_TICKS_KEY) or "[]") or [])
            if isinstance(t, (int, float)))
    except (ValueError, TypeError):
        return None
    gaps = [b - a for a, b in zip(ticks, ticks[1:]) if b > a]
    # Two intervals is the least that can be called a rhythm. Below it, say so
    # rather than calibrate the whole check against a single gap that might
    # itself be the outage.
    if len(gaps) < 2:
        return None
    gaps.sort()
    mid = len(gaps) // 2
    median = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2.0
    return round(median / 60.0, 1) if median > 0 else None


def _sync_liveness(session: Session) -> dict[str, object]:
    """How long since an /api/sync tick ran to completion, and whether that is
    longer than this cron's own rhythm.

    Reported in minutes rather than as a timestamp because the question is
    always "is it still running", and a phone should not have to subtract two
    ISO strings to answer it.

    ``stale`` asks whether the cron has missed several of ITS OWN beats, not
    whether it is slower than some fixed number. The first version of this
    judged against the fifteen minutes Render sleeps at, which conflated two
    separate questions — is the host awake, and is the watchdog running — and
    those come apart the moment a keep-alive job holds the host up
    independently. Against a fixed threshold a deliberate 30-minute watchdog
    reads as broken on every other check, and a flag that cries wolf half the
    time is worse than no flag, because it teaches the reader to skip it.
    """
    try:
        last = float(state.get(session, state.FULL_TICK_KEY) or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    if not last:
        # No tick has ever completed. A fresh deployment looks like this, and
        # so does a cron that was never set up — which is why it says which
        # it cannot tell rather than reporting a reassuring zero.
        return {"last_tick_min_ago": None, "stale": None,
                "every_min": None,
                "why": "no /api/sync tick has completed yet"}
    mins = round((time.time() - last) / 60.0, 1)
    every = _observed_tick_gap_min(session)
    if every:
        limit = max(every * SYNC_STALE_BEATS, SYNC_STALE_FLOOR_MIN)
        overdue = f"it runs about every {every:g} min"
    else:
        # Not enough history to know the rhythm. SUSPEND_MAX_QUIET_MIN is the
        # app's existing answer to "how long without a completed tick before
        # something is wrong" — reused rather than invented, so there is one
        # such number in the codebase and not two that can drift apart.
        limit = SUSPEND_MAX_QUIET_MIN
        overdue = "its usual interval is not known yet"
    stale = mins > limit
    return {
        "last_tick_min_ago": mins,
        "every_min": every,
        "stale": stale,
        **({"why": f"no /api/sync tick for {mins} min and {overdue} — the "
                   f"telemetry watchdog runs only on that tick, so it is not "
                   f"running either; check the external cron"} if stale else {}),
    }


@router.get("/health")
def health(session: Session = Depends(get_session)):
    source = state.data_source(session)
    mode = "live" if state.is_live(session) else ("imported" if source == "imported" else "demo")
    settings = get_settings()
    promotion, continuity = _cached_health_checks(session)
    _live_flush_spells()
    return {
        "status": "ok",
        "mode": mode,
        "source": source,
        "oauth_available": auth.oauth_configured(),
        # Whether the dashboard needs a passcode, and whether the key the cron
        # and receiver box use is set — so an open install shows up here
        # rather than by someone finding it. Booleans only.
        "protected": {"passcode": bool(get_settings().app_passcode.strip()),
                      "sync_key": bool(get_settings().sync_key.strip())},
        "build": _build_info(),
        # Whether trips are being placed on the map yet (app/roads.py): the
        # expressway network is downloaded by the server after start-up, and
        # until it has loaded every trip falls back to the speed rule.
        "road_network": roads.status(),
        # What the polling tick is for on this deployment. Reported because it
        # is set as an environment variable on the host, which means there is
        # otherwise no way to tell from here whether it took — and the two
        # states differ in what gets written to real history.
        "polling": {
            "writes_history": False,
            "bridge_quiet_alert_min": float(
                getattr(settings, "bridge_quiet_alert_min", 0.0) or 0.0),
            "role": "watchdog only — wake, reachability, stream silence, alerts",
        },
        # Is the cron that drives everything still calling?
        #
        # /api/sync is an external cron (see the README: it is required, and
        # the in-app scheduler is off by default). Everything scheduled hangs
        # off it, including _check_bridge_quiet — the watchdog that reports a
        # dead telemetry path. So a stopped cron silences the alarm for the
        # fault it was built to catch, and nothing anywhere said so: the
        # timestamp was recorded and read only by the sleep back-off.
        #
        # It is also the single cheapest explanation for finding this service
        # cold-starting at all. Render's free tier sleeps after 15 minutes
        # with no request, and a cron on the documented 1-2 minute schedule
        # makes that unreachable — so a service found asleep has not been
        # called, whatever the cron's dashboard claims.
        "sync": _sync_liveness(session),
        # Finished journeys the stream has staged but that are not in the drive
        # history yet, and why if something is stopping them.
        #
        # This is the state a person actually asks about — "I drove half an
        # hour ago and it is not there" — and nothing could answer it. Both
        # automatic promotions catch their exception and roll back, which is
        # right (a sync that dies there loses the poll, the charges and the
        # alerts too) and was silent, which is not: a trip could sit staged
        # indefinitely and the dashboard would look exactly like a car nobody
        # had driven.
        "promotion": promotion,
        # Counts only — see _continuity_health for what they mean and why
        # this couldn't just reuse the dashboard's own (heavier, wider)
        # continuity block.
        "continuity": continuity,
        # What wrote the rows that are actually in the history. The purge takes
        # drives and nothing else, so a database can be entirely streamed in
        # its trips while its charges and readings are still polling's.
        "rows_by_source": _provenance(session),
        # Schema guards the boot declined to install. _ensure_unique_index
        # refuses rather than failing the boot when the data cannot satisfy an
        # index — the right trade, but it reported the refusal only to the
        # host's log, so the one protection against duplicate trips could be
        # absent with nothing readable saying so. Absent from this payload used
        # to mean "no way to tell"; now it means installed.
        "schema": ({"ok": True} if not db.SCHEMA_DECLINED
                   else {"ok": False, "declined": list(db.SCHEMA_DECLINED)}),
    }


# --- Data source: manual import -------------------------------------------


# Largest single file /api/import accepts. A Tesla export is a few MB.
IMPORT_MAX_BYTES = 50 * 1024 * 1024


@router.post("/import")
async def import_data(
    file: list[UploadFile] = File(...),
    erase_live: str = Query("", description="'yes' to replace a linked car's history"),
    session: Session = Depends(get_session),
):
    """Button 1 — load a Tesla privacy/usage data export (CSV/JSON/ZIP).

    REPLACES everything stored: every trip, charge, battery reading and
    service record, and the car itself (services._wipe), with no backup. That
    is the intent for a first import into a fresh or demo install; on an app
    with a linked car it would erase history that cannot be fetched again, so
    it is refused there unless ``erase_live=yes`` says that is what is meant.

    Several files arrive in one request and are merged. The dashboard used to
    post them one at a time, and each post wiped the one before, so only the
    last file of a multi-file import survived.
    """
    live = [v.vin for v in session.scalars(select(Vehicle))
            if v.vin and not v.vin.upper().startswith(("DEMO", "IMPORT"))]
    if live and erase_live != "yes":
        raise HTTPException(
            409, "Importing replaces ALL stored history — every trip, charge and "
                 "battery reading of the linked car, with no backup. Confirm to "
                 "erase it and load the file instead.")
    drives: list = []
    charges: list = []
    for f in file:
        content = await f.read(IMPORT_MAX_BYTES + 1)
        if len(content) > IMPORT_MAX_BYTES:
            raise HTTPException(413, f"{f.filename} is larger than "
                                     f"{IMPORT_MAX_BYTES // (1024 * 1024)} MB.")
        try:
            d, c = parse_upload(f.filename or "upload", content)
        except ImportError_ as exc:
            raise HTTPException(422, f"{f.filename}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"Could not read {f.filename}: {exc}") from exc
        drives += d
        charges += c
    return services.replace_with_import(session, drives, charges)


@router.post("/data/clear-drives")
def clear_drives(session: Session = Depends(get_session)):
    """Wipe the trip history for a clean start (charges/battery data kept).

    Sits behind the passcode gate like every other endpoint.
    """
    deleted = services.clear_drives(session)
    # The streamed trips go too: left behind, the promoter reads them as trips
    # still to write and would put the history back (see _drop_shadow_trips).
    with _SHADOW_LOCK:
        _put_trips(session, [])
        session.commit()
    return {"deleted_drives": deleted}


def _payload_ids(payload: dict) -> list[int]:
    """The "ids" list from a bulk-action body. Anything but a list is refused:
    a bare string would otherwise be iterated per character, so "735" would
    act on rows 7, 3 and 5."""
    raw = payload.get("ids") or []
    if not isinstance(raw, list):
        raise HTTPException(422, "ids must be a list of row ids.")
    return [int(i) for i in raw if str(i).lstrip("-").isdigit()]


@router.post("/data/delete-drives")
def delete_drives(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Delete only the selected trips (by id); charges/battery kept."""
    ids = _payload_ids(payload)
    rows = session.scalars(select(Drive).where(Drive.id.in_(ids))).all() if ids else []
    gone = [(r.vehicle_id, r.start_time, r.end_time, r.shadow_start_ts) for r in rows]
    deleted = services.delete_drives(session, ids)
    _drop_shadow_trips(session, gone)
    return {"deleted_drives": deleted}


# A row's shadow_start_ts is a float near 1.8e9, which a database float column
# holds only to within about a minute; this is the window that still finds it.
SHADOW_TS_SLACK_SEC = 130.0


def _shadow_row_match(t: dict, start, end, shadow_ts) -> bool:
    """Whether streamed trip ``t`` is the one a Drive row was written from:
    the same start to the second (the promoter's own identity), or, for a row
    whose start a repair has since moved, its recorded stream start within
    the float's slack and the two still overlapping in time."""
    try:
        t_start = sync_mod._dt(float(t["start_ts"])).replace(microsecond=0)
        t_end = sync_mod._dt(float(t["end_ts"]))
    except (KeyError, TypeError, ValueError, OSError):
        return False
    if start is not None and t_start == start.replace(microsecond=0):
        return True
    if shadow_ts is None or start is None or end is None:
        return False
    return (abs(float(t["start_ts"]) - float(shadow_ts)) <= SHADOW_TS_SLACK_SEC
            and t_start <= end and start <= t_end)


def _drop_shadow_trips(session: Session, gone: list[tuple]) -> int:
    """Remove the streamed trips the deleted rows were written from.

    Left in the store they look like trips the history has yet to receive:
    on 27 October thirteen deleted ghost trips would have been added back, and
    the cap on unattended additions refused the whole run instead, so four
    real trips that afternoon never reached the history."""
    import json as _json

    if not gone:
        return 0
    with _SHADOW_LOCK:
        try:
            trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
        except ValueError:
            return 0
        kept = [t for t in trips
                if not any(_shadow_row_match(t, s, e, ts) for _v, s, e, ts in gone)]
        if len(kept) != len(trips):
            _put_trips(session, kept)
            session.commit()
        return len(trips) - len(kept)


def _drive_row_dict(d: Drive) -> dict:
    """A Drive serialised whole, for a backup that must survive the model
    changing under it.

    Read off the mapper rather than a hand-written field list: this file has
    added four columns to Drive in the last month alone, and a backup that
    silently stops carrying the newest one is worse than no backup — it
    restores rows that look right and are not.
    """
    out: dict = {}
    for attr in sa_inspect(Drive).mapper.column_attrs:
        value = getattr(d, attr.key)
        out[attr.key] = value.isoformat() if isinstance(value, datetime) else value
    return out


def _drive_from_row_dict(row: dict) -> Drive:
    """The inverse of _drive_row_dict, ignoring any column the model has since
    dropped (a restore should not fail because the schema moved on)."""
    cols = {attr.key: attr for attr in sa_inspect(Drive).mapper.column_attrs}
    kwargs: dict = {}
    for key, value in row.items():
        attr = cols.get(key)
        if attr is None:
            continue
        if isinstance(value, str) and isinstance(attr.columns[0].type, DateTime):
            value = datetime.fromisoformat(value)
        kwargs[key] = value
    return Drive(**kwargs)


def _standby_picture(drives: list, charges: list, capacity_kwh: float,
                     readings: list) -> dict:
    """What the parked-drain fits resolve to for a given set of trips.

    The whole reason not to delete old trips is that these fits are measured
    from the gaps BETWEEN trips, so deleting trips deletes the evidence. Rather
    than assert that, the purge preview runs the fits twice — once over
    everything, once over only the survivors — and shows both. A rate that
    reads null in the "after" column is one the dashboard will stop correcting
    for once the rows are gone.
    """
    places = sorted({(d.end_location or "") for d in drives if d.end_location})
    return {
        "gaps_over_6h": sum(
            1 for a, b in zip(sorted(drives, key=lambda x: x.start_time),
                              sorted(drives, key=lambda x: x.start_time)[1:])
            if (b.start_time - a.end_time).total_seconds() >= 6 * 3600.0),
        "whole_history_kw": driving_analysis.parked_rate_kw(
            drives, charges, capacity_kwh),
        "deep_sleep_kw": driving_analysis.standby_kw(drives, charges, capacity_kwh),
        "sentry_armed_kw": driving_analysis.sentry_standby_kw(
            drives, charges, capacity_kwh, readings, True) if readings else None,
        "by_place_kw": {
            place: driving_analysis.place_standby_kw(
                drives, charges, capacity_kwh, place)
            for place in places},
    }


def _frozen_rates(session: Session) -> dict:
    """The parked-drain fits as they stood when the history still supported
    them. Empty when nothing has been frozen — which is the normal state."""
    raw = state.get(session, state.FROZEN_RATES_KEY)
    return _json_mod.loads(raw) if raw else {}


def _parse_frozen_rates(raw: str, previous: dict) -> dict:
    """Frozen rates supplied by hand, validated before they are trusted.

    These numbers reshape real trip energy — vampire_drain substitutes a rate
    for the measurement on any gap too short to measure (see its comments) —
    so every one is bounded by the same STANDBY_PLAUSIBLE_KW the fit itself is
    bounded by. A typo that puts a decimal point in the wrong place must be
    refused here rather than quietly repricing a month of parks.
    """
    try:
        given = _json_mod.loads(raw)
    except ValueError:
        return {"error": "rates is not valid JSON"}
    if not isinstance(given, dict):
        return {"error": "rates must be a JSON object"}
    lo, hi = driving_analysis.STANDBY_PLAUSIBLE_KW

    def _kw(value, label):
        if value is None:
            return None, None
        try:
            kw = float(value)
        except (TypeError, ValueError):
            return None, f"{label} is not a number"
        if not (lo <= kw <= hi):
            return None, f"{label} = {kw} kW is outside the plausible band {lo}-{hi} kW"
        return kw, None

    places = {}
    for name, value in (given.get("places") or {}).items():
        kw, err = _kw(value, f"places[{name}]")
        if err:
            return {"error": err}
        if kw is not None:
            places[str(name)] = kw
    out = {
        "at": sync_mod.now_local().isoformat(timespec="seconds"),
        "places": {**(previous.get("places") or {}), **places},
        "source": "supplied",
    }
    for key in ("sentry_armed_kw", "whole_history_kw"):
        kw, err = _kw(given.get(key), key)
        if err:
            return {"error": err}
        out[key] = kw if kw is not None else previous.get(key)
    if previous:
        out["kept_from"] = previous.get("at")
    return out


def _freeze_parked_rates(session: Session, vehicle, capacity_kwh: float) -> dict:
    """Record what the parked-drain fits currently resolve to, so they survive
    the trips they were measured from being deleted.

    Only rates that actually resolve are stored. A None is not frozen as a
    None — that would pin "unmeasurable" in place and stop a later, better
    history from ever producing a figure.

    Deliberately NOT written into Place.parked_draw_w, even though that field
    already outranks the fit. That column means one specific thing (see
    Place.parked_draw_w): a draw read off the car's own Park screen, which
    measures to 0.1% where the fit measures to a whole SoC point and carries a
    cooling bias on top. Seven Home nights fitted 32 W where the screen implies
    14. Storing a fit there would make a worse number indistinguishable from a
    better one for ever, so the frozen fits get their own layer, ranked below
    the screen reading and above nothing at all.
    """
    drives = list(session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id).order_by(Drive.start_time)))
    charges = list(session.scalars(select(Charge).where(Charge.vehicle_id == vehicle.id)))
    readings = _parked_readings(session, vehicle.id)
    places = sorted({(d.end_location or "") for d in drives if d.end_location})

    fitted = {}
    for place in places:
        kw = driving_analysis.place_standby_kw(drives, charges, capacity_kwh, place)
        if kw:
            fitted[place] = kw
    ordered = sorted(drives, key=lambda d: d.start_time)
    frozen = {
        "at": sync_mod.now_local().isoformat(timespec="seconds"),
        "places": fitted,
        "sentry_armed_kw": driving_analysis.sentry_standby_kw(
            drives, charges, capacity_kwh, readings, True) if readings else None,
        "whole_history_kw": driving_analysis.parked_rate_kw(drives, charges, capacity_kwh),
        "from_drives": len(drives),
        "from_gaps": sum(1 for a, b in zip(ordered, ordered[1:])
                         if (b.start_time - a.end_time).total_seconds() >= 6 * 3600.0),
    }

    # Merged over whatever is already frozen, never replacing a rate with a
    # blank. This layer records what the fits said WHILE THEY HAD EVIDENCE, so
    # a re-freeze against a history that can no longer produce a figure has
    # nothing better to offer than the figure already stored.
    #
    # Reported live, and the reason this is not a "replace outright" as first
    # written: a second purge run against an already-purged database re-froze
    # from the 19 surviving trips and wiped Home (0.032), Office (0.030) and
    # the armed-Sentry rate (0.233) — the exact four numbers the freeze had
    # been added to save one commit earlier.
    previous = _frozen_rates(session)
    if previous:
        merged_places = dict(previous.get("places") or {})
        merged_places.update(frozen["places"])
        frozen["places"] = merged_places
        for key in ("sentry_armed_kw", "whole_history_kw"):
            if frozen.get(key) is None:
                frozen[key] = previous.get(key)
        frozen["kept_from"] = previous.get("at")
    return frozen


@router.api_route("/data/freeze-parked-rates", methods=["GET", "POST"])
def freeze_parked_rates(
    apply: bool = Query(False),
    rates: str | None = Query(None),
    session: Session = Depends(get_session),
):
    """Pin the parked-drain fits at their current values.

    Worth doing before anything that shrinks the drive history, and harmless
    otherwise: a frozen rate is consulted only where the live fit no longer
    resolves, so while the history is intact this changes nothing at all.

    Plans by default. Re-running MERGES over what is already stored: a rate
    the current history can still fit replaces the frozen one, and a rate it
    can no longer fit keeps whatever was frozen before. See
    _freeze_parked_rates for the incident that settled this — replacing
    outright meant a second run against an already-purged database wiped the
    four rates the first run had saved. /api/data/thaw-parked-rates is the way
    to clear the set deliberately.
    """
    vehicle = _first_vehicle(session)
    if vehicle is None:
        return {"error": "no vehicle"}
    settings = get_settings()
    capacity_kwh, _ = _usable_capacity(session, vehicle, settings)
    if rates is not None:
        # Set the figures directly instead of fitting them. The one case this
        # is for: the history a rate was measured from is already gone, so
        # there is nothing left to fit and the number survives only in a
        # /api/data/purge-pre-telemetry plan someone still has a copy of.
        frozen = _parse_frozen_rates(rates, _frozen_rates(session))
        if "error" in frozen:
            return frozen
    else:
        frozen = _freeze_parked_rates(session, vehicle, capacity_kwh)
    out = dict(frozen)
    out["would_freeze_places"] = len(frozen["places"])
    out["previous"] = _frozen_rates(session) or None
    if not apply:
        out["applied"] = False
        return out
    state.put(session, state.FROZEN_RATES_KEY, _json_mod.dumps(frozen))
    session.commit()
    out["applied"] = True
    return out


@router.api_route("/data/thaw-parked-rates", methods=["GET", "POST"])
def thaw_parked_rates(session: Session = Depends(get_session)):
    """Discard the frozen fits and go back to measuring from the history
    alone. The counterpart to freeze, and what to call after restoring a
    purge — with the trips back, the live fit is the better number again and
    a stale floor under it is just noise."""
    had = _frozen_rates(session)
    state.delete(session, state.FROZEN_RATES_KEY)
    session.commit()
    return {"thawed": bool(had), "was": had or None}


# How much of the shorter trip must overlap the longer before the two are one
# journey recorded twice. Well over half: two genuinely separate trips can
# touch at the edges (a trip closed a moment late, the next opened a moment
# early) and must not be read as duplicates of each other.
DUPLICATE_OVERLAP_SHARE = 0.6


@router.api_route("/data/duplicate-trips", methods=["GET", "POST"])
def duplicate_trips(
    days: int = Query(30, ge=1, le=730),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Find journeys recorded twice, and remove the weaker copy.

    Two sources writing one history is how this happens, and it is not
    hypothetical: on 11 September the stream recorded the 11:48 trip as row
    727 and the half-hourly cron wrote the same journey again as row 728, at
    0.432 kWh and 40 Wh/km because polling saw only part of it. Both rows
    stood, and a duplicate journey double-counts distance and energy in every
    total on the dashboard.

    Which copy goes is decided by evidence, not by age. A telemetry row is
    kept over a polled one — it saw the whole journey rather than two samples
    of it — and where neither is telemetry the longer-observed row wins, since
    the shorter one is the one that missed something.

    Plans by default. Removed rows are serialised first, into their own key
    rather than the purge's: two single-slot backups overwriting each other is
    exactly how the purge backup was lost.
    """
    vehicle = _first_vehicle(session)
    if vehicle is None:
        return {"error": "no vehicle"}
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.start_time >= since)
        .order_by(Drive.start_time)
    ).all()

    def seconds(d) -> float:
        return max((d.end_time - d.start_time).total_seconds(), 0.0)

    pairs: list[dict] = []
    doomed: dict[int, object] = {}
    for i, a in enumerate(drives):
        for b in drives[i + 1:]:
            if b.start_time >= a.end_time:
                break  # ordered by start, so nothing later can overlap either
            overlap = (min(a.end_time, b.end_time)
                       - max(a.start_time, b.start_time)).total_seconds()
            shorter = min(seconds(a), seconds(b))
            if shorter <= 0 or overlap / shorter < DUPLICATE_OVERLAP_SHARE:
                continue
            a_tel = (a.source or "") == "telemetry"
            b_tel = (b.source or "") == "telemetry"
            if a_tel != b_tel:
                keep, drop = (a, b) if a_tel else (b, a)
                why = "telemetry saw the whole journey"
            else:
                keep, drop = (a, b) if seconds(a) >= seconds(b) else (b, a)
                why = "observed for longer"
            if drop.id in doomed or keep.id in doomed:
                continue
            doomed[drop.id] = drop
            pairs.append({
                "overlap_pct": round(overlap / shorter * 100.0, 1),
                "keep": {"id": keep.id, "source": keep.source or "polled",
                         "km": round(keep.distance_km or 0.0, 3),
                         "kwh": round(keep.energy_used_kwh or 0.0, 3),
                         "min": round(seconds(keep) / 60.0, 1),
                         "start": keep.start_time.isoformat(timespec="seconds")},
                "drop": {"id": drop.id, "source": drop.source or "polled",
                         "km": round(drop.distance_km or 0.0, 3),
                         "kwh": round(drop.energy_used_kwh or 0.0, 3),
                         "min": round(seconds(drop) / 60.0, 1),
                         "start": drop.start_time.isoformat(timespec="seconds")},
                "why": why,
            })

    plan = {
        "window_days": days,
        "trips_checked": len(drives),
        "would_remove": len(pairs),
        # What the duplicates are adding to every total on the dashboard.
        "double_counted_km": round(
            sum(p["drop"]["km"] for p in pairs), 2),
        "double_counted_kwh": round(
            sum(p["drop"]["kwh"] for p in pairs), 2),
        "pairs": pairs,
    }
    if not apply:
        plan["applied"] = False
        return plan
    if pairs:
        # Accumulated, not replaced. This endpoint is re-runnable by design —
        # duplicates appear whenever promotion races itself — and each run
        # removes a different row, so a single-slot backup means run two
        # throws away what run one saved. That is the precise failure this
        # key was split off from the purge's to avoid (see state.py), and
        # writing it blind reproduced it inside the key meant to prevent it.
        #
        # Keyed by drive id so a re-run cannot enter the same row twice, and
        # the older copy wins: it is the one whose deletion actually happened.
        rows = {}
        try:
            prior = _json_mod.loads(
                state.get(session, state.DEDUPED_DRIVES_KEY) or "{}") or {}
        except ValueError:
            # Unreadable is not empty. Overwriting it would destroy rows that
            # may still be there, so the new ones go beside it under a name
            # that says what happened, and nothing is lost silently.
            prior = {}
            plan["backup_unreadable"] = True
        for row in (prior.get("rows") or []):
            if row.get("id") is not None:
                rows[row["id"]] = row
        for drive in doomed.values():
            row = _drive_row_dict(drive)
            rows.setdefault(row.get("id"), row)
        backup = {"at": sync_mod.now_local().isoformat(timespec="seconds"),
                  "rows": list(rows.values())}
        state.put(session, state.DEDUPED_DRIVES_KEY, _json_mod.dumps(backup))
        # Committed before the delete, for the same reason the purge does it:
        # losing a backup and keeping the delete costs the history, while the
        # reverse costs nothing.
        session.commit()
        services.delete_drives(session, list(doomed))
        plan["backup_rows"] = len(rows)
        plan["restore_with"] = "/api/data/restore-deduped-drives?apply=true"
    plan["applied"] = True
    plan["removed"] = len(pairs)
    return plan


def _staged_trip_starts(session: Session) -> list:
    """Start times of the finished shadow trips waiting to be promoted."""
    import json as _json

    try:
        rows = _json.loads(
            state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        return []
    out = []
    for t in rows:
        ts = t.get("start_ts")
        if ts:
            out.append(sync_mod._dt(float(ts)))
    return out


@_holding_shadow_lock
def _purge_drives_before(session: Session, vehicle, cutover: datetime,
                         apply: bool, freeze: bool, backup_key: str,
                         restore_path: str) -> dict:
    """Delete every trip starting before ``cutover``, reversibly.

    Extracted so the two purges — everything before telemetry, and everything
    before a boundary drawn by hand — share one body. They differ only in where
    the cutover comes from and which slot the backup lands in; the ordering that
    makes the delete survivable is the part that must not be written twice.

    That ordering, in the order it matters:

    - the plan is the default, and it prices the deletion in the fits that will
      actually change rather than in the abstract;
    - the parked rates are frozen first, because deleting the gaps they stand
      on is what takes them null, and a purge without the freeze recreates by
      deletion the very bug place_standby_kw was written to fix;
    - the backup is written AND COMMITTED before the delete. Sharing one
      transaction would make a failure between them cost nothing, but a failure
      that commits the delete and loses the backup costs the history — so they
      are ordered to leave only the harmless outcome available;
    - nothing to delete means nothing may be WRITTEN. Measured live on the
      pre-telemetry purge: a second apply=true against an already-purged
      database re-froze the rates from the emptied history and wrote a zero-row
      backup over the one holding all 268 deleted trips. Both destinations are
      single slots, so a no-op run destroyed the two things the endpoint exists
      to protect.

    ``backup_key`` is a parameter and never a default for the same reason: two
    single-slot backups sharing one key overwrite each other, which is how the
    dedupe backup was lost.
    """
    doomed = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.start_time < cutover)
        .order_by(Drive.start_time)
    ).all()
    kept = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.start_time >= cutover)
        .order_by(Drive.start_time)
    ).all()
    all_drives = list(doomed) + list(kept)
    charges = list(session.scalars(select(Charge).where(Charge.vehicle_id == vehicle.id)))
    readings = _parked_readings(session, vehicle.id)
    settings = get_settings()
    capacity_kwh, _ = _usable_capacity(session, vehicle, settings)

    plan = {
        "cutover": cutover.isoformat(timespec="minutes"),
        "would_delete": len(doomed),
        "would_keep": len(kept),
        "oldest": doomed[0].start_time.isoformat(timespec="minutes") if doomed else None,
        "newest": doomed[-1].start_time.isoformat(timespec="minutes") if doomed else None,
        "distance_km": round(sum(d.distance_km for d in doomed), 1),
        "energy_kwh": round(sum(d.energy_used_kwh for d in doomed), 1),
        # Untouched by this operation, and named so because "delete my old
        # trips" reads like it might take them too. Battery health is fitted
        # from readings and usable capacity from charges; neither moves.
        "charges_kept": len(charges),
        # Counted, not len(readings): the index deliberately holds only the
        # readings that carry a sentry state, and this line is reporting how
        # much of the car's record survives the purge.
        "readings_kept": session.scalar(select(func.count()).select_from(
            BatteryReading).where(BatteryReading.vehicle_id == vehicle.id)),
        "standby_fits": {
            "before": _standby_picture(all_drives, charges, capacity_kwh, readings),
            "after": _standby_picture(list(kept), charges, capacity_kwh, readings),
        },
        # What applying would carry across the deletion. Read this against the
        # "after" column: every rate listed here is one that goes null under
        # "after" and keeps working anyway.
        "would_freeze": _freeze_parked_rates(session, vehicle, capacity_kwh) if freeze else None,
        # Staged trips that would be dropped with the rows. Without this the
        # delete is undone by the next promotion, so it belongs in the plan
        # beside what is being deleted rather than as a surprise on apply.
        "would_drop_staged": sum(
            1 for t in _staged_trip_starts(session) if t < cutover),
        # The driving matrix fits PK, ID and SE LIVE and never consults the
        # frozen rates — those are a floor under vampire_drain alone. So these
        # rows go blank on a purge that leaves under 24 hours of 6-hour-plus
        # parks behind, and the freeze does not save them. Computed rather than
        # warned about, because the plan is where the cost of the delete is
        # supposed to be legible and this is the cost most easily mistaken
        # afterwards for a bug.
        "matrix_parked": {
            "before": driving_analysis.parked_decomposition(
                all_drives, charges, capacity_kwh, readings),
            "after": driving_analysis.parked_decomposition(
                list(kept), charges, capacity_kwh, readings),
        },
    }
    if not apply:
        plan["applied"] = False
        return plan

    # Which staged trips belong to the window being purged, worked out BEFORE
    # the no-op check — because "no rows to delete" is not the same as "nothing
    # to do". A purge applied before this function learned to drop shadow trips
    # leaves them stranded, and re-running it over the same window is exactly
    # how they get cleared; returning early on an empty row set made that
    # impossible and the re-run report success having done nothing.
    try:
        staged_all = _json_mod.loads(
            state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        staged_all = []
    keep_staged, drop_staged = [], []
    for t in staged_all:
        ts = t.get("start_ts")
        started = sync_mod._dt(float(ts)) if ts else None
        (drop_staged if started and started < cutover else keep_staged).append(t)

    if not doomed and not drop_staged:
        plan["applied"] = True
        plan["deleted"] = 0
        plan["note"] = ("nothing older than the cutover — no rows deleted, no "
                        "staged trips dropped, and the stored backup and frozen "
                        "rates were left alone")
        return plan

    # Only when rows are actually going. With nothing deleted there is no
    # history to lose, so a re-freeze would replace measurements with whatever
    # the surviving window can still support for no reason at all.
    if freeze and doomed:
        frozen = _freeze_parked_rates(session, vehicle, capacity_kwh)
        state.put(session, state.FROZEN_RATES_KEY, _json_mod.dumps(frozen))
        plan["froze"] = {
            "places": len(frozen["places"]),
            "sentry_armed_kw": frozen["sentry_armed_kw"],
            "whole_history_kw": frozen["whole_history_kw"],
            "from_gaps": frozen["from_gaps"],
        }

    # The shadow trips behind the deleted rows go too, or the purge is undone.
    #
    # Measured live, and it is what sent this looking: purging 24 drives left
    # their finished shadow trips staged, so the very next promotion planned to
    # ADD all 22 of them back. Worse than merely undoing the delete — 22 adds
    # is over PROMOTE_AUTO_MAX_ADD, which refuses the whole run, so a trip
    # driven that morning sat behind a queue of resurrected ones and never
    # appeared at all.
    #
    # Kept in the same backup as the rows, so the restore can put both back and
    # "reversible" stays true of the whole operation rather than half of it.
    backup = {
        "at": sync_mod.now_local().isoformat(timespec="seconds"),
        "cutover": cutover.isoformat(),
        "rows": [_drive_row_dict(d) for d in doomed],
        "shadow_trips": drop_staged,
    }
    existing_raw = state.get(session, backup_key)
    existing = _json_mod.loads(existing_raw) if existing_raw else {}
    if existing.get("rows") and not backup["rows"]:
        # A backup holding rows is never replaced by one holding none. But the
        # shadow trips being dropped now belong to the purge that stranded
        # them, so they are folded INTO that backup rather than lost — keeping
        # the whole episode reversible by the one restore.
        if drop_staged:
            existing["shadow_trips"] = (
                (existing.get("shadow_trips") or []) + drop_staged)
            state.put(session, backup_key, _json_mod.dumps(existing))
        plan["backup_kept"] = len(existing["rows"])
    else:
        # A backup that already holds rows is being replaced, and the rows it
        # held are about to stop being restorable. That is reported rather than
        # done quietly: the previous purge's history is not this purge's to
        # discard without saying so.
        if existing.get("rows"):
            plan["backup_replaced"] = len(existing["rows"])
        state.put(session, backup_key, _json_mod.dumps(backup))
    if drop_staged:
        _put_trips(session, keep_staged)
        plan["shadow_trips_dropped"] = len(drop_staged)
    session.commit()
    deleted = services.delete_drives(session, [d.id for d in doomed])
    plan["applied"] = True
    plan["deleted"] = deleted
    plan["backup_rows"] = len(backup["rows"])
    plan["restore_with"] = restore_path
    return plan


@router.api_route("/data/purge-pre-telemetry", methods=["GET", "POST"])
def purge_pre_telemetry(
    apply: bool = Query(False),
    freeze: bool = Query(True),
    session: Session = Depends(get_session),
):
    """Delete every trip that predates telemetry, keeping charges and readings.

    The cutover is the earliest trip whose ``source`` is "telemetry" — not a
    date typed in by hand, because the boundary that matters is where the
    streamed history actually begins and only the rows know that.

    Plans by default; pass ``apply=true`` to carry it out. The plan runs the
    parked-drain fits over both the full history and the survivors alone, so
    the cost is stated in the numbers that will actually change rather than
    in the abstract: any rate that reads null under ``after`` is one the
    dashboard stops being able to measure.

    Reversible. Every deleted row is serialised into state.PURGED_DRIVES_KEY
    first, and /api/data/restore-purged-drives puts them back — the polled
    history cannot be re-fetched from Tesla, so deleting it without a copy
    would be the one irreversible act in this app.

    Applying also freezes the parked-drain fits first (``freeze=false`` to
    skip). Measured on the real history: deleting 268 trips takes the gaps the
    fits stand on from 74 to 3, which drops Home (0.032 kW), Office (0.030 kW)
    and the Sentry-armed rate (0.233 kW) to null and leaves one blended 0.083
    kW describing nowhere the car actually parks. That blend is precisely what
    place_standby_kw was written to replace, so a purge without the freeze
    would recreate the bug by deletion. The frozen figures are consulted only
    where the live fit returns None, so restoring the trips makes them inert.
    """
    vehicle = _first_vehicle(session)
    if vehicle is None:
        return {"error": "no vehicle"}
    cutover = session.scalar(
        select(func.min(Drive.start_time)).where(
            Drive.vehicle_id == vehicle.id, Drive.source == "telemetry")
    )
    if cutover is None:
        # Refused rather than defaulted: with no telemetry-sourced row there is
        # no boundary, and the obvious fallback ("everything older than today")
        # would delete the entire history.
        return {"error": "no telemetry-sourced trips yet — nothing defines the cutover",
                "deleted": 0}

    return _purge_drives_before(
        session, vehicle, cutover, apply, freeze,
        state.PURGED_DRIVES_KEY, "/api/data/restore-purged-drives?apply=true")


@router.api_route("/data/purge-stale-drives", methods=["GET", "POST"])
def purge_stale_drives(
    keep_last: int = Query(0, ge=0, le=2000),
    before: str = Query(""),
    apply: bool = Query(False),
    freeze: bool = Query(True),
    session: Session = Depends(get_session),
):
    """Delete the trips older than a boundary you name, keeping the newest.

    For clearing out trips an earlier version of the logic produced. ``keep_last``
    keeps the newest N and deletes everything before them; ``before`` takes an
    ISO date instead. One or the other, never both — they are two ways of naming
    one boundary and accepting both invites a disagreement between them.

    The boundary has to be given. It cannot be derived, because THE ROWS DO NOT
    RECORD WHICH CODE VERSION WROTE THEM: the fields the newest logic adds
    (out_temp_end_c, ended_on) are also absent from a perfectly current trip
    whose stream never reported them, so any query for "trips from before the
    fixes" also condemns good rows. Nor is it inherited from the matrix window,
    deliberately — that boundary is reversible and this one is not, and a delete
    should never inherit its extent from a display setting.

    Plans by default; ``apply=true`` carries it out. Same body as the
    pre-telemetry purge, so the same protections hold: the rows are serialised
    and committed before anything is deleted, the parked rates are frozen first,
    and a run with nothing to delete writes nothing at all.

    Its backup lives in its OWN slot, not the pre-telemetry purge's. Two
    single-slot backups sharing a key overwrite each other, which is exactly how
    the dedupe backup came to have no way back.

    One cost the freeze does not cover: the driving matrix fits PK, ID and SE
    live and never reads the frozen rates, so a purge that leaves under 24 hours
    of 6-hour-plus parks behind blanks those rows until new parks accumulate.
    Restore with /api/data/restore-stale-drives?apply=true.
    """
    vehicle = _first_vehicle(session)
    if vehicle is None:
        return {"error": "no vehicle"}
    if keep_last and before:
        raise HTTPException(422, "give keep_last or before, not both — they are "
                                 "two ways of naming one boundary")
    if before:
        try:
            cutover = datetime.fromisoformat(before)
        except ValueError:
            raise HTTPException(422, "before must be an ISO date or datetime, "
                                     "e.g. 2026-09-12 or 2026-09-12T08:30")
        if cutover.tzinfo is not None:
            cutover = cutover.replace(tzinfo=None)
    elif keep_last:
        starts = session.scalars(
            select(Drive.start_time).where(Drive.vehicle_id == vehicle.id)
            .order_by(Drive.start_time.desc()).limit(keep_last)
        ).all()
        if len(starts) < keep_last:
            # Fewer trips than asked to keep, so there is nothing older to
            # delete. Refused rather than answered with a no-op, because
            # "keep the last 9" against 4 trips is a mistaken assumption about
            # the history and worth hearing about before apply=true is added.
            raise HTTPException(
                422, f"only {len(starts)} trips exist, so keeping the last "
                     f"{keep_last} would delete nothing")
        cutover = starts[-1]
    else:
        raise HTTPException(
            422, "name a boundary: keep_last=N to keep the newest N trips, or "
                 "before=YYYY-MM-DD. It cannot be derived — the rows do not "
                 "record which code version wrote them")
    return _purge_drives_before(
        session, vehicle, cutover, apply, freeze,
        state.PURGED_STALE_DRIVES_KEY,
        "/api/data/restore-stale-drives?apply=true")


@router.api_route("/data/restore-stale-drives", methods=["GET", "POST"])
def restore_stale_drives(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Put back the trips /api/data/purge-stale-drives deleted.

    Same body as the other two restores — the deletes differ and the way back
    does not, and one of them having quietly had no way back at all is reason
    enough not to keep copies of this that can drift.
    """
    return _restore_drives_from(session, state.PURGED_STALE_DRIVES_KEY, apply)


@_holding_shadow_lock
def _restore_drives_from(session: Session, key: str, apply: bool) -> dict:
    """Put back drive rows serialised into ``key`` by whichever delete made it.

    Shared by both restores because the deletes differ and the way back does
    not: rows go back under their ORIGINAL ids, so trip numbers, the
    car-readings log (which references drive ids) and every stored cost
    override line up again, and a row whose id is already present is skipped
    rather than overwritten — a restore must never clobber a trip recorded
    since the delete.
    """
    raw = state.get(session, key)
    if not raw:
        return {"error": "no backup stored", "restored": 0}
    try:
        backup = _json_mod.loads(raw) or {}
    except ValueError:
        # Reported, not swallowed. An unreadable backup is the one state where
        # rows are gone and nothing can bring them back, and it must never be
        # indistinguishable from having nothing to restore.
        return {"error": "backup is stored but cannot be parsed",
                "restored": 0, "unreadable": True}
    rows = backup.get("rows") or []
    present = set(session.scalars(select(Drive.id)).all())
    # And by the drives unique key, not only by id. A trip re-promoted from
    # the stream since the delete holds the same (vehicle, start) under a new
    # id, and inserting the old row beside it failed the whole restore.
    taken = {(v, t.replace(microsecond=0)) for v, t in session.execute(
        select(Drive.vehicle_id, Drive.start_time)).all() if t}

    def _key(r):
        try:
            return (r.get("vehicle_id"),
                    datetime.fromisoformat(r["start_time"]).replace(microsecond=0))
        except (KeyError, TypeError, ValueError):
            return None

    missing = [r for r in rows
               if r.get("id") not in present and _key(r) not in taken]
    # The shadow trips the purge dropped alongside the rows. Put back too, or
    # the restore returns the history without the staging that produced it —
    # and a later correction from the stream would have nothing to correct.
    staged_back = backup.get("shadow_trips") or []
    plan = {
        "deleted_at": backup.get("at"),
        "in_backup": len(rows),
        "would_restore": len(missing),
        "already_present": len(rows) - len(missing),
        "shadow_trips_in_backup": len(staged_back),
    }
    if backup.get("cutover"):
        plan["cutover"] = backup["cutover"]
    if not apply:
        plan["applied"] = False
        return plan
    for row in missing:
        session.add(_drive_from_row_dict(row))
    if staged_back:
        # Merged by start_ts rather than appended: a shadow trip that has since
        # been re-staged by the stream must not end up in the list twice, which
        # would plan the same journey as two additions.
        try:
            now_staged = _json_mod.loads(
                state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
        except ValueError:
            now_staged = []
        have = {t.get("start_ts") for t in now_staged}
        merged = now_staged + [t for t in staged_back
                               if t.get("start_ts") not in have]
        merged.sort(key=lambda t: float(t.get("start_ts") or 0.0))
        _put_trips(session, merged)
        plan["shadow_trips_restored"] = len(merged) - len(now_staged)
    session.commit()
    plan["applied"] = True
    plan["restored"] = len(missing)
    return plan


@router.api_route("/data/restore-deduped-drives", methods=["GET", "POST"])
def restore_deduped_drives(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Put back the trips /api/data/duplicate-trips removed.

    This existed on neither side until now. duplicate-trips deleted rows and
    serialised them into state.DEDUPED_DRIVES_KEY, and nothing in the app ever
    read that key — the rows were saved into a drawer with no handle. The one
    test touching it asserted the key was non-empty, which confirms a backup
    was WRITTEN and says nothing about whether it can be read back, so the gap
    survived every pass that looked at test coverage.

    Plans by default, like every other destructive-adjacent endpoint here.
    """
    return _restore_drives_from(session, state.DEDUPED_DRIVES_KEY, apply)


@router.api_route("/data/restore-purged-drives", methods=["GET", "POST"])
def restore_purged_drives(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Put back the trips /api/data/purge-pre-telemetry deleted.

    Restores each row under its original id, so trip numbers, the car-readings
    log (which references drive ids) and every stored cost override line up
    again. Rows whose id is already present are skipped rather than
    overwritten — a restore must never clobber a trip recorded since the
    purge. Plans by default, like the purge.

    Body shared with the dedupe restore: the two deletes differ and the way
    back does not, and one of them having quietly had no way back at all is
    reason enough not to keep two copies of this that can drift.
    """
    return _restore_drives_from(session, state.PURGED_DRIVES_KEY, apply)


@router.post("/data/reset-tags")
def reset_tags(session: Session = Depends(get_session)):
    """Clear the work/personal tag on every trip, back to untagged."""
    reset = services.reset_tags(session)
    return {"reset_tags": reset}


@router.post("/data/auto-tag")
def auto_tag(session: Session = Depends(get_session)):
    """Tag every trip Work/Personal by matching its start/end coordinates
    against the Office/Home Place right now — the same geofence match every
    other Place-aware feature uses, so this reflects your latest Place
    definitions, not whatever a trip's location text happened to say when
    it was logged. A Place counts as the office/home if its name contains
    that word ("Office", "My Office", "office hq" all work — matched on
    whole words, so "Home" matches but "Hometown Cafe" doesn't). Office wins
    if a trip touches both (a commute or a client visit is still a work
    trip); a trip touching neither is set back to untagged. Places are the
    single source of truth here: this overwrites every trip's tag, including
    ones set by hand, not just gaps.

    ``office_place``/``home_place`` in the response say whether any Place
    qualified at all, so the UI can tell "0 changed because everything was
    already right" apart from "0 changed because no Place is named for
    either" — the latter used to fail silently.
    """
    places = session.query(Place).all()
    def has_word(word: str, text: str) -> bool:
        return re.search(rf"\b{word}\b", text.lower()) is not None

    office_place = any(has_word("office", p.name) for p in places)
    home_place = any(has_word("home", p.name) for p in places)
    changed = 0
    for d in session.scalars(select(Drive)).all():
        names = {
            (_geofence_name(c, session, places=places) or "")
            for c in (d.start_coords, d.end_coords) if c
        }
        is_office = any(has_word("office", n) for n in names)
        is_home = any(has_word("home", n) for n in names)
        # With an Office defined, to or from it is work and every other trip
        # personal, the same rule new trips get; without one, only a trip
        # touching Home is tagged.
        new_tag = "work" if is_office else "personal" if (is_home or office_place) else ""
        if new_tag != d.tag:
            d.tag = new_tag
            changed += 1
    session.commit()
    return {"changed": changed, "office_place": office_place, "home_place": home_place}


def _relabel_drives(session: Session, ids: list[int] | None) -> dict:
    """Re-geocode trips' start/end locations from their stored raw
    coordinates, discarding whatever's currently shown — a Place name from a
    geofence that's since been deleted/moved, or a result cached before a
    better geocoder (e.g. Google, once GOOGLE_MAPS_API_KEY is set) was
    configured. Still goes through the normal lookup (geofence match first,
    then Google-or-Nominatim), so a trip that genuinely belongs to a Place
    comes right back labeled with it — this refreshes stale labels, it
    doesn't strip correct ones. ``ids=None`` means every trip.

    Also clears the trip's Work/Personal tag (manual or from a prior
    Auto-tag run) — a location reset is meant to be a clean slate for the
    trip's whole place-derived identity, not just the label text, and an
    old tag calculated against a location that's about to change is exactly
    as stale as the location was. Re-tag afterwards with Auto-tag if you
    want it filled back in from the refreshed location.

    Distance, energy, timing and everything else are untouched.
    """
    query = select(Drive)
    if ids is not None:
        query = query.where(Drive.id.in_(ids))
    relabeled = skipped = 0
    # Evict each distinct coordinate from the cache once per run, not once per
    # drive — several trips parked at the same spot would otherwise discard
    # each other's just-refreshed result and re-geocode the same point over
    # the network N times (needlessly slow, and needless load against
    # Nominatim's 1 req/sec policy — see _NOMINATIM_MIN_INTERVAL_SEC).
    refreshed: set[str] = set()

    def _fresh(coords: str) -> tuple[str, str]:
        if coords not in refreshed:
            _PLACE_CACHE.pop(coords, None)
            refreshed.add(coords)
        return _place_and_area(coords, session)

    def _named(coords: str, name: str, area: str) -> tuple[str, str]:
        # No answer from the service is no reason to lose the name it has.
        got = _fresh(coords)
        return (name, area) if got[0] == coords and name else got

    for d in session.scalars(query).all():
        if not d.start_coords and not d.end_coords:
            skipped += 1
            continue
        if d.start_coords:
            d.start_location, d.start_area = _named(d.start_coords, d.start_location, d.start_area)
        if d.end_coords:
            d.end_location, d.end_area = _named(d.end_coords, d.end_location, d.end_area)
        d.tag = ""
        relabeled += 1
    session.commit()
    return {"relabeled": relabeled, "skipped": skipped}


@router.post("/data/relabel-all-drives")
def relabel_all_drives(session: Session = Depends(get_session)):
    """Re-geocode every trip's location — see _relabel_drives."""
    return _relabel_drives(session, None)


@router.post("/data/relabel-drives")
def relabel_drives(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Re-geocode only the selected trips' locations (by id) — see
    _relabel_drives."""
    ids = _payload_ids(payload)
    return _relabel_drives(session, ids)


@router.post("/data/clear-charges")
def clear_charges(session: Session = Depends(get_session)):
    """Wipe the charging history for a clean start (trips/battery data kept).

    Sits behind the passcode gate like every other endpoint.
    """
    deleted = services.clear_charges(session)
    # The streamed sessions too, for the reason _drop_shadow_trips gives.
    with _SHADOW_LOCK:
        state.put(session, state.TELEMETRY_CHARGES_KEY, "[]")
        session.commit()
    return {"deleted_charges": deleted}


@router.post("/data/delete-charges")
def delete_charges(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Delete only the selected charges (by id); trips/battery kept."""
    ids = _payload_ids(payload)
    rows = session.scalars(select(Charge).where(Charge.id.in_(ids))).all() if ids else []
    gone = [(r.start_time, r.end_time) for r in rows if r.start_time and r.end_time]
    deleted = services.delete_charges(session, ids)
    _drop_shadow_charges(session, gone)
    return {"deleted_charges": deleted}


def _drop_shadow_charges(session: Session, gone: list[tuple]) -> int:
    """Remove the streamed sessions behind deleted charges: two charging
    sessions cannot overlap, so a streamed one overlapping a deleted row is
    the one it was written from (or the same session polling recorded).
    Left behind, the promoter would add it back."""
    import json as _json

    if not gone:
        return 0
    with _SHADOW_LOCK:
        try:
            charges = _json.loads(state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
        except ValueError:
            return 0

        def hit(c: dict) -> bool:
            try:
                c_start = sync_mod._dt(float(c["start_ts"]))
                c_end = sync_mod._dt(float(c["end_ts"]))
            except (KeyError, TypeError, ValueError, OSError):
                return False
            return any(c_start <= e and s <= c_end for s, e in gone)

        kept = [c for c in charges if not hit(c)]
        if len(kept) != len(charges):
            state.put(session, state.TELEMETRY_CHARGES_KEY, _json.dumps(kept))
            session.commit()
        return len(charges) - len(kept)


@router.post("/data/tag-drive")
def tag_drive(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Set (or clear) a single trip's work/personal/... category."""
    drive_id = payload.get("id")
    if not isinstance(drive_id, int):
        raise HTTPException(400, "Missing or invalid 'id'.")
    tag = str(payload.get("tag") or "")
    if not services.tag_drive(session, drive_id, tag):
        raise HTTPException(404, "Trip not found.")
    return {"id": drive_id, "tag": tag}


@router.post("/data/set-drive-cost")
def set_drive_cost(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Manually price a trip the charge-layer cost model couldn't reach —
    every charge in the vehicle's history was already fully consumed by
    earlier trips with no new charge since (see
    driving_analysis.layered_trip_costs). Pass cost=None (or omit it) to
    clear a previously-set override and let it price automatically again."""
    drive_id = payload.get("id")
    if not isinstance(drive_id, int):
        raise HTTPException(400, "Missing or invalid 'id'.")
    cost = payload.get("cost")
    if cost is not None:
        try:
            cost = float(cost)
        except (TypeError, ValueError):
            raise HTTPException(400, "Invalid 'cost'.")
        if cost < 0:
            raise HTTPException(400, "'cost' must be >= 0.")
    drive = services.set_drive_cost(session, drive_id, cost)
    if drive is None:
        raise HTTPException(404, "Trip not found.")
    return {"id": drive_id, "cost_override": drive.cost_override}


@router.api_route("/data/set-road", methods=["GET", "POST"])
def set_road(
    trip_id: int = Query(..., alias="id", description="Trip id"),
    road: str = Query(..., description="city, highway, or auto to follow the map"),
    session: Session = Depends(get_session),
):
    """Say which road a trip was on, overriding the map — for a trip recorded
    before the map got it right (trip 3127: Jalan Sultan Azlan Shah, read as
    expressway). The recorded road split is kept as it was; this only decides
    how it is read, so road=auto puts the trip back on the map's verdict.

    GET as well as POST so it can be tapped from a phone, like the other
    corrections.
    """
    road = (road or "").strip().lower()
    if road not in ("city", "highway", "auto"):
        raise HTTPException(422, "road must be city, highway or auto")
    drive = session.get(Drive, trip_id)
    if drive is None:
        raise HTTPException(404, "Trip not found.")
    was = drive.road_override or "auto"
    drive.road_override = "" if road == "auto" else road
    session.commit()
    c = _classify_cuts(session, drive.vehicle_id)
    return {"id": trip_id, "was": was, "road": road,
            "mode": driving_analysis.drive_mode(drive, c),
            "why": driving_analysis.drive_mode_explained(drive, c).get("why")}


@router.post("/data/edit-drive")
def edit_drive(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Manually correct a trip's start and/or end time — for a no-signal
    park/departure the sync-time estimate still got wrong (see sync.py's
    pace-based corrections, which fix this going forward but can't rewrite
    already-logged trips). distance_km/energy_used_kwh are untouched (they
    come from the odometer/SoC readings, not the clock); duration_min and
    avg_speed_kmh are recalculated from the new times.
    """
    drive_id = payload.get("id")
    if not isinstance(drive_id, int):
        raise HTTPException(400, "Missing or invalid 'id'.")
    start_time = end_time = None
    try:
        if payload.get("start_time"):
            start_time = datetime.fromisoformat(payload["start_time"])
        if payload.get("end_time"):
            end_time = datetime.fromisoformat(payload["end_time"])
    except ValueError:
        raise HTTPException(400, "Invalid 'start_time'/'end_time' (expected ISO format).")
    if start_time is None and end_time is None:
        raise HTTPException(400, "Provide 'start_time' and/or 'end_time'.")
    try:
        drive = services.edit_drive(session, drive_id, start_time, end_time)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if drive is None:
        raise HTTPException(404, "Trip not found.")
    return {
        "id": drive.id,
        "start_time": drive.start_time.isoformat(timespec="minutes"),
        "end_time": drive.end_time.isoformat(timespec="minutes"),
        "duration_min": drive.duration_min,
        "avg_speed_kmh": drive.avg_speed_kmh,
    }


# --- Named places (geofenced Home/Office/... trip labels) -----------------


def _relabel_existing(session: Session, place: Place) -> int:
    """Retroactively apply a new/changed geofence's name to already-logged
    trips (and charges, where the raw coords are still recoverable) whose
    stored coordinates fall inside its radius — so defining "Home" today
    renames the driveway on last month's trips too, not just future ones.

    Charge rows don't keep a separate raw-coords column (only the already-
    resolved ``location`` label), so a charge can only be relabeled here when
    that label still looks like coordinates — i.e. the geocode never
    resolved it to a name. Charges already labeled by Nominatim are left as
    they are; only new charges going through ``_place`` pick up the geofence
    from here on.
    """
    changed = 0
    place_coords = f"{place.lat}, {place.lon}"
    drives = session.scalars(
        select(Drive).where((Drive.start_coords != "") | (Drive.end_coords != ""))
    ).all()
    for d in drives:
        if d.start_coords:
            dist = haversine_km(d.start_coords, place_coords)
            if dist is not None and dist <= place.radius_km:
                d.start_location = place.name
                d.start_area = place.name
                changed += 1
        if d.end_coords:
            dist = haversine_km(d.end_coords, place_coords)
            if dist is not None and dist <= place.radius_km:
                d.end_location = place.name
                d.end_area = place.name
                changed += 1
    for c in session.scalars(select(Charge)).all():
        if c.location and "," in c.location:
            dist = haversine_km(c.location, place_coords)
            if dist is not None and dist <= place.radius_km:
                c.location = place.name
                changed += 1
    return changed


@router.get("/places")
def list_places(session: Session = Depends(get_session)):
    """User-defined geofences that override trip/charge location names."""
    places = session.scalars(select(Place).order_by(Place.name)).all()
    return [
        {"id": p.id, "name": p.name, "lat": p.lat, "lon": p.lon,
         "radius_km": p.radius_km, "departure_pace_kmh": p.departure_pace_kmh,
         "parked_draw_w": p.parked_draw_w}
        for p in places
    ]


@router.post("/places")
def create_place(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Add (or, by name, update) a named geofence and relabel matching history."""
    name = str(payload.get("name") or "").strip()[:60]
    if not name:
        raise HTTPException(400, "Missing 'name'.")
    try:
        lat = float(payload["lat"])
        lon = float(payload["lon"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "Missing or invalid 'lat'/'lon'.")
    radius_km = float(payload.get("radius_km") or 0.15)
    radius_km = max(0.02, min(radius_km, 5.0))  # sane bounds: 20 m to 5 km
    # Absent means "unchanged", not "clear it" — the dashboard's place editor
    # predates this field and posts without it, so reading a missing key as 0
    # would silently wipe the pace every time a geofence was nudged.
    pace = payload.get("departure_pace_kmh")
    if pace is not None:
        try:
            pace = float(pace)
        except (TypeError, ValueError):
            raise HTTPException(400, "Invalid 'departure_pace_kmh'.")
        # 0 clears it (back to the global default); otherwise a walking pace
        # and a motorway average both mean someone typed the wrong thing.
        if pace and not 5.0 <= pace <= 90.0:
            raise HTTPException(400, "departure_pace_kmh must be 0, or between 5 and 90.")

    place = session.scalars(select(Place).where(Place.name == name)).first()
    if place:
        place.lat, place.lon, place.radius_km = lat, lon, radius_km
    else:
        place = Place(name=name, lat=lat, lon=lon, radius_km=radius_km,
                      created_at=sync_mod.now_local())
        session.add(place)
    if pace is not None:
        place.departure_pace_kmh = pace
    session.flush()
    relabeled = _relabel_existing(session, place)
    session.commit()
    _PLACE_CACHE.clear()  # a newly-named geofence can relabel already-cached coords
    return {"id": place.id, "name": place.name, "lat": place.lat, "lon": place.lon,
            "radius_km": place.radius_km,
            "departure_pace_kmh": place.departure_pace_kmh, "relabeled": relabeled}


@router.get("/set-departure-pace")
def set_departure_pace(
    place: str, kmh: float, session: Session = Depends(get_session)
):
    """Record how fast the car actually gets away from a named place, km/h.

    Only affects departures the sleep-recheck window did not see: the trip's
    distance and energy are anchored to the odometer and SoC either way, so
    this moves the logged START TIME and nothing else. Pass kmh=0 to go back
    to the global default (sync.DEPARTURE_PACE_KMH).

    Where the number comes from, since the app cannot measure it: take a trip
    whose diagnostics show a large ``start_lost_km``, read the car's own
    duration for it off the Trips screen, and divide the blind distance by
    the minutes the car was really driving before we first saw it. Three
    such readings at Home gave 47, 55 and 45 km/h.

    A GET so it can be run from the address bar, like the repair endpoints.
    """
    row = session.scalars(
        select(Place).where(func.lower(Place.name) == place.strip().lower())
    ).first()
    if row is None:
        known = [p.name for p in session.scalars(select(Place).order_by(Place.name))]
        raise HTTPException(404, f"No place named {place!r}. Known places: {known}")
    if kmh and not 5.0 <= kmh <= 90.0:
        raise HTTPException(400, "kmh must be 0 (use the default), or between 5 and 90.")
    was = row.departure_pace_kmh
    row.departure_pace_kmh = round(kmh, 1)
    session.commit()
    return {
        "place": row.name,
        "departure_pace_kmh": row.departure_pace_kmh,
        "was": was,
        "default_kmh": sync_mod.DEPARTURE_PACE_KMH,
        "applies_to": "future departures only — already-logged trips keep their times",
    }


@router.get("/set-arrival-tail")
def set_arrival_tail(place: str, km: float,
                     session: Session = Depends(get_session)):
    """Record how far this car drives past its last poll, arriving HERE.

    The app medians the tails a poll happened to catch at a place. That set is
    missing exactly the cases it most needs: a tail goes unmeasured when the
    signal dies before the car stops, which is what a long tail IS. So the fit
    is drawn from the short ones and reads low.

    Where to get the number: the car's own trip meter against the app's. Two
    ways it shows up, and they are the same quantity seen from either side —
    the arriving trip reads SHORT by it, or, if nothing corrects the anchor,
    the next departure from here reads LONG by it. Measured at Home: 0.585 km
    short on trip 457, 0.4 km long on trip 487, against a fitted 0.275.

    Affects the estimated arrival distance at this place, and therefore that
    trip's Wh/km. 0 goes back to the fitted median. A GET so it runs from the
    address bar.
    """
    row = session.scalars(
        select(Place).where(func.lower(Place.name) == place.strip().lower())
    ).first()
    if row is None:
        known = [p.name for p in session.scalars(select(Place).order_by(Place.name))]
        raise HTTPException(404, f"No place named {place!r}. Known places: {known}")
    # Past ARRIVAL_EST_MAX_KM this stops being an arrival tail and starts being
    # a drive nobody logged — the same bar the estimator itself refuses at, so
    # a told value cannot walk around it.
    if km and not 0.0 < km <= sync_mod.ARRIVAL_EST_MAX_KM:
        raise HTTPException(
            422, f"{km} km is past ARRIVAL_EST_MAX_KM "
                 f"({sync_mod.ARRIVAL_EST_MAX_KM}) — that is a drive nobody "
                 f"logged rather than the last stretch of one.")
    was, row.arrival_tail_km = row.arrival_tail_km or 0.0, km
    session.commit()
    return {"place": row.name, "arrival_tail_km": km, "was": was,
            "fitted_km": _place_tail_km(session, row.name) if not km else None,
            "note": ("Back to the fitted median." if not km else
                     "Overrides the fitted median for arrivals here.")}

@router.get("/set-parked-draw")
def set_parked_draw(place: str, watts: float,
                    session: Session = Depends(get_session)):
    """Record what this car actually draws parked at a named place, in watts.

    The app fits this from whole-percent SoC across parked gaps. That works
    where Sentry is armed — 231 W measured over 34 SoC points, fifty times the
    quantum — and does not work at all where it is off: seven consecutive Home
    nights read a full point each where the car's own screen implies 14 W and
    predicts one night in five. What is left over is the pack's SoC estimate
    settling as it cools, which is a bias rather than noise, so neither finer
    resolution nor more gaps will remove it.

    Where to get the number: the car's Energy > Park screen, "Since Last
    Charge". It reports the same quantity to 0.1% with the causes broken out.
    Take the percent, multiply by the pack (see /api/health), divide by the
    parked hours in that window, and pass the watts.

    Only affects parked-gap drain and the small standby correction at trip
    boundaries — distance, trip energy and cost are untouched. 0 goes back to
    the fitted rate. A GET so it runs from the address bar.
    """
    row = session.scalars(
        select(Place).where(func.lower(Place.name) == place.strip().lower())
    ).first()
    if row is None:
        known = [p.name for p in session.scalars(select(Place).order_by(Place.name))]
        raise HTTPException(404, f"No place named {place!r}. Known places: {known}")
    # 5 W is below anything a car with a 12 V system does; 2 kW is a heater.
    # Both ends are far outside what this is for, so they catch a units slip
    # (kW typed as W) without pretending to know the right answer.
    if watts and not 5.0 <= watts <= 2000.0:
        raise HTTPException(400, "watts must be 0 (use the fit), or between 5 and 2000.")
    was = row.parked_draw_w
    row.parked_draw_w = round(watts, 1)
    session.commit()
    return {
        "place": row.name,
        "parked_draw_w": row.parked_draw_w,
        "was": was,
        "fitted_kw": driving_analysis.place_standby_kw(
            *_full_history(session, _first_vehicle(session).id),
            _usable_capacity(session, _first_vehicle(session), get_settings())[0],
            row.name),
        "applies_to": "parked gaps, recomputed on every read — history included",
    }


@router.delete("/places/{place_id}")
def delete_place(place_id: int, session: Session = Depends(get_session)):
    """Remove a geofence. Already-relabeled trips keep the place's name —
    only new processing stops applying it."""
    place = session.get(Place, place_id)
    if place is None:
        raise HTTPException(404, "Place not found.")
    session.delete(place)
    session.commit()
    return {"deleted": True}


# --- Service & tyre tracker -------------------------------------------------


@router.get("/service")
def list_service(session: Session = Depends(get_session)):
    """Logged maintenance history plus a due/overdue reading for each known
    service type (see app/analysis/service.py)."""
    vehicle = _first_vehicle(session)
    records = session.scalars(
        select(ServiceRecord)
        .where(ServiceRecord.vehicle_id == vehicle.id)
        .order_by(ServiceRecord.date.desc())
    ).all()
    current_odo = session.scalar(
        select(func.max(BatteryReading.odo_km)).where(BatteryReading.vehicle_id == vehicle.id)
    )
    due = service_analysis.due_status(
        [{"type": r.type, "date": r.date, "odo_km": r.odo_km} for r in records],
        current_odo_km=current_odo,
    )
    for row in due:
        row["last_date"] = row["last_date"].isoformat() if row["last_date"] else None
        row["due_date"] = row["due_date"].isoformat() if row["due_date"] else None
    return {
        "current_odo_km": round(current_odo, 1) if current_odo is not None else None,
        "types": list(service_analysis.SERVICE_INTERVALS.keys()),
        "due": due,
        "records": [
            {"id": r.id, "type": r.type, "date": r.date.isoformat(), "odo_km": r.odo_km,
             "cost": r.cost, "notes": r.notes}
            for r in records
        ],
    }


@router.post("/service")
def add_service(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Log a maintenance event. ``type`` can be any of the known tracked
    types (gets a due-date/odometer projection) or free text (logged for the
    record but never shows as due/overdue)."""
    vehicle = _first_vehicle(session)
    type_ = str(payload.get("type") or "").strip()[:40]
    if not type_:
        raise HTTPException(400, "Missing 'type'.")
    try:
        date = (datetime.fromisoformat(payload["date"]) if payload.get("date")
                else sync_mod.now_local())
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "Invalid 'date' (expected ISO format).")
    if date.tzinfo is not None:
        # Stored naive MYT like every other time here; an aware one made the
        # due-date comparison raise, failing /service and the alerts check.
        date = date.astimezone(sync_mod.MYT).replace(tzinfo=None)
    try:
        odo_km = float(payload.get("odo_km") or 0.0)
        cost = float(payload.get("cost") or 0.0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid 'odo_km'/'cost'.")
    if not (math.isfinite(odo_km) and math.isfinite(cost)) or odo_km < 0 or cost < 0:
        raise HTTPException(400, "Invalid 'odo_km'/'cost'.")
    notes = str(payload.get("notes") or "")[:200]

    record = ServiceRecord(
        vehicle_id=vehicle.id, type=type_, date=date, odo_km=odo_km, cost=cost, notes=notes,
    )
    session.add(record)
    session.commit()
    return {"id": record.id}


@router.delete("/service/{record_id}")
def delete_service(record_id: int, session: Session = Depends(get_session)):
    record = session.get(ServiceRecord, record_id)
    if record is None:
        raise HTTPException(404, "Record not found.")
    session.delete(record)
    session.commit()
    return {"deleted": True}


# --- Data source: link Tesla account --------------------------------------


@router.post("/link/token")
def link_token(
    payload: dict = Body(...), session: Session = Depends(get_session)
):
    """Button 2 (token flow) — link an account with an access token."""
    token = (payload.get("access_token") or "").strip()
    if not token:
        raise HTTPException(422, "access_token is required.")
    try:
        return services.link_with_token(
            session,
            token,
            refresh_token=(payload.get("refresh_token") or "").strip(),
            base_url=(payload.get("base_url") or "").strip() or None,
        )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(401, f"Tesla rejected the token ({exc.response.status_code}).") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Could not link account: {exc}") from exc


def _oauth_redirect_uri(request: Request) -> str:
    """Callback URL derived from the live host, so no env config is needed.

    Cloud proxies terminate TLS, so anything that isn't localhost is forced to
    https (Tesla also refuses plain-http redirect URIs).
    """
    host = request.url.hostname or "localhost"
    if host in ("localhost", "127.0.0.1"):
        return str(request.base_url).rstrip("/") + "/api/link/oauth/callback"
    return f"https://{request.url.netloc}/api/link/oauth/callback"


OAUTH_STATE_COOKIE = "tesla_oauth_state"


@router.get("/link/oauth/start")
def oauth_start(request: Request, session: Session = Depends(get_session)):
    """Button 2 (OAuth flow) — redirect to Tesla's sign-in page."""
    if not auth.oauth_configured():
        raise HTTPException(
            400,
            "Tesla OAuth is not configured. Set TESLA_CLIENT_ID / TESLA_CLIENT_SECRET, "
            "or use the access-token option instead.",
        )
    # One-time Fleet API requirement: register this domain with Tesla. Tesla
    # fetches the public key the app serves under /.well-known/ during the call.
    #
    # Recorded per domain, not once globally. Registration is about a domain —
    # Tesla goes and reads the key from it — so a flag that only remembers
    # "some domain was registered" makes moving to a new one silently skip the
    # step, and the failure surfaces much later as a vehicle refusing to pair
    # against a domain Tesla was never told about.
    domain = (get_settings().tesla_partner_domain or "").strip().lower() \
        or request.url.hostname or ""
    registered_key = f"partner_registered:{domain}"
    if state.get(session, registered_key) != "yes":
        try:
            auth.register_partner(domain)
            state.put(session, registered_key, "yes")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                400,
                f"Tesla app registration for domain '{domain}' failed: {exc}. "
                "Check TESLA_CLIENT_ID / TESLA_CLIENT_SECRET and that this domain "
                "is listed under Allowed Origins in your Tesla developer app.",
            ) from exc
    url, oauth_state = auth.authorize_url(_oauth_redirect_uri(request))
    resp = RedirectResponse(url)
    # Checked on the way back. Without it the callback accepted any code, so
    # a link that sent a signed-in browser to it with someone else's code
    # linked THEIR Tesla account to this dashboard.
    resp.set_cookie(OAUTH_STATE_COOKIE, oauth_state, max_age=600,
                    httponly=True, samesite="lax")
    return resp


@router.get("/link/oauth/callback")
def oauth_callback(
    request: Request,
    code: str | None = None, error: str | None = None,
    state_param: str | None = Query(None, alias="state"),
    session: Session = Depends(get_session),
):
    if error:
        raise HTTPException(400, f"Tesla sign-in failed: {error}")
    if not code:
        raise HTTPException(400, "Missing authorization code.")
    expected = request.cookies.get(OAUTH_STATE_COOKIE, "")
    if not (expected and state_param
            and hmac.compare_digest(expected, state_param)):
        raise HTTPException(400, "Sign-in could not be verified (state mismatch). "
                                 "Start again from the Link button.")
    try:
        tokens = auth.exchange_code(code, _oauth_redirect_uri(request))
        result = services.link_with_token(
            session,
            tokens["access_token"],
            refresh_token=tokens.get("refresh_token", ""),
            base_url=get_settings().tesla_oauth_audience,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"OAuth exchange failed: {exc}") from exc
    # Land the user back on the dashboard.
    from .. import one_server

    resp = RedirectResponse("/setup" if one_server.enabled() else f"/?linked={result['source']}")
    resp.delete_cookie(OAUTH_STATE_COOKIE)
    return resp


def _check_bridge_quiet(session: Session, vehicle, vin: str, snap: dict,
                        settings) -> bool:
    """Tell someone when the stream has gone quiet on a car that is awake.

    This is the whole reason polling still exists. Telemetry is push-only, so
    when it stops there are two explanations and the stream itself cannot tell
    them apart: the car is asleep, which is ordinary, or the receiver is down,
    the certificate has lapsed, or the car's configuration has been taken off
    it — which is not. A one-way channel cannot report its own failure.

    Polling can, because reaching the car at all proves it is awake. An awake
    car streams every twenty seconds or so; an awake car that has said nothing
    for twenty minutes has a broken path between it and here.

    Measured, 11 September: a configuration re-run reported "fields sent: 34"
    and silently took BMSState off the car. Nothing looked wrong. Trips kept
    closing on the gear-and-speed fallback, the dashboard read normally, and
    the only trace was a number nobody had reason to count. That is the shape
    of every failure this check exists for.
    """
    import json as _json

    minutes = float(getattr(settings, "bridge_quiet_alert_min", 0.0) or 0.0)
    if minutes <= 0:
        return False
    try:
        seen = _json.loads(state.get(session, state.TELEMETRY_SEEN_KEY) or "{}") or {}
    except ValueError:
        return False
    last_raw = (seen.get("last_record_ts_by_vin") or {}).get(vin)
    if not last_raw:
        # Never streamed at all. That is a car that was never configured, not
        # a bridge that has failed, and it is not this check's business.
        return False
    last_ts = _telemetry_ts(last_raw)
    if not last_ts:
        return False
    quiet_min = (float(snap.get("ts") or 0.0) - last_ts) / 60.0
    key = state.scoped(state.BRIDGE_QUIET_NOTIFIED_KEY, vin)
    if quiet_min < minutes:
        # Back in touch — re-arm, so the next outage is reported too.
        if state.get(session, key) == "1":
            state.put(session, key, "")
        return False
    if state.get(session, key) == "1":
        return False
    notifications.notify(
        session, "Telemetry has gone quiet",
        f"{vehicle.name} is awake and reachable, but nothing has streamed for "
        f"{quiet_min:.0f} minutes. The receiver, its certificate, or the car's "
        "telemetry configuration is the place to look.",
        tag="bridge-quiet",
    )
    state.put(session, key, "1")
    return True


def _shadow_open(session: Session, vin: str) -> tuple[dict | None, dict | None]:
    """This car's open trip and open charge AS THE STREAM SEES THEM.

    One source of truth for "is the car parked". It used to be two: the
    ingest asked the shadow while polling asked its own state machine, and
    the two answer at rates three orders of magnitude apart — the stream
    knows the car stopped within twenty seconds, a watchdog poll finds out
    hours later.

    The ingest passes its own in-memory shadows rather than calling this,
    deliberately: mid-batch they are ahead of what is stored, and the records
    it is folding in are the very ones that open and close the trip.

    Which matters because the answer GATES ALERTS. A Sentry episode or an
    open door only means something on a parked car, so a polling tick that
    still believed a finished trip was running would suppress a real alert,
    and one that had not yet noticed a trip start would raise a false one
    against a car being driven.
    """
    import json as _json

    def _open(key: str) -> dict | None:
        try:
            shadows = _json.loads(state.get(session, key) or "{}") or {}
        except ValueError:
            return None
        return (shadows.get(vin) or {}).get("open")

    return (_open(state.TELEMETRY_SHADOW_KEY),
            _open(state.TELEMETRY_CHARGE_SHADOW_KEY))


def _evaluate_alerts(session: Session, vehicle, vin: str, snap: dict,
                     open_trip, open_charge, settings) -> None:
    """The three parked-car alerts, from whichever source saw the car.

    Lifted out of the polling tick so the stream can raise them too. That is
    not a tidy-up: polling is being cut back to a wake-up call, and at four
    hours a tick every one of these becomes useless or worse. Low battery
    would be reported some hours after the crossing. A Sentry episode would be
    judged from two SoC readings hours apart. And the intrusion check — which
    exists because an OPENING persists where an alarm does not — would be
    watching a door that someone could open and close twice between ticks.

    Telemetry sees all three properly: Soc every 60s, SentryMode every 10,
    DoorState and the four window fields every 10.

    Safe to run from both paths at once, and that is the point of the state
    keys rather than an accident of them. Each alert is gated on a stored flag
    — LOW_SOC_NOTIFIED_KEY and the rest — so whichever source crosses the line
    first sends the message and the other finds the flag already set. Two
    sources cannot make two notifications out of one event.
    """
    import json as _json

    sentry_now = snap.get("sentry_mode")
    # "Not parked" from BOTH the machine's view and the car's own, because
    # neither alone is enough. An open trip or charge covers the settling
    # minutes after a car stops, where speed is zero but the journey has not
    # closed; the snapshot covers the reverse — a source whose open-session
    # state is stale or absent, looking at a car that is plainly moving.
    #
    # This is what the polled path used to get for free from its own state
    # machine and no longer does. Erring toward "in session" can only ever
    # SUPPRESS an alert, never invent one, which is the safe direction for
    # something that pushes to a phone.
    in_session = (
        bool(open_trip) or bool(open_charge)
        or sync_mod.is_driving(snap) or bool(snap.get("charging")))

    # Low-battery alert: fires once per low episode (a state.py flag,
    # cleared once SoC recovers past the threshold + a small hysteresis
    # band so it doesn't flicker on/off right at the line), not on every
    # sync tick while it stays low.
    threshold = settings.low_soc_notify_pct
    if threshold > 0:
        notified_key = state.scoped(state.LOW_SOC_NOTIFIED_KEY, vin)
        already_notified = state.get(session, notified_key) == "1"
        if snap["soc"] <= threshold and not already_notified:
            notifications.notify(
                session, "Battery low",
                f"{vehicle.name} is at {snap['soc']:.0f}% — time to plug in.",
                tag="low-soc",
            )
            state.put(session, notified_key, "1")
        elif snap["soc"] > threshold + 5 and already_notified:
            state.put(session, notified_key, "")

    # Live Sentry-drain alert: Sentry Mode keeps the car online, so this
    # poll sees it draining in near-real-time (unlike a truly asleep car).
    # Anchor the SoC when a parked-with-Sentry episode starts, then fire
    # once it's cost at least sentry_drain_notify_pct points — a prompt
    # "turn it off" nudge, not a next-day retrospective. The episode resets
    # whenever the car drives/charges or Sentry stops actually watching
    # (below), so a real short errand with Sentry on never trips it.
    #
    # Gated on sentry_armed, not the raw sentry_now boolean. That boolean is
    # true for every state but Off — including Idle, which is Sentry enabled
    # and NOT YET watching: the ~2.5 minutes after a park starts before Idle
    # promotes to Armed, and the whole of a park at a location Sentry has been
    # told to exclude (home, work). The accuracy record measured Idle's own
    # draw directly against the car's Park tab: an office park sat Idle the
    # entire day and Sentry's own line never moved. A car that only ever sees
    # Idle parks — Sentry left on, every park at a recognised place — got the
    # drain warning on ordinary standby loss it could do nothing about, which
    # is the "too much" this was reported as. sentry_armed already exists for
    # exactly this distinction (the parked-drain rate fit uses it), so this
    # reuses it rather than inventing a second answer to the same question.
    sentry_pct = settings.sentry_drain_notify_pct
    if sentry_pct > 0:
        ep_key = state.scoped(state.SENTRY_DRAIN_EPISODE_KEY, vin)
        sentry_notified_key = state.scoped(state.SENTRY_DRAIN_NOTIFIED_KEY, vin)
        armed_now = driving_analysis.sentry_armed(snap.get("sentry_state"), sentry_now)
        parked_sentry = bool(armed_now) and not in_session
        if parked_sentry:
            ep_raw = state.get(session, ep_key)
            if not ep_raw:
                state.put(session, ep_key, _json.dumps({"soc": snap["soc"]}))
            else:
                start_soc = _json.loads(ep_raw).get("soc", snap["soc"])
                drop = start_soc - snap["soc"]
                if drop >= sentry_pct and state.get(session, sentry_notified_key) != "1":
                    notifications.notify(
                        session, "Sentry Mode is draining your battery",
                        f"{vehicle.name} has lost {drop:.0f}% to Sentry Mode since it "
                        "parked. Turn Sentry off if the car's somewhere safe.",
                        tag="sentry-drain",
                    )
                    state.put(session, sentry_notified_key, "1")
        elif state.get(session, ep_key) or state.get(session, sentry_notified_key) == "1":
            # Drove off, started charging, or Sentry stopped being armed —
            # switched off outright, or settled back to Idle at a recognised
            # location — end the episode so the next armed stretch is judged
            # fresh rather than inheriting a start point from before it.
            state.put(session, ep_key, "")
            state.put(session, sentry_notified_key, "")

    # Parked-intrusion alert: a door, trunk or window opening while the car
    # sits with Sentry armed and nobody aboard. Unlike Sentry's own alarm
    # state — which Tesla's API doesn't expose at all — an opening persists
    # until someone shuts it, so this poll cadence catches it reliably
    # instead of having to land inside a ~1 min alarm window.
    #
    # Deliberately entry-only. There is no accelerometer, tilt or impact
    # field on vehicle_data, so a Sentry trigger from someone touching or
    # leaning on the car cannot be seen here at all; Tesla's own app stays
    # the only alert for those. Named for what it actually detects rather
    # than borrowing "Sentry alert", which would overstate it.
    if settings.intrusion_notify:
        intrusion_key = state.scoped(state.INTRUSION_NOTIFIED_KEY, vin)
        pending_key = state.scoped(state.INTRUSION_PENDING_KEY, vin)
        # Armed by Sentry OR simply by being locked — it's the locked
        # state that makes an opening anomalous, not Sentry, and requiring
        # Sentry meant a car parked locked without it was silently
        # unwatched. Widening costs nothing: both flags are already in the
        # payload, and the trip/charge/occupant guards still keep ordinary
        # use quiet.
        #
        # user_present cannot help here: Fleet Telemetry has no equivalent
        # of vehicle_data's is_user_present, so on the streamed path it is
        # always false and cannot tell the owner's own phone key from
        # anyone else's at the moment of opening. See intrusion_confirm_sec
        # for what does — held below rather than announced immediately.
        # Locked, and only locked. Sentry alone used to arm it, and Sentry
        # stays "on" through every ordinary park — so the owner opening the
        # boot after parking (13:56, 3 October) and getting back in before
        # driving off (15:12) were both reported as break-ins. Nobody opens a
        # LOCKED car's door with a key: the key unlocks it first. An opening
        # while it still reads locked is the one that needs explaining.
        armed = (
            snap.get("locked") is True
            and not in_session
            and not snap["user_present"]
        )
        opened_doors = bool(snap.get("doors_open"))
        opened_windows = bool(snap.get("windows_open"))
        breached = armed and (opened_doors or opened_windows)
        ts = float(snap.get("ts") or 0.0)

        def _fire(opened_doors, sentry_now, locked, soc, event_ts):
            what = "A door or trunk" if opened_doors else "A window"
            notifications.notify(
                session, "Car opened while parked",
                f"{what} was opened on {vehicle.name} while it sat parked and "
                f"locked{', Sentry Mode on' if sentry_now else ''}, "
                "with no key unlocking it." + _park_spot_line(session, vehicle),
                tag="intrusion",
            )
            # Persisted as well as pushed. The alert alone left no trace
            # once dismissed, which is why the Sentry-visibility question
            # kept stalling on "when did one actually happen?" — see
            # SecurityEvent.
            session.add(SecurityEvent(
                vehicle_id=vehicle.id,
                ts=sync_mod._dt(event_ts),
                kind="door" if opened_doors else "window",
                sentry_mode=sentry_now,
                locked=locked,
                soc=soc,
            ))
            state.put(session, intrusion_key, "1")

        if settings.intrusion_confirm_sec <= 0:
            # The setting this replaces: fire on the opening itself, nothing
            # held — matches every test and deployment written before the
            # confirm window existed.
            if breached and state.get(session, intrusion_key) != "1":
                _fire(opened_doors, sentry_now, snap.get("locked"), snap.get("soc"), snap["ts"])
            elif not breached and state.get(session, intrusion_key) == "1":
                state.put(session, intrusion_key, "")
        else:
            try:
                pending = _json.loads(state.get(session, pending_key) or "null")
            except ValueError:
                pending = None

            if pending:
                if (snap.get("locked") is False and ts
                        and ts - float(pending.get("since") or ts) <= INTRUSION_UNLOCK_LAG_SEC):
                    # Unlocked within moments of the opening: the owner's key,
                    # whose unlock simply reached us after the door did —
                    # Locked and DoorState stream on separate clocks.
                    state.put(session, pending_key, "")
                    pending = None
                elif in_session:
                    # Drove off, or plugged in, before the window closed —
                    # the opening that started this was the owner's own.
                    # Quiet.
                    state.put(session, pending_key, "")
                    pending = None
                elif ts and ts - float(pending.get("since") or ts) >= settings.intrusion_confirm_sec:
                    # Nothing followed. Alert now, with the facts as they
                    # were AT the opening, not whatever is true this tick.
                    if state.get(session, intrusion_key) != "1":
                        _fire(pending.get("opened_doors"), pending.get("sentry_now"),
                             pending.get("locked"), pending.get("soc"),
                             pending.get("ts") or ts)
                    state.put(session, pending_key, "")
                    pending = None
                # Otherwise still waiting — neither resolved this tick.

            if breached and pending is None and state.get(session, intrusion_key) != "1":
                # A fresh opening. Start the clock rather than announce it.
                state.put(session, pending_key, _json.dumps({
                    "since": ts, "ts": ts, "opened_doors": opened_doors,
                    "sentry_now": sentry_now, "locked": snap.get("locked"),
                    "soc": snap.get("soc"),
                }))
            elif not breached and pending is None and state.get(session, intrusion_key) == "1":
                # Everything shut again (or the car was driven/occupied) —
                # arm the alert for the next separate opening.
                state.put(session, intrusion_key, "")


# How late the unlock may be reported after a door it opened and still count
# as the owner's. Locked and DoorState are separate fields on separate
# streaming clocks (both 10 s), so an unlock-then-open can arrive the other
# way round; a stranger inside unlocking it later is not that.
INTRUSION_UNLOCK_LAG_SEC = 30.0


def _process_vehicle(session: Session, data: dict, v_summary: dict, settings) -> tuple:
    """Do what a poll — and only a poll — can do with one car's snapshot.

    Enrich the vehicle record from the car's own config, store the snapshot,
    raise the three parked-car alerts, and check whether the stream has gone
    quiet on a car that is demonstrably awake. Returns ``(vehicle, snapshot)``.

    It does NOT log drives or charges, and no longer runs a session state
    machine to find them. The stream authors the history; this is the
    watchdog that reports when the stream has stopped.
    """
    import json as _json

    from .. import sync as sync_mod

    vin = data.get("vin") or v_summary.get("vin") or "LINKED-UNKNOWN"
    vehicle = session.query(Vehicle).filter(Vehicle.vin == vin).first()
    if vehicle is None:
        vehicle = Vehicle(vin=vin, name=data.get("display_name") or "My EV", model="Tesla")
        session.add(vehicle)
        session.flush()

    # Enrich from the car's own config (real model / trim / colour / wheels).
    cfg = data.get("vehicle_config") or {}
    car_map = {"model3": "Model 3", "modely": "Model Y",
               "models": "Model S", "modelx": "Model X"}
    real_model = (
        car_map.get((cfg.get("car_type") or "").lower().replace(" ", ""))
        or vin_mod.decode(vin).get("model")
    )
    if real_model and vehicle.model in ("Tesla", ""):
        vehicle.model = real_model
    if not vehicle.trim:
        trim_bits = [
            (cfg.get("trim_badging") or "").upper(),
            (cfg.get("exterior_color") or ""),
        ]
        vehicle.trim = " ".join(b for b in trim_bits if b)
    wheel = cfg.get("wheel_type") or ""
    if wheel and wheel.upper() not in vehicle.trim.upper():
        vehicle.trim = f"{vehicle.trim} {wheel}".strip()[:60]
    if data.get("display_name") and vehicle.name in ("My EV", "My Tesla", ""):
        vehicle.name = data["display_name"]
    # Seed usable capacity from the variant spec so the EMA starts from the
    # right pack size (an LR Model 3 is ~78 kWh, not the generic 75 default)
    # and per-drive kWh is right from the first synced drive. Only when the
    # column is still untouched — a measured value is never overwritten.
    if vehicle.battery_capacity_kwh == 75.0:
        vin_info = vin_mod.decode(vin)
        spec_cap = battery_analysis.usable_capacity_for(
            vehicle.model, vehicle.trim, vin_info.get("year"), vin_info.get("battery"))
        if spec_cap:
            vehicle.battery_capacity_kwh = spec_cap

    snap = sync_mod.snapshot_from_vehicle_data(data)
    sk = state.scoped(state.SNAPSHOT_KEY, vin)

    # The polled trip and charge state machine is GONE, not merely ignored.
    #
    # It had already stopped writing history when the stream took over, and
    # its output was discarded a few lines below this; what kept it running
    # was that four other things asked it whether a trip or charge was open.
    # All four now ask the shadow, which answers the same question about the
    # same car from records arriving every twenty seconds instead of from a
    # watchdog poll hours apart. Keeping a second machine to answer it worse
    # bought nothing and cost the whole apparatus that fed it: the snapshot
    # pair, the departure pace and parked-rate lookups, the previous-close
    # odometer probe, the fleet Wh/km average, and a one-time migration from
    # the pre-multi-car state keys that has had years to run.
    #
    # What a poll is still for is below: the three alerts, and the one check
    # that only something reaching the car can make.
    #
    # The snapshot itself is still stored. It is what the dashboard shows as
    # "last known" when the car is asleep, and what the charge throttle reads.
    if snap["soc"] > 0 and snap.get("range_km", 0) > 0:
        # The stream's view of whether this car is mid-journey, since polling
        # no longer has one of its own — see _shadow_open.
        shadow_trip, shadow_charge = _shadow_open(session, vin)
        _evaluate_alerts(session, vehicle, vin, snap,
                         shadow_trip, shadow_charge, settings)
        # Only polling can raise this: reaching the car is what proves it is
        # awake, and an awake car saying nothing is the fault the stream
        # cannot report about itself.
        _check_bridge_quiet(session, vehicle, vin, snap, settings)

    session.commit()
    state.put(session, sk, _json.dumps(snap))
    return vehicle, snap


# A reading taken in the last moments before a trip is noticed may have been
# taken while the car was already rolling, which would make it evidence of the
# departure rather than of the park. Excluded, because the whole point of
# consulting readings here is to stop departure ground being read as arrival
# ground, and a three-hour park has hundreds of readings to spare.
DEPARTURE_ROLL_SEC = 60.0


def _rested_odo_between(session: Session, vin: str,
                        prev_end_ts, next_start_ts) -> float | None:
    """The highest odometer the car was SEEN at while parked between two trips.

    A parked car's odometer cannot creep, so this is where the earlier trip
    actually came to rest. It is the same evidence /api/repair-arrivals reads
    and the same evidence recover_sleep_gap never had — which is why that one
    has been crediting arriving trips with the next departure's blind head.

    None when nothing was seen in the window, which is the ordinary case for a
    car that parks underground and sleeps. The caller then falls back to the
    behaviour it always had.
    """
    try:
        a, b = float(prev_end_ts or 0.0), float(next_start_ts or 0.0)
    except (TypeError, ValueError):
        return None
    b -= DEPARTURE_ROLL_SEC
    if not a or b <= a:
        return None
    vehicle_id = session.scalar(select(Vehicle.id).where(Vehicle.vin == vin))
    if vehicle_id is None:
        return None
    return session.scalar(
        select(func.max(BatteryReading.odo_km)).where(
            BatteryReading.vehicle_id == vehicle_id,
            BatteryReading.odo_km.is_not(None),
            BatteryReading.ts >= sync_mod._dt(a),
            BatteryReading.ts <= sync_mod._dt(b)))


def _trip_ends(trips: list) -> dict:
    """{vin: [end_ts, end_odo_km] of its newest trip} — newest meaning last in
    the store, which is the trip the ingest's late-arrival fold
    (amend_closed_trip) considers. Recomputed from the stored list, never
    patched.

    The odometer is there because the time alone was not enough to skip the
    read: for fifteen minutes after every park, every batch from a car still
    awake in the carpark fell inside the window and loaded the whole ~70 KB
    store to find that the odometer had not moved. Measured live at ~10 MB of
    egress per park. amend_closed_trip takes nothing unless the odometer went
    forwards, and that is answerable from these two numbers."""
    ends: dict = {}
    for t in trips:
        if t.get("vin") and t.get("end_ts") is not None:
            ends[t["vin"]] = [t["end_ts"], t.get("end_odo_km")]
    return ends


def _trip_end_entry(value) -> tuple:
    """(end_ts, end_odo_km) from a TELEMETRY_TRIP_ENDS_KEY entry. The older
    form stored the bare end_ts, and reads as an unknown odometer."""
    if isinstance(value, (list, tuple)):
        return (value[0] if value else None,
                value[1] if len(value) > 1 else None)
    return value, None


def _put_trips(session: Session, trips: list) -> None:
    """The one way to write TELEMETRY_TRIPS_KEY.

    Writes TELEMETRY_TRIP_ENDS_KEY beside it, which the ingest reads INSTEAD
    of the trips store on a parked batch — so a writer that skipped this
    would leave that index describing a trip that is no longer the newest,
    and a late arrival for the real newest trip would be quietly dropped.
    tests/test_app.py checks that no other code writes the trips key.
    """
    import json as _json

    state.put(session, state.TELEMETRY_TRIPS_KEY, _json.dumps(trips))
    state.put(session, state.TELEMETRY_TRIP_ENDS_KEY, _json.dumps(_trip_ends(trips)))
    state.put(session, state.TELEMETRY_TRIPS_STAMP_KEY, str(time.time_ns()))


# How often the full promotion sweep runs even when nothing in the trips store
# changed. The sweep is what repairs a Drive row that drifted from its shadow
# trip — edited, deleted, restored — and that needs no trip to have closed.
# It used to run on every sync tick and every dashboard load, reading the
# whole trips store (~60 KB) each time to find, almost always, nothing.
PROMOTE_SWEEP_EVERY_SEC = 6 * 3600.0
# And once after every start: an update may judge the last week's trips better
# (30 Dec, #3550 stood at 158 Wh/km for hours after the update meant for it).
_SWEPT_SINCE_START = False


def _promotion_sweep_due(session: Session) -> bool:
    """Whether /api/sync or a dashboard load should run the full promotion.

    Yes when the trips store changed since the last complete sweep, when the
    last attempt anywhere failed or was refused, or when PROMOTE_SWEEP_EVERY_SEC
    has passed — so drift is still repaired, within hours rather than minutes.
    """
    import json as _json

    if (not _SWEPT_SINCE_START or state.get(session, state.PROMOTE_FAIL_KEY)
            or state.get(session, state.PROMOTE_REFUSED_KEY) == "1"):
        return True
    try:
        swept = _json.loads(state.get(session, state.PROMOTE_SWEPT_KEY) or "{}") or {}
    except ValueError:
        return True
    if swept.get("stamp") != state.get(session, state.TELEMETRY_TRIPS_STAMP_KEY):
        return True
    return time.time() - float(swept.get("at") or 0.0) >= PROMOTE_SWEEP_EVERY_SEC


def _mark_swept(session: Session) -> None:
    import json as _json

    global _SWEPT_SINCE_START
    _SWEPT_SINCE_START = True

    state.put(session, state.PROMOTE_SWEPT_KEY, _json.dumps({
        "stamp": state.get(session, state.TELEMETRY_TRIPS_STAMP_KEY),
        "at": time.time()}))


def _arrival_tail_at(session: Session, trip: dict) -> float | None:
    """The arrival tail of the place a staged trip ended at (see
    _place_tail_km), or None. Never raises: a missing tail only means the
    gap is split the default way."""
    try:
        lat, lon = trip.get("end_lat"), trip.get("end_lon")
        if lat is None or lon is None:
            return None
        # Saved places only, by distance: this runs inside the ingest, and
        # _place may go to the network geocoder for anywhere unsaved.
        here = f"{float(lat):.4f}, {float(lon):.4f}"
        inside = [(d, p) for p in session.scalars(select(Place)).all()
                  for d in [haversine_km(here, f"{p.lat}, {p.lon}")]
                  if d is not None and d <= float(p.radius_km or 0.15)]
        if not inside:
            return None
        return _place_tail_km(session, min(inside, key=lambda x: x[0])[1].name)
    except Exception:   # noqa: BLE001
        return None


def _append_trip(trips: list, finished: dict,
                 session: Session | None = None, via: str = "close") -> bool:
    """Add a finished trip to the store, paying back the one before it.

    Both paths that close a trip come through here — the live one in
    telemetry_ingest and the scheduled one in _settle_shadows — because the
    correction belongs to the pair, not to either route. Wired into only the
    live path first, it never fired at all: a car that parks and sleeps has
    both its trips closed by the schedule, which is precisely the case this
    exists for.

    Returns whether the previous trip got anything back.
    """
    # Learning input, not trip data: taken off before the trip is stored, so
    # the trips store — read on every promotion — does not carry it.
    stops = finished.pop("highway_stop_pts", None)
    if stops and session is not None:
        try:
            _learn_road_stops(session, stops)
        except Exception:  # noqa: BLE001 — a lost observation, never a lost trip
            # Rolled back, not just swallowed: on Postgres a failed statement
            # aborts the transaction, and everything the batch does after this
            # would fail behind it. state.put commits per call, so nothing
            # earlier in the batch is lost by this.
            session.rollback()
    previous = next((t for t in reversed(trips)
                     if t.get("vin") == finished.get("vin")), None)
    rested = None
    if session is not None and previous is not None:
        rested = _rested_odo_between(session, finished.get("vin"),
                                     previous.get("end_ts"),
                                     finished.get("start_ts"))
    tail = None
    if session is not None and previous is not None and previous.get("end_odo_unconfirmed"):
        tail = _arrival_tail_at(session, previous)
    paid = previous is not None and sync_mod.recover_sleep_gap(
        previous, finished, rested_odo_km=rested, via=via, arrival_tail_km=tail)
    trips.append(finished)
    return bool(paid)


# How far back promotion will reach. A shadow trip older than this was
# either already carried across or belongs to the period before telemetry
# could see anything, and reaching further only risks disturbing history
# nobody asked to be disturbed.
PROMOTE_MAX_DAYS = 7
# How far back the INGEST call site looks — every telemetry batch, not every
# tick. Its whole reason to exist is a trip that closed moments ago, not
# reconciliation against drift from days back; that full-depth sweep already
# runs every ~30 minutes from /api/sync and on every dashboard load from
# summary(), both still at PROMOTE_MAX_DAYS. Scoping THIS call to a day keeps
# the self-healing intact — it fires again within half an hour, not never —
# while cutting the Vehicle/Drive re-select this function does, on every
# single batch while driving or charging, from a week of rows to about a
# day's. A trip closed while badly out of coverage still lands within the
# next /api/sync tick rather than instantly, exactly the tradeoff promotion
# already made for every trip before this call site was added to shorten it
# for the ordinary case.
PROMOTE_INGEST_RECENT_DAYS = 1


# The most rows an UNATTENDED promotion may add before it refuses to do
# anything at all. A tick that runs every minute should have at most one
# completed journey to carry across, and a wall of additions means the
# matching has stopped recognising the history — which is precisely what
# happened, 183 times, one duplicate per tick.
#
# It only binds the automatic path. A person reading a preview can add as
# many as the preview shows, because they have seen what it shows.
PROMOTE_AUTO_MAX_ADD = 3


def _warn_promote_refused(session: Session, kind: str, waiting: int,
                          limit: int, endpoint: str) -> None:
    """Say that an automatic promotion refused, once per episode.

    A refusal is the one outcome of a promotion that needs a person, and
    every automatic caller ignores what the promoter returns — so a run that
    wrote nothing looked exactly like a run with nothing to write. Worse, the
    backlog is not held for ever: anything older than PROMOTE_MAX_DAYS leaves
    the promoter's window and is then never written at all, which is silent
    data loss on a clock nobody is watching.

    Once per episode, not once per tick: the flag is cleared by the next run
    that gets through, so a backlog that clears itself says nothing and one
    that does not is reported exactly once.
    """
    if state.get(session, state.PROMOTE_REFUSED_KEY) == "1":
        return
    state.put(session, state.PROMOTE_REFUSED_KEY, "1")
    session.commit()
    notifications.notify(
        session, f"{waiting} {kind} waiting to be recorded",
        f"An unattended run will not add more than {limit} at once. Apply "
        f"them with {endpoint}?apply=true — after {PROMOTE_MAX_DAYS} days "
        f"they drop out of the window and are lost.",
        tag="promote-refused")


def _clear_promote_refused(session: Session) -> None:
    """Re-arm the refusal alert after a run that got through."""
    if state.get(session, state.PROMOTE_REFUSED_KEY) == "1":
        state.put(session, state.PROMOTE_REFUSED_KEY, "")
        _invalidate_health_checks_cache()


def _provenance(session: Session) -> dict:
    """What wrote the rows now in the history, counted by source.

    "Do I still have polled data?" had no answer anywhere. The purge removes
    DRIVES before a cutover and nothing else, so a database can be entirely
    streamed in its trips and still hold charges and battery readings that
    polling wrote — and the two paths differ in how good their figures are, so
    which is which is worth being able to see.

    Cheap enough for the health endpoint: two grouped counts over small tables.
    """
    out: dict[str, dict[str, int]] = {}
    for name, model in (("drives", Drive), ("charges", Charge)):
        rows = session.execute(
            select(model.source, func.count()).group_by(model.source)).all()
        # "" and NULL both mean polling — the column's default is empty and
        # rows written before it existed have neither. Folded into one key
        # rather than reported as two kinds of nothing.
        counts: dict[str, int] = {}
        for source, n in rows:
            counts[(source or "polled")] = counts.get(source or "polled", 0) + int(n)
        out[name] = counts
    out["readings"] = {"all": int(session.scalar(
        select(func.count()).select_from(BatteryReading)) or 0)}
    return out


def _promotion_health(session: Session) -> dict:
    """Staged-but-not-promoted trips, and the last automatic failure if any.

    ``staged`` used to count every entry in TELEMETRY_TRIPS_KEY — the ingest's
    shadow-trip cache — on the theory that it stays small or zero once
    promotion keeps up. It does not: nothing ever removes an entry from that
    list once it is promoted, since _promote_shadow_trips is idempotent BY
    DESIGN (it re-corrects a row that already exists rather than skipping it,
    which is what lets a tick run safely after every deploy). So the raw
    length is every trip ever staged, capped at TELEMETRY_TRIPS_MAX, and it
    climbs with total trip count whether promotion is healthy or completely
    broken — it cannot tell those apart, which is the one job this field has.
    Caught when it read 13 on an account with exactly 13 telemetry drives:
    the coincidence that should have looked reassuring instead looked like a
    backlog.

    _promote_shadow_trips itself already knows the true answer — a dry run
    returns the full plan, unfiltered by the cap, with each entry marked
    "add" (nothing in Drive matches yet) or "correct" (it does). Asking it
    directly is the only way to get a real count, so this now costs the same
    bounded, indexed query — PROMOTE_MAX_DAYS wide — that every real
    promotion attempt already pays. No longer a bare state read, but no
    heavier than what already runs on every /api/summary load right before
    this is fetched alongside it.
    """
    import json as _json

    try:
        staged = sum(1 for c in _promote_shadow_trips(session, apply=False)
                    if c.get("action") == "add")
    except Exception:  # noqa: BLE001 — health must never itself fail to answer
        staged = None
    err = None
    try:
        err = _json.loads(state.get(session, state.PROMOTE_FAIL_KEY) or "null")
    except ValueError:
        err = {"error": "unreadable"}
    if isinstance(err, dict) and err.get("error"):
        # Also for errors stored before _public_error existed.
        err = {**err, "error": _public_error(str(err["error"]))}
    # The cap does not promote max_per_run and leave the rest — it REFUSES THE
    # WHOLE RUN, because a cap that fires halfway through has already written
    # the duplicates it exists to prevent. So a backlog over the limit promotes
    # nothing at all, indefinitely, and this block reported that as "in flight"
    # — the one reading that says no action is needed.
    #
    # The flag was already there and already notified; this simply failed to
    # read it, which made a state the app knew about invisible where someone
    # would look for it.
    refused = state.get(session, state.PROMOTE_REFUSED_KEY) == "1"
    return {
        "staged": staged,
        "last_error": err,
        "refused": refused,
        # Said plainly, because the numbers alone do not say which way to read
        # them: staged trips with no error are in flight, staged trips WITH one
        # are stuck, and a refusal is neither — it is waiting for a person.
        "verdict": ("refused" if refused else
                    "stuck" if err and staged else
                    "failing" if err else
                    "in flight" if staged else "clear"),
        "max_per_run": PROMOTE_AUTO_MAX_ADD,
        "apply_by_hand": ("/api/telemetry/promote?apply=true" if refused else None),
    }


def _continuity_health(session: Session) -> dict[str, Any]:
    """Whether the automatic arrival repair had anything it could check.

    Scoped to the same window _repair_after_new_trips already scans after
    every new trip, so this is a read of what that job just saw rather than a
    fresh, heavier one — the cost is a bounded, recent, indexed query, the
    same one the repair itself pays.

    Exists because odometer_continuity's own fix (telling "no gap" apart
    from "no reading to check") only helps a person who thinks to call
    /api/repair-arrivals or /api/continuity by hand. Nothing did that
    automatically, so the distinction it draws was invisible unless someone
    went looking — the same shape of problem the fix itself was for, one
    layer up. A rising ``unchecked`` here, on a car with plenty of trips,
    says polling is too sparse to ever confirm an arrival, not that arrivals
    have stopped needing confirmation.
    """
    try:
        vehicle = _first_vehicle(session)
    except HTTPException:
        return {"unchecked": 0, "gaps": 0}
    try:
        since = sync_mod.now_local() - timedelta(days=ARRIVAL_REPAIR_RECENT_DAYS)
        drives = session.scalars(
            select(Drive).where(Drive.vehicle_id == vehicle.id,
                                Drive.start_time >= since)
            .order_by(Drive.start_time)
        ).all()
        readings = session.execute(
            select(BatteryReading.ts, BatteryReading.odo_km).where(
                BatteryReading.vehicle_id == vehicle.id,
                BatteryReading.ts >= since,
            ).order_by(BatteryReading.ts)
        ).all()
        out = driving_analysis.odometer_continuity(list(drives), list(readings))
    except Exception:  # noqa: BLE001 — health must never itself fail to answer
        return {"unchecked": None, "gaps": None}
    return {
        "unchecked": len(out.get("unchecked") or []),
        "gaps": len(out.get("gaps") or []),
    }


# Neither _promotion_health nor _continuity_health is the bare state read the
# rest of /api/health is — each runs a real bounded query against `drives`
# (continuity adds `battery_readings` too), the same ones a genuine promotion
# or repair attempt pays. That was fine reasoning about /api/sync, which
# already pays it every 30 minutes regardless — but /api/health is also hit
# by a keep-alive cron with no reason to touch the car or the database at
# all, on its OWN schedule (measured: every 10 minutes), which made this pair
# of queries run three times as often as the job whose progress they report,
# for no gain in freshness. Cached at roughly the /api/sync cadence: close
# enough that nothing meaningfully stale is ever shown, on a clock a
# keep-alive ping no longer controls.
_HEALTH_CHECKS_CACHE: tuple[float, dict, dict] | None = None
_HEALTH_CHECKS_TTL_SEC = 25 * 60.0


def _invalidate_health_checks_cache() -> None:
    """Drop a cached health snapshot the moment promotion's own state
    actually changes — a refusal clearing, a failure starting or stopping —
    rather than leaving it to age out. The TTL alone is fine for the ordinary
    case of nothing new to report; it is wrong the moment something real just
    happened, since that is exactly when a person or the next tick needs the
    current answer, not one that predates the change by up to
    _HEALTH_CHECKS_TTL_SEC.
    """
    global _HEALTH_CHECKS_CACHE
    _HEALTH_CHECKS_CACHE = None


def _cached_health_checks(session: Session) -> tuple[dict, dict]:
    global _HEALTH_CHECKS_CACHE
    now = time.monotonic()
    if (_HEALTH_CHECKS_CACHE is not None
            and now - _HEALTH_CHECKS_CACHE[0] < _HEALTH_CHECKS_TTL_SEC):
        return _HEALTH_CHECKS_CACHE[1], _HEALTH_CHECKS_CACHE[2]
    promotion = _promotion_health(session)
    continuity = _continuity_health(session)
    _HEALTH_CHECKS_CACHE = (now, promotion, continuity)
    return promotion, continuity


def _public_error(err) -> str:
    """An exception as one line, cut before the SQL.

    Stored promotion errors are served by /api/health, which is open without
    the passcode. A database error's text carries the statement and its
    parameters, and a failed trip insert's parameters are place names and
    coordinates — where the car starts and ends its trips. Only the first line
    (the kind of failure) is kept."""
    text = err if isinstance(err, str) else f"{type(err).__name__}: {err}"
    for cut in ("\n", "[SQL:", "[parameters:", "(Background on this error"):
        text = text.split(cut, 1)[0]
    return text.strip()[:200]


def _record_promote_result(session: Session, where: str,
                           err: BaseException | None) -> None:
    """Remember that an automatic promotion failed, or that it stopped failing.

    Both callers swallow their exception on purpose: a /api/sync tick that dies
    here loses the poll, the charges and the alerts as well, and a correction
    that cannot be made is worth less than everything else the tick does. But
    swallowing it silently meant a finished journey could sit staged and
    invisible indefinitely with nothing anywhere saying why — which on the
    dashboard is indistinguishable from not having driven.

    Written with its own session state, and never allowed to raise: this runs
    inside an except block, and a failure to record a failure must not replace
    the original one.
    """
    import json as _json

    try:
        if err is None:
            if state.get(session, state.PROMOTE_FAIL_KEY):
                state.put(session, state.PROMOTE_FAIL_KEY, "")
                session.commit()
                _invalidate_health_checks_cache()
            return
        state.put(session, state.PROMOTE_FAIL_KEY, _json.dumps({
            "at": sync_mod.now_local().isoformat(timespec="seconds"),
            "where": where,
            "error": _public_error(err),
        }))
        session.commit()
        _invalidate_health_checks_cache()
    except Exception:  # noqa: BLE001 — see the docstring
        session.rollback()


def _promote_shadow_trips(session: Session, apply: bool = False,
                          days: int = PROMOTE_MAX_DAYS,
                          max_add: int | None = None) -> list[dict]:
    """Write streamed trips into the drive history, correcting polling's.

    Telemetry earned this over ten judged trips: distance total -0.4% against
    the car with a worst trip of 0.9%, where polling ran +0.4% with a worst
    of 3.7%, and Wh/km RMS half of polling's. The dashboard, the analysis and
    the alerts all read the Drive table, so being more accurate in a JSON
    blob beside it was worth nothing to anybody.

    Polling is not switched off and its figures are not thrown away. Where a
    streamed trip covers a polled one, the polled distance and energy move to
    polled_km/polled_kwh and telemetry's replace them; where telemetry has
    nothing, polling's row stands untouched. That keeps two independent paths
    to the same car — which is the only thing that would ever notice
    telemetry had stopped, since a dead receiver looks exactly like a car
    nobody is driving.

    Idempotent by shadow_start_ts. A trip already carried across corrects the
    row it made rather than adding a second one, so this can run on every
    tick and after every deploy without multiplying the history.
    """
    import json as _json

    # First, before any early return: a queue left full by a return below
    # would ask the ingest to promote again on every batch.
    live_drives = _live_drives_flush(write=apply)

    try:
        trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        return []
    if not trips:
        # An empty staging area is definitively not a refusal, so re-arm here
        # too. This return is BEFORE the clear at the end of the function, and
        # emptying the staging area is the normal way a refused backlog
        # resolves — the purge that drops stranded trips does exactly that. So
        # the flag could outlive the condition for ever, with /api/health
        # reporting "refused" and pointing at an endpoint that has nothing to
        # do. Guarded inside _clear_promote_refused, so the ordinary path of a
        # car streaming every twenty seconds costs one state read.
        #
        # Only on a real attempt, though — ``apply`` gates it. _promotion_health
        # calls this with apply=False purely to COUNT what is pending, and a
        # health check must not be able to clear a real refusal just by being
        # read: the flag exists to survive until something actually resolves
        # the backlog, not until someone next checks on it.
        if apply:
            _clear_promote_refused(session)
        return []

    since = sync_mod.now_local() - timedelta(days=days)
    vin_to_vehicle = {
        v.vin: v.id for v in session.scalars(select(Vehicle)).all() if v.vin}
    if not vin_to_vehicle:
        return []
    drives = session.scalars(
        select(Drive).where(Drive.end_time >= _promote_rows_from(trips, since))
        .order_by(Drive.start_time)
    ).all()
    # Identity is the row's own start_time, in a DateTime column, and not a
    # timestamp in a float one.
    #
    # It was the float. shadow_start_ts holds a true epoch near 1.79e9, and
    # whether a row had already been written was decided by float equality on
    # what the database gave back. It does not come back bit-identical, so
    # every automatic run failed to recognise what the previous run had
    # written and added the same journeys again — 198 drives that never
    # happened, in fourteen ticks, in a history where a wrong row is a repair
    # job rather than a delete.
    #
    # Rounding to whole seconds was the first fix and was not enough: a
    # single-precision float at that magnitude cannot resolve seconds either,
    # only about every 128 of them. Nothing about a number that large belongs
    # in a float column when it has to be compared for equality. The start
    # time is already stored properly, is exact, and is never altered after a
    # trip closes — the recoveries change distance and energy, never the
    # boundary — so it is the identity.
    by_shadow = {(d.vehicle_id, d.start_time.replace(microsecond=0)): d
                 for d in drives
                 if (d.source or "") == "telemetry" and d.start_time}
    claimed: set[int] = set()
    changed: list[dict] = []
    kept_repaired: list[dict] = []   # outside `changed`, which pairs with `plan`
    plan: list[tuple] = []

    # Oldest first. Trips arrive in that order already, but the matching
    # below depends on it — an out-of-order trip would claim a drive from
    # under one that had a better right to it.
    trips = sorted(trips, key=lambda x: float(x.get("start_ts") or 0.0))

    for t in trips:
        try:
            start_ts = float(t["start_ts"])
            t_start, t_end = sync_mod._dt(start_ts), sync_mod._dt(t["end_ts"])
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if t_end < since:
            continue
        vehicle_id = vin_to_vehicle.get(t.get("vin"))
        if vehicle_id is None:  # noqa: SIM102 — read with the block below
            # One car, or a VIN this account has not linked. Guessing which
            # vehicle a trip belongs to is how one car's journey ends up in
            # another car's history.
            if len(vin_to_vehicle) != 1:
                continue
            vehicle_id = next(iter(vin_to_vehicle.values()))

        row = by_shadow.get((vehicle_id, t_start.replace(microsecond=0)))
        if row is not None and getattr(row, "hand_repaired", False):
            # Same start, but a hand repair has since changed the row (a split
            # keeps the first leg's start): correcting it from the stream would
            # put the whole trip back over the repair, and the second leg would
            # then count the same kilometres twice.
            claimed.add(row.id)
            kept_repaired.append({"start": t.get("start_time"),
                                  "was": {"id": row.id, "km": round(row.distance_km or 0.0, 3),
                                          "kwh": round(row.energy_used_kwh or 0.0, 3),
                                          "source": row.source},
                                  "now": {"km": t.get("distance_km"), "kwh": t.get("energy_kwh")},
                                  "action": "kept",
                                  "why": "this trip was repaired by hand; left as the repair made it"})
            continue
        if row is None:
            # A row this trip was written into whose start has since been moved
            # by a hand repair (repair-lost-departure moved one 44 minutes on
            # 27 October). Its identity is gone, so without this the trip reads
            # as new and would be added again beside it. Kept as the repair
            # left it: correcting it from the stream would undo the repair.
            repaired = min(
                (d for d in drives
                 if d.vehicle_id == vehicle_id and d.id not in claimed
                 and (d.source or "") == "telemetry" and d.start_time and d.end_time
                 and _shadow_row_match(t, d.start_time, d.end_time, d.shadow_start_ts)),
                key=lambda d: abs(float(d.shadow_start_ts or 0.0) - start_ts), default=None)
            if repaired is not None:
                claimed.add(repaired.id)
                kept_repaired.append({"start": t.get("start_time"),
                                "was": {"id": repaired.id, "km": round(repaired.distance_km or 0.0, 3),
                                        "kwh": round(repaired.energy_used_kwh or 0.0, 3),
                                        "source": repaired.source},
                                "now": {"km": t.get("distance_km"), "kwh": t.get("energy_kwh")},
                                "action": "kept",
                                "why": "this trip was repaired by hand; left as the repair made it"})
                continue
            # The polled trip covering the same ground, if there is one —
            # the one that overlaps MOST, and only if nothing else has taken
            # it. Both rules are copied from the comparison, which has been
            # matching these two sources correctly for days, and neither was
            # here first: taking the first overlap lets an early trip claim a
            # drive that belongs to a later one, and not tracking claims lets
            # two trips take the same drive. Either way the trips that follow
            # find nothing and ask to be ADDED, which in a drive history is
            # not a wrong number but a duplicate journey.
            best = None
            for d in drives:
                if (d.vehicle_id != vehicle_id or d.id in claimed
                        or getattr(d, "hand_repaired", False)
                        or d.shadow_start_ts is not None
                        or not d.start_time or not d.end_time):
                    continue
                if d.start_time <= t_end and t_start <= d.end_time:
                    overlap = min(d.end_time, t_end) - max(d.start_time, t_start)
                    if best is None or overlap > best[1]:
                        best = (d, overlap)
            row = best[0] if best else None
        if row is not None and row.id is not None:
            claimed.add(row.id)
        was = {"id": getattr(row, "id", None),
               "km": None if row is None else round(row.distance_km or 0.0, 3),
               "kwh": None if row is None else round(row.energy_used_kwh or 0.0, 3),
               "source": None if row is None else (row.source or "polled")}
        entry = {"start": t.get("start_time"), "was": was,
                 "now": {"km": t.get("distance_km"), "kwh": t.get("energy_kwh")},
                 "action": "correct" if row is not None else "add"}
        if row is None:
            # Why nothing matched, rather than leaving it to be guessed at.
            # Two rounds of reasoning about this from the code produced two
            # wrong answers while the real history sat there able to say. An
            # "add" that should have been a "correct" is a duplicate journey,
            # so the preview has to be able to show its working.
            mine = [d for d in drives if d.vehicle_id == vehicle_id]
            entry["why_no_match"] = {
                "vin": t.get("vin"),
                "vehicle_id": vehicle_id,
                "drives_in_window": len(drives),
                "drives_for_this_vehicle": len(mine),
                "already_claimed": sum(1 for d in mine if d.id in claimed),
                "already_promoted": sum(1 for d in mine
                                        if d.shadow_start_ts is not None),
                "overlapping": sum(1 for d in mine
                                   if d.start_time and d.end_time
                                   and d.start_time <= t_end
                                   and t_start <= d.end_time),
                "window": [t_start.isoformat(timespec="seconds"),
                           t_end.isoformat(timespec="seconds")],
                "nearest_drive": min(
                    ((abs((d.start_time - t_start).total_seconds()), d.id,
                      d.start_time.isoformat(timespec="seconds"),
                      d.vehicle_id)
                     for d in drives if d.start_time), default=None),
            }

        plan.append((row, t, vehicle_id, t_start, t_end))
        changed.append(entry)

    if not apply:
        return changed + kept_repaired

    # Refuse the whole run rather than write a wall of duplicates. Checked
    # after planning and before touching anything, because a cap that fires
    # halfway through has already done the damage it exists to prevent.
    adds = sum(1 for c in changed if c["action"] == "add")
    if max_add is not None and adds > max_add:
        _warn_promote_refused(session, "trips", adds, max_add,
                              "/api/telemetry/promote")
        return [{"action": "refused", "would_add": adds, "limit": max_add,
                 "why": "an unattended run does not add this many at once; "
                        "read /api/telemetry/promote and apply it by hand"}]
    _clear_promote_refused(session)

    # Zipped with `changed` because the two are built side by side and the
    # apply step is what learns whether a row actually moved.
    for (row, t, vehicle_id, t_start, t_end), entry_for_row in zip(plan, changed):
        if row is None:
            row = Drive(vehicle_id=vehicle_id, start_time=t_start,
                        end_time=t_end, start_soc=0.0, end_soc=0.0,
                        outside_temp_c=t.get("out_temp") or 20.0)
            session.add(row)
        elif row.polled_km is None and (row.source or "") != "telemetry":
            # Only on the first correction. Running again must not overwrite
            # what polling said with what telemetry said last time, which
            # would quietly turn the accuracy report into telemetry agreeing
            # with itself.
            row.polled_km = row.distance_km
            row.polled_kwh = row.energy_used_kwh
        added = row.id is None
        live_kwh = _live_energy_for(t, live_drives)
        if live_kwh is None:
            live_kwh = _trace_energy_for(t, live_drives, session)
        _apply_shadow_to_drive(row, t, live_kwh)
        top = _live_top_for(t, live_drives)
        if top is not None:
            row.top_speed_kmh = top
        _geocode_shadow_drive(session, row, t)
        if not added and not session.is_modified(row, include_collections=False):
            # Re-promoting a row that was already correct. Reported as what it
            # is, because the caller's "changed" count is otherwise the number
            # of trips CONSIDERED, and every run of this over a settled
            # fortnight announced 25 corrections having written nothing.
            #
            # Asked of the session rather than by comparing km and kwh. Those
            # two matching does not mean the row is unchanged — a trip
            # promoted before the outside-temperature averaging landed has the
            # same distance and energy and a different out_temp — and calling
            # that unchanged would be a new lie in place of the old one. The
            # unit of work already knows exactly which attributes moved.
            entry_for_row["action"] = "unchanged"
        if added:
            # Only for a trip the stream ADDED. A correction to a row polling
            # already announced would fire a second time for one journey, and
            # a home-automation consumer acting on arrive-home would act
            # twice. Webhook-only, like the polled path: a push per drive is
            # noise, an automation trigger per drive is the point.
            notifications.fire_webhook(
                "drive-complete", "Drive completed",
                f"{row.distance_km:.1f} km, {row.duration_min:.0f} min, "
                f"{row.start_soc:.0f}% → {row.end_soc:.0f}%.",
            )
    session.commit()
    for entry, (row, *_rest) in zip(changed, plan):
        if entry.get("was", {}).get("id") is None and row is not None:
            entry["id"] = row.id
    return changed + kept_repaired


# Which of the car's three counters energy_added_kwh is taken from.
#
# Settled on 11 September by a session recorded end to end, against the car's
# own figure at full precision rather than a rounded display. Polling stores
# charge_energy_added from vehicle_data, which IS what the car means by
# "Added"; it read 17.48 kWh for that session, and the car's screen showed the
# same number rounded to 17.
#
#     DCChargingEnergyIn   17.42   -0.34%   <- this one
#     ACChargingEnergyIn   18.161  +3.9%
#     EnergyRemaining rise 16.56   -5.3%
#
# So the answer is the PACK METER: the energy that reached the battery, not
# what left the wall and not the pack's own level estimate.
#
# The earlier guess here was pack_level, and it was reasoned from a three
# minute window and one display rounded to whole kWh — 19.799 billed against
# "18 added" is 90.9%, which happened to sit near a badly measured 89%. Two
# rounded figures agreeing is not a measurement. Ninety-three minutes and one
# unrounded figure are.
#
# What the other two are, now that this one is named: ACChargingEnergyIn minus
# DCChargingEnergyIn is the onboard charger's loss, 95.9% over this session —
# which is a plausible AC-DC efficiency and is what the 99.2% from eighteen
# minutes was too short to see. The pack's own level then rises 95.1% of what
# the meter put in, and that gap is the SoC estimate settling rather than
# energy going anywhere.
#
# Every promoted row still records which counter it used in
# Charge.energy_source, so rows written under the old answer stay findable.
CHARGE_ENERGY_SOURCE = "pack_meter"
# How much of a matched charge's energy the stream must have measured before
# its boundaries are believed. Below this the shadow watched a fragment, and a
# fragment's start and end are not the session's — see _promote_shadow_charges.
CHARGE_FRAGMENT_MIN_SHARE = 0.8
_CHARGE_ENERGY_FIELD = {"pack_level": "kwh_pack_level",
                        "pack_meter": "kwh_pack_meter",
                        "wall": "kwh_wall",
                        "lifetime": "kwh_lifetime"}


def _shadow_charge_kwh(c: dict, prefer: str = CHARGE_ENERGY_SOURCE):
    """The session's energy and which counter it came from.

    Falls through the counters in a fixed order when the preferred one is
    missing, because a session recorded without it is still a session and
    reporting zero would be worse than reporting the next best measurement of
    the same quantity. The source travels with the number either way.
    """
    order = [prefer] + [k for k in ("pack_level", "pack_meter", "wall", "lifetime")
                        if k != prefer]
    for name in order:
        value = c.get(_CHARGE_ENERGY_FIELD[name])
        if value is not None and float(value) > 0:
            return round(float(value), 3), name
    return None, ""


def _promote_rows_from(staged: list, since: datetime) -> datetime:
    """How far back promotion must load existing rows to see every one a
    staged session could match.

    Sessions are considered when they END after ``since``, so one can start
    before it — and the rows were loaded by START after ``since``, which left
    out the very row already written for a session straddling the window's
    edge. It then looked new: a charge, which nothing unique guards, was
    written twice; a trip hit the drives unique index and failed the whole
    promotion, on every batch, until the edge moved past it.

    Any row a session can match overlaps it, so ends after the session's
    start: loading rows that END after the earliest such start sees them all.
    """
    lo = since
    for x in staged:
        try:
            if sync_mod._dt(float(x["end_ts"])) >= since:
                lo = min(lo, sync_mod._dt(float(x["start_ts"])))
        except (KeyError, TypeError, ValueError, OSError):
            continue
    return lo


def _apply_charge_end_levels(charges: list[dict], levels: list[dict]) -> list[dict]:
    """Write each measured end % onto its charge; return the ones not found.

    A charge is matched by its own start_ts. The % replaces soc_end and the
    session's closing pair, so the stream capacity measure ends on it too —
    it is the same instant as an energy reading, which is all a pair is.
    Promotion carries soc_end onto the Charge row on its next pass.
    """
    left = []
    for lv in levels:
        hit = next((c for c in reversed(charges)
                    if c.get("start_ts") is not None
                    and abs(float(c["start_ts"]) - float(lv["start_ts"])) < 0.5), None)
        if hit is None:
            left.append(lv)
            continue
        hit["soc_end"] = round(float(lv["level"]), 2)
        hit["soc_end_via"] = "measured"
        hit["level_pair_end"] = [float(lv["level"]), float(lv["energy"])]
    return left


def _promote_shadow_charges(session: Session, apply: bool = False,
                            days: int = PROMOTE_MAX_DAYS,
                            max_add: int | None = None) -> list[dict]:
    """Write streamed charging sessions polling never recorded.

    The last thing standing between this app and a cron that only wakes the
    car. Charges are the one dashboard figure with no telemetry path — and
    they carry more than their own cost, since usable pack capacity is fitted
    from them. A 2.5-hour AC session fits entirely between four-hourly ticks,
    and a missed session today leaves no trace at all.

    Adds only. A polled charge is left exactly as it is, energy included:
    which counter matches the car's own "Added" is not settled (see
    CHARGE_ENERGY_SOURCE), and re-pricing a history that is already consistent
    on an unsettled answer would be the expensive kind of wrong — every trip
    costed from those charges moves with them. What telemetry supplies here is
    the sessions that are simply not there.

    Identity is the row's own start_time, to the second, in a DateTime column.
    Not shadow_start_ts, which is a float: an epoch near 1.79e9 does not come
    back bit-identical from Postgres, and deciding "have I written this one"
    on float equality put 198 drives that never happened into this database.
    """
    import json as _json

    try:
        charges = _json.loads(
            state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
    except ValueError:
        return []
    if not charges:
        return []

    vin_to_vehicle = {v.vin: v.id for v in session.scalars(select(Vehicle)).all() if v.vin}
    since = sync_mod.now_local() - timedelta(days=days)
    existing = session.scalars(
        select(Charge).where(Charge.end_time >= _promote_rows_from(charges, since))
        .order_by(Charge.start_time)
    ).all()
    by_shadow = {(c.vehicle_id, c.start_time.replace(microsecond=0)): c
                 for c in existing
                 if (c.source or "") == "telemetry" and c.start_time}
    claimed: set[int] = set()
    changed: list[dict] = []
    plan: list[tuple] = []
    corrections: list[tuple] = []
    settings = get_settings()

    for c in sorted(charges, key=lambda x: float(x.get("start_ts") or 0.0)):
        try:
            c_start = sync_mod._dt(float(c["start_ts"]))
            c_end = sync_mod._dt(float(c["end_ts"]))
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if c_end < since:
            continue
        vehicle_id = vin_to_vehicle.get(c.get("vin"))
        if vehicle_id is None:
            if len(vin_to_vehicle) != 1:
                continue
            vehicle_id = next(iter(vin_to_vehicle.values()))

        row = by_shadow.get((vehicle_id, c_start.replace(microsecond=0)))
        if row is None:
            # The polled session covering the same minutes, if there is one —
            # best overlap, and only if nothing else has taken it. Both rules
            # come from the trip promotion, where taking the first overlap let
            # an early session claim a charge belonging to a later one.
            best = None
            for e in existing:
                if (e.vehicle_id != vehicle_id or e.id in claimed
                        or not e.start_time or not e.end_time):
                    continue
                if e.start_time <= c_end and c_start <= e.end_time:
                    overlap = min(e.end_time, c_end) - max(e.start_time, c_start)
                    if best is None or overlap > best[1]:
                        best = (e, overlap)
            row = best[0] if best else None
        if row is not None and row.id is not None:
            claimed.add(row.id)

        kwh, energy_source = _shadow_charge_kwh(c)
        entry = {
            "start": c.get("start_time"),
            "end": c.get("end_time"),
            "kwh": kwh,
            "energy_source": energy_source,
            # Every counter, beside the one chosen. The choice is unsettled,
            # and a preview that showed only the winner would hide exactly
            # what a person needs to judge it against their own charge.
            "counters": {"pack_level": c.get("kwh_pack_level"),
                         "pack_meter": c.get("kwh_pack_meter"),
                         "wall": c.get("kwh_wall"),
                         "lifetime": c.get("kwh_lifetime")},
            "action": "add" if row is None else "already recorded",
        }
        if row is not None:
            entry["matched_charge_id"] = row.id
            entry["polled_kwh"] = round(row.energy_added_kwh or 0.0, 3)
            # A matched row keeps its energy and gets its BOUNDARIES corrected.
            #
            # Those are two different questions. Polling's energy is the car's
            # own charge_energy_added — the figure the car itself calls
            # "Added", and the thing pack_meter was settled against — so there
            # is nothing to improve. Its times are a different matter: they
            # are wherever the poll ticks happened to fall.
            #
            # Measured, 11 September. The session stopped at 13:56:05 and the
            # polled row says it ran to 14:00. The trip that set off at
            # 13:58:18 therefore started BEFORE the charge had ended as far as
            # the row was concerned, and the since-charge window — which
            # opens at exactly this timestamp — dropped it. A four-minute
            # error in a boundary made a whole journey invisible.
            # Only if the shadow actually SAW the whole session.
            #
            # A shadow that joined a charge partway through looks exactly like
            # one that watched it end to end — it opens on the first record
            # arriving while the car is charging, and nothing in its shape
            # says whether that was the plug going in or the machine being
            # deployed mid-session. Its boundaries then describe a fragment.
            #
            # The energy tells them apart, because the row's own figure is the
            # car's "Added" for the WHOLE session. Reported live, 11
            # September: charge 82's shadow measured 17.42 against a recorded
            # 17.48 — 99.7%, the same session. Charge 81's measured 2.22
            # against 18.32 — 12%, eighteen minutes of a 159-minute charge,
            # and correcting from it would have rewritten that session as
            # eighteen minutes long and thrown away 24 points of its SoC
            # range.
            #
            # Where the row has no energy to compare, there is nothing better
            # on offer and the stream's boundaries are taken.
            recorded = float(row.energy_added_kwh or 0.0)
            covers = (kwh is not None and recorded > 0
                      and kwh / recorded >= CHARGE_FRAGMENT_MIN_SHARE)
            if recorded > 0 and not covers:
                entry["action"] = "fragment"
                entry["saw_share_pct"] = round((kwh or 0.0) / recorded * 100.0, 1)
                entry["why"] = ("the stream saw only part of this session, so "
                                "its boundaries describe a fragment")
                changed.append(entry)
                continue
            fixes = {}
            if abs((row.start_time - c_start).total_seconds()) >= 1.0:
                fixes["start_time"] = c_start.replace(microsecond=0)
            if abs((row.end_time - c_end).total_seconds()) >= 1.0:
                fixes["end_time"] = c_end.replace(microsecond=0)
            # SoC travels with the boundaries for the same reason: polling
            # reads whole percent at a tick, the stream reads fractions at the
            # moment the session actually started and stopped.
            for field, key in (("start_soc", "soc_start"), ("end_soc", "soc_end")):
                value = c.get(key)
                if value is not None and abs(
                        float(getattr(row, field) or 0.0) - float(value)) >= 0.01:
                    fixes[field] = float(value)
            # A streamed row filed DC that its own figures say was AC (see
            # _stream_charge_is_dc): its type, and the price that follows
            # from it. Never a row priced from a receipt.
            if ((row.source or "") == "telemetry" and row.charge_type == "DC"
                    and c.get("fast") and not _stream_charge_is_dc(c)
                    and (row.price_source or "") != "receipt"
                    and not (getattr(row, "billed_kwh", None) or 0)):
                fixes["charge_type"] = "AC"
            if fixes:
                entry["action"] = "correct"
                entry["corrections"] = {
                    k: (v.isoformat(timespec="seconds") if hasattr(v, "isoformat")
                        else v if isinstance(v, str) else round(v, 3))
                    for k, v in fixes.items()}
                corrections.append((row, fixes, c))
        changed.append(entry)
        if row is None and kwh:
            plan.append((c, vehicle_id, c_start, c_end, kwh, energy_source))

    if not apply:
        return changed

    # Corrections first, and before the cap. The cap is about ADDING: a
    # correction is bounded by the rows that already exist and cannot invent a
    # session, so refusing one would leave a boundary wrong for the sake of a
    # limit that was never about it.
    for row, fixes, c in corrections:
        for field, value in fixes.items():
            setattr(row, field, value)
        if fixes.get("charge_type") == "AC":
            lat, lon = c.get("lat"), c.get("lon")
            where = (f"{float(lat):.4f}, {float(lon):.4f}"
                     if lat is not None and lon is not None else (row.location or ""))
            src, rate, _prof = pricing_prefs.resolve_pricing(
                session, settings, where, False, row.start_time, float(c.get("peak_kw") or 0.0))
            payable = pricing_prefs.payable_kwh(row.energy_added_kwh, "AC", settings, session=session)
            row.payable_kwh = round(payable, 3)
            row.cost = round(payable * rate, 2)
            row.price_source = src
            row.is_free = rate == 0
            if (row.charger_network or "") in ("Tesla", "CCS", "CHAdeMO", "GB"):
                row.charger_network = (pricing_prefs.place_network(session, row.location, "AC")
                                       or ("TDC" if row.charger_network == "Tesla" else ""))[:16]
            _tdc_is_free(row)
        # Duration follows the boundaries it is derived from.
        row.duration_min = round(
            (row.end_time - row.start_time).total_seconds() / 60.0, 1)
        # And say where the boundaries came from, so a row that is part polled
        # and part streamed is not silently reported as either.
        row.shadow_start_ts = float(int(float(c["start_ts"])))
    if corrections:
        session.commit()

    adds = len(plan)
    if max_add is not None and adds > max_add:
        _warn_promote_refused(session, "charging sessions", adds, max_add,
                              "/api/telemetry/promote-charges")
        return [{"action": "refused", "would_add": adds, "limit": max_add,
                 "corrected": len(corrections),
                 "why": "an unattended run does not add this many at once; "
                        "read /api/telemetry/promote-charges and apply it by hand"}]
    _clear_promote_refused(session)

    for c, vehicle_id, c_start, c_end, kwh, energy_source in plan:
        # The shadow carries lat/lon, not a formatted string — checked against
        # _charge_close rather than assumed, after writing c.get("location")
        # first and finding no such key.
        lat, lon = c.get("lat"), c.get("lon")
        raw_coords = (f"{float(lat):.4f}, {float(lon):.4f}"
                      if lat is not None and lon is not None else "")
        fast = _stream_charge_is_dc(c)
        loc_label = _place(raw_coords, session) if raw_coords else ""
        source, rate, charger_profile = pricing_prefs.resolve_pricing(
            session, settings, raw_coords or loc_label, fast, c_start,
            float(c.get("peak_kw") or 0.0))
        fast = fast or (bool(charger_profile) and float(c.get("peak_kw") or 0.0) > pricing_prefs.CONDO_DC_MIN_KW)
        row = Charge(
            vehicle_id=vehicle_id,
            start_time=c_start.replace(microsecond=0),
            end_time=c_end.replace(microsecond=0),
            duration_min=round(float(c.get("duration_min") or 0.0), 1),
            start_soc=float(c.get("soc_start") or 0.0),
            end_soc=float(c.get("soc_end") or 0.0),
            energy_added_kwh=kwh,
            charge_type="DC" if fast else "AC",
            max_power_kw=round(float(c.get("peak_kw") or 0.0), 1),
            location=loc_label,
            charger_profile=charger_profile,
            cost=round(pricing_prefs.payable_kwh(
                kwh, "DC" if fast else "AC", settings, session=session) * rate, 2),
            payable_kwh=round(pricing_prefs.payable_kwh(
                kwh, "DC" if fast else "AC", settings, session=session), 3),
            price_source=source,
            # Same rule the polled path uses: a zero rate is a free session,
            # not a paid one that happened to cost nothing. The charging
            # analytics split on this flag, so a free charge in the paid group
            # drags its average toward zero.
            is_free=rate == 0,
            # The car's own reading when the session carried one; else the
            # temperature the drive that arrived here ended at. Only with
            # neither does the column default (20 C) stand.
            **_charge_temp_kw(session, vehicle_id, c, c_start),
            source="telemetry",
            shadow_start_ts=float(int(float(c["start_ts"]))),
            energy_source=energy_source,
            charger_network=(
                (str(c.get("network") or "") in (("", "CCS") if fast else ("", "Tesla"))
                 and pricing_prefs.place_network(session, loc_label, "DC" if fast else "AC"))
                # A charger the car names Tesla, on AC, is a destination charger.
                or ("TDC" if not fast and str(c.get("network") or "") == "Tesla"
                    else str(c.get("network") or "")))[:16],
        )
        _tdc_is_free(row)
        session.add(row)
        # Usable capacity is fitted from charges, so a session that only the
        # stream saw has to feed the same EMA a polled one does — otherwise
        # cutting the cron quietly stops the pack measurement updating, and
        # capacity is the constant every kWh figure in the app is linear in.
        implied = sync_mod.implied_capacity_kwh({
            "start_soc": row.start_soc, "end_soc": row.end_soc,
            "energy_added_kwh": row.energy_added_kwh})
        if implied:
            vehicle = session.get(Vehicle, vehicle_id)
            if vehicle is not None:
                old_cap = vehicle.battery_capacity_kwh or 75.0
                vehicle.battery_capacity_kwh = round(0.8 * old_cap + 0.2 * implied, 1)
    session.commit()
    return changed


def _geocode_shadow_drive(session: Session, row, t: dict) -> None:
    """Give a streamed trip its place names, where it has none.

    Telemetry streams Location at 30 seconds, so a trip it recorded knows
    exactly where it started and stopped — but until now nothing turned those
    coordinates into names, because promotion only ever corrected rows polling
    had already named. A trip telemetry ADDS has no names at all, and the
    names are not decoration: Top Routes groups by them, the Work/Personal tag
    is a geofence match on them, and the per-place parked rates are keyed by
    the end name. A trip without them is invisible to all three.

    Fill only what is empty. A row polling already named keeps that name even
    though the coordinates here are better, because re-geocoding every
    promotion would churn a name a person may have corrected by hand, and
    would spend a lookup per trip per run to arrive back where it started.
    /api/data/relabel-drives exists for a deliberate refresh.

    Coordinates themselves are written whenever the stream has them and the
    row does not, which is the case that matters for the map link.
    """
    pairs = (("start", t.get("start_lat"), t.get("start_lon")),
             ("end", t.get("end_lat"), t.get("end_lon")))
    for end, lat, lon in pairs:
        if lat is None or lon is None:
            continue
        coords = f"{float(lat):.4f}, {float(lon):.4f}"
        if not (getattr(row, f"{end}_coords", "") or ""):
            setattr(row, f"{end}_coords", coords)
        if end == "start" and not (getattr(row, "country", "") or ""):
            # The country the trip started in, for the matrix code's prefix.
            # None (geocoder down) leaves it for the sync-tick backfill.
            row.country = _country_at(coords) or ""
        if (getattr(row, f"{end}_location", "") or ""):
            continue
        # Same resolver polling uses — geofence first, then the network
        # geocoder — so a Place named here is the identical string a polled
        # trip would have got, and the two sources group together in Top
        # Routes instead of fragmenting into near-duplicate entries.
        name, area = _place_and_area(coords, session)
        setattr(row, f"{end}_location", name or "")
        setattr(row, f"{end}_area", area or "")


def _apply_shadow_to_drive(row, t: dict, live_kwh: float | None = None) -> None:
    """Copy a streamed trip's figures onto a drive row.

    Only what telemetry actually measured. Tags, costs and every other field
    polling filled in are left alone — this is a correction to two numbers and
    the boundaries around them, not a replacement of the row. Locations are
    handled next door by _geocode_shadow_drive, which fills them only where
    they are missing, for the same reason.
    """
    row.source = "telemetry"
    # Recorded, but nothing decides identity from it — see the comment in
    # _promote_shadow_trips for what that cost. Whole seconds so it at least
    # reads sensibly to a human.
    row.shadow_start_ts = float(int(t["start_ts"]))
    # To the second, both ends, because this IS the identity now and a
    # microsecond that survives one storage engine and not another would put
    # the whole fault straight back.
    row.start_time = sync_mod._dt(t["start_ts"]).replace(microsecond=0)
    row.end_time = sync_mod._dt(t["end_ts"]).replace(microsecond=0)
    row.distance_km = float(t.get("distance_km") or 0.0)
    row.duration_min = float(t.get("duration_min") or 0.0)
    if live_kwh is not None:
        # The same drive as Live summed it from the pack's power, which is
        # what the car's trip meter does (see _live_finish).
        row.energy_used_kwh = live_kwh
        row.energy_estimated = False
    elif t.get("energy_kwh") is not None and float(t["energy_kwh"]) >= 0:
        row.energy_used_kwh = float(t["energy_kwh"])
        row.energy_estimated = False
    elif t.get("energy_kwh") is not None and row.energy_used_kwh is None:
        # Negative: a charge inside the trip ran the meter backwards (#3292
        # saved -3.015 kWh). Saved as missing, never as negative driving that
        # would take kWh off every total it is summed into.
        row.energy_used_kwh = 0.0
    # Measured on the stream, so the row can stop claiming its efficiency is
    # a speed-based estimate. idle_tracked is what the dashboard's data
    # quality badge reads, and until telemetry recorded a stop it was false
    # on every streamed trip.
    if t.get("idle_tracked"):
        row.idle_min = float(t.get("idle_min") or 0.0)
        row.idle_tracked = True
    if t.get("climate_min") is not None:
        row.climate_min = float(t["climate_min"])
    for field, key in (("start_soc", "soc_start"), ("end_soc", "soc_end"),
                       ("max_speed_kmh", "max_speed_kmh"),
                       ("avg_speed_kmh", "avg_speed_kmh"),
                       ("start_odo_km", "start_odo_km"),
                       ("end_odo_km", "end_odo_km"),
                       ("outside_temp_c", "out_temp"),
                       ("out_temp_end_c", "out_temp_end"),
                       ("start_energy_kwh", "start_energy_kwh"),
                       ("end_energy_kwh", "end_energy_kwh"),
                       ("p_wait_min", "p_wait_min"),
                       ("p_wait_kwh", "p_wait_kwh")):
        value = t.get(key)
        if value is not None:
            setattr(row, field, float(value))
    # Not a float, so it sits outside the loop above. Carried because it is
    # what explains a trip reading short against the car's own screen, and
    # re-deriving that from the odometer every time is work the stream already
    # did.
    if t.get("ended_on"):
        row.ended_on = str(t["ended_on"])[:12]
    # The speed profile and the stop count, carried across as the stream
    # measured them. Written only when present: a trip promoted from a shadow
    # that predates the accumulator has no profile, and overwriting one that
    # does with a null would lose a measurement to a re-promotion.
    if t.get("speed_bands"):
        row.speed_profile = _json_mod.dumps(t["speed_bands"])
    if t.get("stops") is not None:
        row.stop_count = int(t["stops"])
    if t.get("road_bands"):
        row.road_profile = _json_mod.dumps(t["road_bands"])
    # recover_sleep_gap's own record of what it corrected, on the shadow dict
    # only — discarded here otherwise, since nothing else ever reads t again
    # after this call. Without it, a trip recover_sleep_gap already rewrote
    # and one it never touched are the same row from here on: both just have
    # a distance_km and an end_odo_km, with no way to tell which is raw.
    if t.get("recovered_km") is not None:
        row.recovered_km = float(t["recovered_km"])
    if t.get("recovered_kwh") is not None:
        row.recovered_kwh = float(t["recovered_kwh"])
    # Which of recover_sleep_gap's three call sites actually fired, and when
    # — not used for anything, only for answering "did it fire at open or at
    # close" directly instead of inferring it from wall-clock behaviour.
    if t.get("recovered_via") is not None:
        row.recovered_via = str(t["recovered_via"])[:20]
    # The departing side of a blind carpark gap (sync._credit_departure):
    # the same field the polled departure recovery wrote, so the quality
    # badge and the continuity checks read it without knowing the source.
    if t.get("start_recovered_km") is not None:
        row.start_recovered_km = float(t["start_recovered_km"])
    if t.get("recovered_at") is not None:
        row.recovered_at = str(t["recovered_at"])[:32]


# The sweep that catches anything the prompt path missed. Daily, because it
# reads a MONTH of drives against a month of parked readings — too much to run
# on every tick, and nothing it finds at that age is urgent.
ARRIVAL_REPAIR_EVERY_SEC = 24 * 3600.0
# How far back to look when a new trip has just landed. A trip's end becomes
# measurable the moment the next one bounds it, so that is when the repair
# should happen rather than up to a day later — but only the last couple of
# days can have changed, and scanning a month to fix yesterday is most of the
# cost for none of the benefit.
ARRIVAL_REPAIR_RECENT_DAYS = 2


def _stream_charge_is_dc(c: dict) -> bool:
    """Whether a streamed charge was DC (sync.stream_charge_is_dc): what the
    car called it, unless its own meters or power say it ran through the
    onboard (AC) charger. Re-read here so records closed before that rule
    are judged by it too."""
    return sync_mod.stream_charge_is_dc(c)


CHARGE_TEMP_DRIVE_GAP_MIN = 60   # a drive ending this close before a charge arrived at it


def _arrival_temp(session: Session, vehicle_id: int, c_start: datetime) -> float | None:
    """The outside temperature of the drive that ended just before a charge
    began (its end reading, else its own), when there is one."""
    d = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle_id,
                            Drive.end_time <= c_start + timedelta(minutes=5),
                            Drive.end_time >= c_start - timedelta(minutes=CHARGE_TEMP_DRIVE_GAP_MIN))
        .order_by(Drive.end_time.desc()).limit(1)).first()
    if d is None:
        return None
    for v in (d.out_temp_end_c, d.outside_temp_c):
        # 20.0 exactly is the stand-in an absent reading was given, not a reading.
        if v is not None and abs(float(v) - 20.0) > 1e-9:
            return round(float(v), 1)
    return None


def _charge_temp_kw(session: Session, vehicle_id: int, c: dict, c_start: datetime) -> dict:
    """outside_temp_c for a streamed charge, as a keyword dict (empty when unknown)."""
    t = c.get("out_temp")
    if t is None:
        t = _arrival_temp(session, vehicle_id, c_start)
    return {} if t is None else {"outside_temp_c": round(float(t), 1)}


def _tdc_is_free(row) -> bool:
    """A Tesla Destination Charger session is free of charge (the owner's
    rule, 11 Nov 2026): cost 0 and marked free. Never a session priced from a
    receipt. Returns whether the row changed."""
    if (row.charger_network or "") != "TDC" or (row.charge_type or "AC") == "DC":
        return False
    if (row.price_source or "") == "receipt" or (row.billed_kwh or 0) > 0:
        return False
    if row.is_free and not (row.cost or 0):
        return False
    row.cost = 0.0
    row.is_free = True
    return True


def repair_tdc_free(session: Session) -> int:
    """Every saved TDC session not yet free is made so. Idempotent."""
    n = sum(1 for row in session.scalars(
        select(Charge).where(Charge.charger_network == "TDC")).all() if _tdc_is_free(row))
    if n:
        session.commit()
    return n


CHARGE_PLAN_FLOOR_PCT = 20.0     # charge before the battery falls below this
CHARGE_PLAN_WEEKS = 8            # how far back the days of the week are learned from
CHARGE_PLAN_HALF_LIFE_DAYS = 28.0  # a day four weeks ago counts half of yesterday
CHARGE_PLAN_MIN_DAYS = 1.0       # less than a day in all says little about a day
CHARGE_PLAN_FULL_DAY = 0.75      # share of a day that must be known to learn from it
CHARGE_PLAN_MAX_DAYS = 90        # as far ahead as the projection is walked


def _charge_plan(session: Session, vehicle_id: int, pct_now: float | None,
                 floor_pct: float = CHARGE_PLAN_FLOOR_PCT) -> dict | None:
    """When the car will need a charge: see _charge_forecast."""
    if pct_now is None:
        return None
    now = sync_mod.now_local()
    since = now - timedelta(weeks=CHARGE_PLAN_WEEKS)
    charges = session.scalars(
        select(Charge).where(Charge.vehicle_id == vehicle_id, Charge.start_time >= since)
        .order_by(Charge.start_time)).all()
    drives = session.execute(
        select(Drive.start_time, Drive.end_time, Drive.start_soc, Drive.end_soc)
        .where(Drive.vehicle_id == vehicle_id, Drive.start_time >= since)
        .order_by(Drive.start_time)).all()
    return _charge_forecast(charges, drives, float(pct_now), now, floor_pct)


def _hours_between(a: datetime, b: datetime):
    """(hour's start, share of an hour) for each clock hour from a to b."""
    t = a
    while t < b:
        h0 = t.replace(minute=0, second=0, microsecond=0)
        nxt = min(h0 + timedelta(hours=1), b)
        yield h0, (nxt - t).total_seconds() / 3600.0
        t = nxt


def _charge_forecast(charges: list, drives: list, pct_now: float, now: datetime,
                     floor_pct: float = CHARGE_PLAN_FLOOR_PCT) -> dict | None:
    """The battery now, run down hour by hour at what this car usually uses on
    each day of the week, to the floor.

    One rate from the newest stretches put a weekend's 30%/day on the working
    days after it (28 Dec: "charge by tomorrow" on a Monday). So each day of
    the week has its own, learned from the last CHARGE_PLAN_WEEKS weeks.

    How much was used is the car's own % between one charge and the next,
    driving and standing alike; the trips in between say on which day and at
    what hour. None without a measurable rate."""
    use: dict[datetime, float] = {}      # % fallen in each clock hour
    known: dict[datetime, float] = {}    # share of that hour accounted for

    def spread(a: datetime, b: datetime, pct: float) -> None:
        total = (b - a).total_seconds() / 3600.0
        if total <= 0:
            h0 = a.replace(minute=0, second=0, microsecond=0)
            use[h0] = use.get(h0, 0.0) + pct
            return
        for h0, part in _hours_between(a, b):
            use[h0] = use.get(h0, 0.0) + pct * part / total

    spans = []
    for a, b in zip(charges, charges[1:]):
        if None not in (a.end_time, b.start_time, a.end_soc, b.start_soc):
            spans.append((a.end_time, b.start_time, float(a.end_soc) - float(b.start_soc)))
    if charges and charges[-1].end_time is not None and charges[-1].end_soc is not None:
        spans.append((charges[-1].end_time, now, float(charges[-1].end_soc) - pct_now))
    for t0, t1, drop in spans:
        if t1 <= t0:
            continue
        trips = [(d.start_time, min(max(d.end_time or d.start_time, d.start_time), t1),
                  float(d.start_soc or 0.0) - float(d.end_soc or 0.0))
                 for d in drives if t0 <= d.start_time < t1]
        trips = [t for t in trips if t[2] > 0]
        driven = sum(t[2] for t in trips)
        if driven > drop + 3.0:
            # More driven than the battery fell: a charge in between went
            # unrecorded. What the trips used is still this car's use.
            drop = driven
        elif drop < -1.0:
            continue      # a rise with no trips to go by: nothing is known
        drop = max(drop, 0.0)
        k = drop / driven if driven > drop > 0 else 1.0
        for a, b, pct in trips:
            spread(a, b, pct * k)
        spread(t0, t1, max(0.0, drop - driven))    # standing: evenly
        for h0, part in _hours_between(t0, t1):
            known[h0] = known.get(h0, 0.0) + part
    days_known = sum(known.values()) / 24.0
    used = sum(use.values())
    if days_known < CHARGE_PLAN_MIN_DAYS or used <= 0:
        return None
    overall = used / days_known
    # Time on the charger is a known time of no use, not a gap in the day.
    for c in charges:
        if c.end_time is not None:
            for h0, part in _hours_between(c.start_time, c.end_time):
                known[h0] = min(1.0, known.get(h0, 0.0) + part)

    day_known: dict = {}
    day_use: dict = {}
    for h0, part in known.items():
        day_known[h0.date()] = day_known.get(h0.date(), 0.0) + part / 24.0
    for h0, pct in use.items():
        day_use[h0.date()] = day_use.get(h0.date(), 0.0) + pct
    # Whole days only, and never today: a day half over reads as a light one.
    learned = [(d, day_use.get(d, 0.0), 0.5 ** ((now.date() - d).days / CHARGE_PLAN_HALF_LIFE_DAYS))
               for d, share in day_known.items() if share >= CHARGE_PLAN_FULL_DAY and d < now.date()]

    def mean(rows: list, prior: float, pull: float) -> float:
        # With few days to go by, held towards the wider average. One
        # exceptional day (a trip out of town) counts for at most twice the
        # usual, or it would set that weekday for two months.
        mid = sorted(u for _, u, _ in rows)[len(rows) // 2] if rows else 0.0
        cap = 2.0 * max(mid, prior)
        return ((sum(min(u, cap) * w for _, u, w in rows) + prior * pull)
                / (sum(w for _, _, w in rows) + pull))

    week, shape = [], {}
    for weekend in (False, True):
        group = mean([r for r in learned if (r[0].weekday() >= 5) == weekend], overall, 1.0)
        for wd in (5, 6) if weekend else (0, 1, 2, 3, 4):
            week.append(mean([r for r in learned if r[0].weekday() == wd], group, 1.0))
        by_hour = [0.0] * 24
        for h0, pct in use.items():
            if (h0.weekday() >= 5) == weekend:
                by_hour[h0.hour] += pct
        total = sum(by_hour)
        shape[weekend] = [x / total for x in by_hour] if total > 0 else [1 / 24.0] * 24
    average = sum(week) / 7.0
    if average <= 0:
        return None

    left_pct, by = pct_now - floor_pct, now
    end = now + timedelta(days=CHARGE_PLAN_MAX_DAYS)
    for h0, part in _hours_between(now, end) if left_pct > 0 else ():
        step = week[h0.weekday()] * shape[h0.weekday() >= 5][h0.hour] * part
        if step >= left_pct:
            by += timedelta(hours=part * left_pct / step)
            left_pct = 0.0
            break
        left_pct -= step
        by += timedelta(hours=part)
    if left_pct > 0:
        by = now + timedelta(days=max(CHARGE_PLAN_MAX_DAYS, (pct_now - floor_pct) / average))
    return {
        "pct_now": round(pct_now, 1),
        "floor_pct": floor_pct,
        "pct_per_day": round(average, 1),
        # What each day usually uses, Monday first.
        "week_pct": [round(x, 1) for x in week],
        "days_left": round((by - now).total_seconds() / 86400.0, 1),
        "by": by.isoformat(timespec="minutes"),
        # Over how many whole days of the car's own use it was learned.
        "basis_days": len(learned),
    }


# Photos of where the car was parked (ParkPhoto). The newest this many per car
# are kept. A photo is held to PARK_PHOTO_MAX_BYTES: the phone shrinks it to
# about 1600 px and 150 KB before sending.
PARK_PHOTO_KEEP = 30
PARK_PHOTO_MAX_BYTES = 2_500_000
# The car counts as carried off its photo's spot when it is this far away
# with its odometer standing still (parked-car GPS wanders in a basement, so
# not less); once the odometer has gone on this far it was driven, and the
# photo no longer marks where it is.
PARK_MOVED_KM = 0.3
# A photo sent this long after it was taken was kept on the phone for want
# of signal: its time and place are the phone's, not the car's now.
PARK_PHOTO_LATE_SEC = 120
PARK_MOVED_ODO_KM = 0.2


def _car_live(vehicle: Vehicle) -> tuple[str, float | None, float | None]:
    """Where the car says it is now ("lat, lon" or ""), its odometer in km and
    its battery %, from the live stream's memory."""
    with _LIVE_LOCK:
        car = dict(_LIVE_MEM.get(vehicle.vin or "") or {})
    loc, coords = car.get("Location"), ""
    if isinstance(loc, dict):
        try:
            coords = f"{float(loc['latitude']):.5f}, {float(loc['longitude']):.5f}"
        except (KeyError, TypeError, ValueError):
            coords = ""
    odo = car.get("Odometer")
    try:
        odo_km = float(odo) * sync_mod.MILES_TO_KM if odo is not None else None
    except (TypeError, ValueError):
        odo_km = None
    lvl = car.get("BatteryLevel", car.get("Soc"))
    soc = float(lvl) if isinstance(lvl, (int, float)) else None
    return coords, odo_km, soc


def _park_photo_meta(p: ParkPhoto) -> dict:
    return {"id": p.id, "ts": p.ts.isoformat(timespec="seconds"), "drive_id": p.drive_id,
            "coords": p.coords, "coords_from": p.coords_from, "place": p.place,
            "odo_km": round(p.odo_km, 1) if p.odo_km is not None else None,
            "soc": round(p.soc, 1) if p.soc is not None else None,
            # The time in the address: an id SQLite frees can come back for a
            # new photo, and the image is cached for good.
            "note": p.note, "size": p.size,
            "url": f"/api/park-photo/{p.id}.jpg?t={int(p.ts.timestamp())}"}


# A photo belongs to the trip that started last before it, if that trip
# ended no longer than this before the photo (or after it: taken in P before
# the trip closed).
PARK_PHOTO_TRIP_GAP = timedelta(minutes=30)


def _photo_trip(session: Session, vehicle_id: int, ts) -> int | None:
    """The trip a spot photo was taken at the end of: the last one started
    before the photo, ended within PARK_PHOTO_TRIP_GAP before it (or after
    it). By time, not odometer: with the car's signal weak the odometer the
    photo carries can be minutes old (21 Nov: 34,600.6 km against the trip's
    34,603), and the trip still under way at the photo is not saved yet, so
    the last SAVED one (#3384, ended 17:11) is not the photo's (18:26)."""
    d = session.scalars(select(Drive).where(
        Drive.vehicle_id == vehicle_id, Drive.start_time <= ts)
        .order_by(Drive.start_time.desc()).limit(1)).first()
    if d is None or d.end_time is None or d.end_time < ts - PARK_PHOTO_TRIP_GAP:
        return None
    return d.id


def _link_park_photos(session: Session, vehicle: Vehicle) -> int:
    """Link each recent spot photo to its trip (_photo_trip), and put right a
    link made before its trip was saved. A photo taken in P comes before its
    trip closes, so it is linked once the trip is saved."""
    try:
        rows = session.scalars(select(ParkPhoto).where(
            ParkPhoto.vehicle_id == vehicle.id,
            ParkPhoto.ts >= sync_mod.now_local() - timedelta(days=3))).all()
        n = 0
        for p in rows:
            want = _photo_trip(session, vehicle.id, p.ts)
            if want is not None and want != p.drive_id:
                p.drive_id = want
                n += 1
            elif want is None and p.drive_id is not None:
                # Linked by the old odometer rule to a trip that ended long
                # before the photo: unlinked until its own trip is saved.
                d = session.get(Drive, p.drive_id)
                if d is None or d.end_time is None or d.end_time < p.ts - PARK_PHOTO_TRIP_GAP:
                    p.drive_id = None
                    n += 1
        if n:
            session.commit()
        return n
    except Exception:  # noqa: BLE001 - a link, never a failed summary
        session.rollback()
        return 0


def _park_spot(session: Session, vehicle: Vehicle) -> dict | None:
    """The photo of where the car is parked now: the newest one, as long as
    no trip has started since it was taken. With whether the car has since
    moved from that spot without a trip (its place, or its odometer)."""
    # Newest by time, then by id: two photos in the same second (a tap and
    # Auto Spot) must not come back in either order.
    p = session.scalars(select(ParkPhoto).where(ParkPhoto.vehicle_id == vehicle.id)
                        .order_by(ParkPhoto.ts.desc(), ParkPhoto.id.desc()).limit(1)).first()
    if p is None:
        return None
    later = session.scalars(select(Drive.id).where(
        Drive.vehicle_id == vehicle.id, Drive.start_time > p.ts).limit(1)).first()
    if later is not None:
        return None
    coords, odo_km, _ = _car_live(vehicle)
    # Driven on since (the trip may not be saved yet): the photo is no
    # longer where the car is.
    if odo_km is not None and p.odo_km is not None and odo_km - p.odo_km > PARK_MOVED_ODO_KM:
        return None
    out = _park_photo_meta(p)
    away = haversine_km(p.coords, coords) if (p.coords and coords) else None
    out["away_km"] = round(away, 2) if away is not None else None
    # Its place has changed with the odometer standing still: carried off
    # (towed, or on a car carrier), or the car's GPS badly off.
    out["moved"] = bool(away is not None and away > PARK_MOVED_KM)
    return out


def _park_spot_line(session: Session, vehicle: Vehicle | None) -> str:
    """A line for a parked-car alert: that a photo of the spot is in the app."""
    if vehicle is None:
        return ""
    try:
        spot = _park_spot(session, vehicle)
    except Exception:  # noqa: BLE001 - an alert is never held back by this
        return ""
    if not spot:
        return ""
    at = datetime.fromisoformat(spot["ts"])
    return (f"\nSpot photo from {at:%H:%M}" + (f" at {spot['place']}" if spot["place"] else "")
            + " is in the app (Where I parked).")


def _read_photo(file: UploadFile) -> tuple[bytes, str]:
    data = file.file.read(PARK_PHOTO_MAX_BYTES + 1)
    if len(data) > PARK_PHOTO_MAX_BYTES:
        raise HTTPException(413, "Photo too large.")
    if data[:3] == b"\xff\xd8\xff":
        return data, "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data, "image/png"
    if data[8:12] == b"WEBP":
        return data, "image/webp"
    raise HTTPException(415, "Not a JPEG, PNG or WebP photo.")


def _car_photo_url(vehicle_id: int, at: int) -> str:
    return f"/api/car-photo/{vehicle_id}.jpg?v={at}"


def _car_by_vin(session: Session, vin: str) -> Vehicle:
    if not vin:
        return _first_vehicle(session)
    v = session.scalars(select(Vehicle).where(Vehicle.vin == vin)).first()
    if v is None:
        raise HTTPException(404, "No such car.")
    return v


CAR_CROP = Query("", pattern=r"^([01](\.\d{1,5})?,[01](\.\d{1,5})?,\d{1,2}(\.\d{1,4})?)?$")


@router.post("/car-photo")
def car_photo_set(file: UploadFile = File(...), vin: str = Query("", max_length=32), crop: str = CAR_CROP,
                  session: Session = Depends(get_session)):
    """The owner's own photo of a car, for its card on the first page."""
    data, mime = _read_photo(file)
    car = _car_by_vin(session, vin)
    at = int(time.time())
    p = session.get(CarPhoto, car.id)
    if p is None:
        session.add(CarPhoto(vehicle_id=car.id, at=at, mime=mime, crop=crop, data=data))
    else:
        at = max(at, p.at + 1)
        p.at, p.mime, p.crop, p.data = at, mime, crop, data
    session.commit()
    return {"photo": _car_photo_url(car.id, at)}


@router.post("/car-photo/crop")
def car_photo_crop(vin: str = Query("", max_length=32), crop: str = CAR_CROP,
                   session: Session = Depends(get_session)):
    """Show another part of the photo already kept."""
    p = session.get(CarPhoto, _car_by_vin(session, vin).id)
    if p is None:
        raise HTTPException(404, "No photo of this car yet.")
    p.crop = crop
    session.commit()
    return {"photo": _car_photo_url(p.vehicle_id, p.at)}


@router.delete("/car-photo")
def car_photo_delete(vin: str = Query("", max_length=32), session: Session = Depends(get_session)):
    p = session.get(CarPhoto, _car_by_vin(session, vin).id)
    if p is not None:
        session.delete(p)
        session.commit()
    return {"photo": None}


@router.get("/car-photo/{vehicle_id}.jpg")
def car_photo_image(vehicle_id: int, session: Session = Depends(get_session)):
    p = session.get(CarPhoto, vehicle_id)
    if p is None:
        raise HTTPException(404, "No such photo.")
    return Response(content=p.data, media_type=p.mime,
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.post("/park-photo")
def park_photo_add(
    file: UploadFile = File(...),
    lat: float | None = Query(None, ge=-90, le=90, allow_inf_nan=False),
    lon: float | None = Query(None, ge=-180, le=180, allow_inf_nan=False),
    note: str = Query("", max_length=120),
    taken: float | None = Query(None, gt=0, allow_inf_nan=False),
    odo: float | None = Query(None, ge=0, allow_inf_nan=False),
    kept: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Save a photo of where the car is parked. The place is the car's own
    location when the live stream has one; else the phone's (lat, lon); else
    where the last trip ended.

    A plain def, as every route here that touches the database: FastAPI runs
    it on the thread pool, so the session and _LIVE_LOCK never hold up the
    event loop the live stream runs on."""
    data, mime = _read_photo(file)
    vehicle = _first_vehicle(session)
    # Taken a while ago and kept on the phone (no signal underground): where
    # the car is now may not be where the photo was taken, so the phone's
    # record of it decides, with its own time and odometer.
    late = taken is not None and (kept or time.time() - taken > PARK_PHOTO_LATE_SEC)
    when = sync_mod._dt(min(float(taken), time.time())) if late else sync_mod.now_local()
    coords, odo_km, soc = ("", odo, None) if late else _car_live(vehicle)
    src = "car" if coords else ""
    if not coords and lat is not None and lon is not None:
        coords, src = f"{lat:.5f}, {lon:.5f}", "car-last" if late else "phone"
    q_last = select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.end_time.is_not(None))
    if late:
        q_last = q_last.where(Drive.start_time <= when.replace(tzinfo=None))
    last = session.scalars(q_last.order_by(Drive.start_time.desc()).limit(1)).first()
    if not coords and last is not None and last.end_coords:
        coords, src = last.end_coords, "trip"
    if odo_km is None and last is not None:
        odo_km = last.end_odo_km
    # The trip that brought the car here, by time (see _photo_trip); none yet
    # while that trip is still under way, linked once it is saved.
    drive_id = _photo_trip(session, vehicle.id, when.replace(tzinfo=None))
    place = ""
    if coords:
        try:
            name, area = _place_and_area(coords, session)
            place = name or area or ""
            if place.replace(" ", "") == coords.replace(" ", "") or place[:1].isdigit():
                place = ""   # only the coordinates again: no name for it
        except Exception:  # noqa: BLE001 - a place name is a nicety
            place = ""
    # Sent again because the answer was lost on a weak signal: the same photo,
    # told by its bytes and time, is not saved twice.
    if taken is not None:
        at = sync_mod._dt(min(float(taken), time.time())).replace(tzinfo=None)
        near = timedelta(seconds=PARK_PHOTO_LATE_SEC + 10)
        for had in session.scalars(select(ParkPhoto).where(
                ParkPhoto.vehicle_id == vehicle.id, ParkPhoto.size == len(data),
                ParkPhoto.ts >= at - near, ParkPhoto.ts <= at + near)):
            if had.data == data:
                return {"saved": _park_photo_meta(had), "removed": 0}
    p = ParkPhoto(vehicle_id=vehicle.id, ts=when.replace(tzinfo=None),
                  drive_id=drive_id, coords=coords, coords_from=src, place=place[:160],
                  odo_km=odo_km, soc=soc, note=note.strip()[:120], mime=mime,
                  size=len(data), data=data)
    session.add(p)
    session.flush()
    old = session.scalars(select(ParkPhoto.id).where(ParkPhoto.vehicle_id == vehicle.id)
                          .order_by(ParkPhoto.ts.desc(), ParkPhoto.id.desc())
                          .offset(PARK_PHOTO_KEEP)).all()
    if old:
        session.execute(ParkPhoto.__table__.delete().where(ParkPhoto.id.in_(old)))
    session.commit()
    return {"saved": _park_photo_meta(p), "removed": len(old)}


@router.get("/park-photos")
def park_photos(session: Session = Depends(get_session)):
    """The saved spot photos, newest first (without the images)."""
    vehicle = _first_vehicle(session)
    rows = session.scalars(select(ParkPhoto).where(ParkPhoto.vehicle_id == vehicle.id)
                           .order_by(ParkPhoto.ts.desc(), ParkPhoto.id.desc())).all()
    return {"keep": PARK_PHOTO_KEEP, "photos": [_park_photo_meta(p) for p in rows],
            "current": _park_spot(session, vehicle)}


# Where the car is usually left: trip ends of the last SPOT_PARKS_DAYS,
# grouped to about 100 m, at least SPOT_PARKS_MIN visits. Auto Spot keeps
# them on the phone with the saved places: the car going quiet near one is
# arriving at its car park (8 Dec: no photo arriving with no signal, with
# no saved place there).
SPOT_PARKS_DAYS, SPOT_PARKS_MIN, SPOT_PARKS_MAX = 90, 2, 30


@router.get("/spot-places")
def spot_places(session: Session = Depends(get_session)):
    """Saved places and the car's usual parking spots, for Auto Spot."""
    out = [{"name": p.name, "lat": p.lat, "lon": p.lon, "r": p.radius_km}
           for p in session.scalars(select(Place)).all() if p.lat is not None and p.lon is not None]
    try:
        vehicle = _first_vehicle(session)
        since = sync_mod.now_local() - timedelta(days=SPOT_PARKS_DAYS)
        rows = session.execute(select(Drive.end_coords, Drive.end_location)
                               .where(Drive.vehicle_id == vehicle.id, Drive.start_time >= since)).all()
    except Exception:   # noqa: BLE001 - the saved places alone still serve
        rows = []
    groups: dict[tuple, list] = {}
    for coords, name in rows:
        try:
            la, lo = (float(x) for x in str(coords or "").split(","))
        except ValueError:
            continue
        if not (math.isfinite(la) and math.isfinite(lo)) or (la == 0.0 and lo == 0.0):
            continue
        g = groups.setdefault((round(la, 3), round(lo, 3)), [0, 0.0, 0.0, name])
        g[0] += 1
        g[1] += la
        g[2] += lo
    best = sorted((g for g in groups.values() if g[0] >= SPOT_PARKS_MIN), key=lambda g: -g[0])
    out += [{"name": g[3] or "a usual spot", "lat": round(g[1] / g[0], 5), "lon": round(g[2] / g[0], 5),
             "r": 0.0, "n": g[0]} for g in best[:SPOT_PARKS_MAX]]
    return out


@router.get("/park-photo/{photo_id}.jpg")
def park_photo_image(photo_id: int, session: Session = Depends(get_session)):
    p = session.get(ParkPhoto, photo_id)
    if p is None:
        raise HTTPException(404, "No such photo.")
    return Response(content=p.data, media_type=p.mime or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.delete("/park-photo/{photo_id}")
def park_photo_delete(photo_id: int, session: Session = Depends(get_session)):
    p = session.get(ParkPhoto, photo_id)
    if p is None:
        raise HTTPException(404, "No such photo.")
    session.delete(p)
    session.commit()
    return {"deleted": photo_id}


def repair_streamed_charges(session: Session) -> int:
    """Run the streamed-charge pass once at start, so a correction to how a
    saved charge is read (its type, its boundaries) reaches the rows already
    saved without waiting for the next charge to finish. Adds are held to the
    same limit as the automatic pass."""
    try:
        return sum(1 for c in _promote_shadow_charges(
            session, apply=True, max_add=PROMOTE_AUTO_MAX_ADD)
            if c.get("action") == "correct")
    except Exception:  # noqa: BLE001 - a repair, never a failed start
        session.rollback()
        return 0


def repair_charge_temps(session: Session) -> int:
    """Streamed charges saved before the reading was recorded carry the
    column default (20 C). Each takes its arrival drive's temperature where
    one exists. Idempotent: a repaired row no longer reads exactly 20."""
    n = 0
    for row in session.scalars(select(Charge).where(
            Charge.source == "telemetry", Charge.outside_temp_c == 20.0)).all():
        t = _arrival_temp(session, row.vehicle_id, row.start_time)
        if t is not None:
            row.outside_temp_c = t
            n += 1
    if n:
        session.commit()
    return n


TRIP_END_SAME_ODO_KM = 0.3     # the car has not moved between these readings
TRIP_END_MOVE_KM = 0.3         # an end this far from where the car was next seen is wrong
TRIP_END_DAYS = 14
_TRIP_ENDS_AT = 0.0


def repair_trip_ends(session: Session) -> int:
    """Put a streamed trip's end where the car was next seen standing.

    The car's place in the stream can be minutes old (it stops sending it
    while nothing changes, or the signal drops), and a trip's end read from
    it was put back near the start: trip #3371 (18 Nov 2026) drove 9 km to
    work and was saved as Home -> Home. Where the car is next seen at the
    same odometer (the next trip's start, or, for the latest trip, the car's
    own place now while parked) is where the trip ended. Only the place
    changes; distance, energy and times are the trip's own. Returns the
    number of trips moved; never raises."""
    try:
        since = sync_mod.now_local() - timedelta(days=TRIP_END_DAYS)
        rows = session.scalars(select(Drive).where(
            Drive.start_time >= since, Drive.end_odo_km.is_not(None))
            .order_by(Drive.vehicle_id, Drive.start_time)).all()
        vins = {v.id: v.vin for v in session.scalars(select(Vehicle)).all()}
        n = 0
        for i, d in enumerate(rows):
            if (d.source or "") != "telemetry":
                continue
            nxt = rows[i + 1] if i + 1 < len(rows) and rows[i + 1].vehicle_id == d.vehicle_id else None
            seen = None
            if nxt is not None:
                if (nxt.start_odo_km is not None and nxt.start_coords
                        and abs(float(nxt.start_odo_km) - float(d.end_odo_km)) <= TRIP_END_SAME_ODO_KM):
                    seen = nxt.start_coords
            else:
                with _LIVE_LOCK:
                    car = dict(_LIVE_MEM.get(vins.get(d.vehicle_id) or "") or {})
                loc, odo = car.get("Location"), car.get("Odometer")
                loc_t = float((car.get("_kt") or {}).get("Location") or 0.0)
                end_t = d.end_time.replace(tzinfo=sync_mod.MYT).timestamp() if d.end_time else 0.0
                if (isinstance(loc, dict) and odo is not None and loc_t > end_t
                        and abs(float(odo) * sync_mod.MILES_TO_KM - float(d.end_odo_km)) <= TRIP_END_SAME_ODO_KM):
                    try:
                        seen = f"{float(loc['latitude']):.4f}, {float(loc['longitude']):.4f}"
                    except (KeyError, TypeError, ValueError):
                        seen = None
            if not seen:
                continue
            if d.end_coords and (haversine_km(d.end_coords, seen) or 0.0) <= TRIP_END_MOVE_KM:
                continue
            d.end_coords = seen
            name, area = _place_and_area(seen, session)
            d.end_location, d.end_area = name or "", area or ""
            n += 1
        if n:
            session.commit()
        return n
    except Exception:  # noqa: BLE001 - a repair, never a failed caller
        session.rollback()
        return 0


def _repair_after_new_trips(session: Session, changed: list) -> int:
    """Reclaim a lost arrival tail as soon as the next trip bounds it.

    A trip whose stream died before the car finished parking is short by the
    metres it covered unseen, and nothing in the ingest can fix that after
    SHADOW_TAIL_SEC. What CAN is the parked readings between it and whatever
    came next — and the moment those become safe to attribute is the moment a
    following trip exists to bound them, which is now.

    Only when a trip was actually added. A promotion that corrected nothing
    has not changed which ground belongs to whom, so there is nothing new to
    find and this costs a list comprehension.
    """
    if not any(c.get("action") == "add" for c in (changed or [])):
        return 0
    repair_trip_ends(session)
    try:
        out = repair_arrivals(days=ARRIVAL_REPAIR_RECENT_DAYS, apply=True,
                              session=session)
        return int(round(float(out.get("reclaimed_km") or 0.0) * 1000))
    except Exception:  # noqa: BLE001 — never let this break the caller
        session.rollback()
        return 0


def _auto_repair_arrivals(session: Session) -> int:
    """Run the arrival repair at most once a day. Returns km reclaimed.

    Swallowed entirely, like every other unattended write on this path: a
    repair that cannot be made costs a tenth of a kilometre on one trip, and a
    sync that dies here costs the whole tick.
    """
    now_ts = time.time()
    try:
        last = float(state.get(session, state.ARRIVAL_REPAIR_AT_KEY) or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    if last and now_ts - last < ARRIVAL_REPAIR_EVERY_SEC:
        return 0
    try:
        # Stamped BEFORE the work, not after. If the repair itself raises every
        # time, a marker written only on success would retry the same failing
        # month-long scan on every tick for ever; written first, a fault costs
        # one day's repair rather than every tick's budget.
        state.put(session, state.ARRIVAL_REPAIR_AT_KEY, str(now_ts))
        session.commit()
        out = repair_arrivals(days=30, apply=True, session=session)
        reclaimed = int(round(float(out.get("reclaimed_km") or 0.0) * 1000))
        # The other direction. A blind credit sync.recover_sleep_gap gave one
        # trip on the day it was promoted has had, by now, a real chance for a
        # parked reading to confirm or contradict it — this is where a
        # contradicted one gets given back, on the same daily cadence rather
        # than immediately, because the evidence to catch it did not exist any
        # sooner than this.
        overcredit_out = repair_overcredit(days=30, apply=True, session=session)
        reclaimed -= int(round(
            sum(c.get("reverse_km") or 0.0 for c in overcredit_out.get("corrections", []))
            * 1000))
        return reclaimed
    except Exception:  # noqa: BLE001 — never let this break the sync
        session.rollback()
        return 0


ALERTS_CHECK_HOUR = 9        # local time: a phone buzzing at 3 am helps nobody


def _auto_check_alerts(session: Session) -> bool:
    """Run the trend alerts once a day, from 9 in the morning. True when run.

    Only on a one-server install, where nothing else calls /api/alerts/check;
    elsewhere a cron does. Never lets a fault here cost the sync.
    """
    from .. import one_server

    if not one_server.enabled():
        return False
    now = sync_mod.now_local()
    today = now.date().isoformat()
    try:
        if now.hour < ALERTS_CHECK_HOUR or state.get(session, state.ALERTS_CHECK_DAY_KEY) == today:
            return False
        # Stamped first, as the arrival repair is: a fault costs one day.
        state.put(session, state.ALERTS_CHECK_DAY_KEY, today)
        session.commit()
        alerts_check(days=30, session=session)
        session.commit()
        return True
    except Exception:  # noqa: BLE001 — never let this break the sync
        session.rollback()
        return False


def _tell_tools_waiting(session: Session) -> bool:
    """One message for each update that waits for a tap on Update now (the
    server's own tools, or a new list of what the car sends), 9 am to 9 pm."""
    from .. import one_server

    try:
        if not ALERTS_CHECK_HOUR <= sync_mod.now_local().hour < 21:
            return False
        which = one_server.tap_wanted(session)
        if not which:
            return False
        state.put(session, state.TOOLS_TOLD_KEY, which)
        session.commit()
        notifications.notify(session, "Your server has an update waiting",
                             "Open EV Analyzer while parked and tap Update now. Trips and Live carry on meanwhile.",
                             tag="server-update")
        session.commit()
        return True
    except Exception:  # noqa: BLE001 — never let this break the sync
        session.rollback()
        return False


def _settle_shadows(session: Session) -> int:
    # Bounded, and skipped rather than waited out. Settling is retried on every
    # sync tick and dashboard load, so missing one costs nothing — whereas a
    # caller that ever reached here holding an uncommitted row the ingest then
    # wanted would otherwise wait on this lock while the ingest waited on the
    # database, for ever.
    if not _SHADOW_LOCK.acquire(timeout=SHADOW_LOCK_WAIT_SEC):
        return 0
    try:
        return _settle_shadows_locked(session)
    finally:
        _SHADOW_LOCK.release()


def _settle_shadows_locked(session: Session) -> int:
    """Close any shadow trip whose stream went quiet. Returns how many.

    The shadow machine is driven by arriving records, so a car that parks and
    goes to sleep leaves its last trip open indefinitely — and the whole point
    of telemetry is that it sees the journey the moment it happens, not the
    next time the car wakes up. Runs on the sync tick, and again whenever the
    comparison is read, so the trip is there when it is looked for.
    """
    import json as _json

    stored_shadows = state.get(session, state.TELEMETRY_SHADOW_KEY)
    try:
        shadows = _json.loads(stored_shadows or "{}") or {}
    except ValueError:
        return 0
    if not shadows:
        return 0
    # A true epoch, because that is what the record timestamps are: they come
    # from _telemetry_ts, which parses an ISO string carrying its own offset.
    #
    # now_local() is naive MYT wall-clock, and .timestamp() on a naive value
    # reads it in the SERVER's timezone — UTC on the deployed host. That made
    # "now" eight hours after every record, so this saw 28,800 seconds of
    # silence on every call and closed whatever trip was open. Running each
    # time the sync cron ticked, it chopped a single evening's driving into
    # eleven fragments, most of them exactly one minute long.
    now_ts = time.time()
    finished = []
    for vin, shadow in shadows.items():
        done = sync_mod.settle_shadow(shadow, now_ts)
        if done:
            done["vin"] = vin
            finished.append(done)

    # The same hole, for charges. A car that finishes charging and goes to
    # sleep sends nothing more, so the session would stay open until the next
    # plug-in and read as one enormous charge spanning both.
    try:
        charge_shadows = _json.loads(
            state.get(session, state.TELEMETRY_CHARGE_SHADOW_KEY) or "{}") or {}
    except ValueError:
        charge_shadows = {}
    settled_charges = []
    for vin, shadow in charge_shadows.items():
        done = sync_mod.settle_charge(shadow, now_ts)
        if done:
            done["vin"] = vin
            settled_charges.append(done)
    if settled_charges:
        try:
            charges = _json.loads(
                state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
        except ValueError:
            charges = []
        charges.extend(settled_charges)
        state.put(session, state.TELEMETRY_CHARGES_KEY,
                  _json.dumps(charges[-TELEMETRY_TRIPS_MAX:]))
        state.put(session, state.TELEMETRY_CHARGE_SHADOW_KEY,
                  _json.dumps(charge_shadows))
        session.commit()

    if not finished:
        # settle_shadow mutates whether or not it hands back a trip: it pops
        # the open trip, clears still_since, records how the ending was
        # decided. When _shadow_close then refuses the result — under
        # TRIP_MIN_KM, no duration, no odometer to start from — this used to
        # return without writing, discarding the mutation and doing the whole
        # thing again on the next tick, for ever.
        #
        # Not corruption: the next real drive closes the stale trip on the
        # gap rule and opens its own. Just a trip that can never close being
        # closed once a minute, and a shadow store that disagrees with the
        # process that just edited it.
        changed = _json.dumps(shadows)
        if changed != (stored_shadows or ""):
            state.put(session, state.TELEMETRY_SHADOW_KEY, changed)
            session.commit()
        return 0
    try:
        trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        trips = []
    for done in finished:
        _append_trip(trips, done, session=session, via="close-settled")
    _put_trips(session, trips[-TELEMETRY_TRIPS_MAX:])
    state.put(session, state.TELEMETRY_SHADOW_KEY, _json.dumps(shadows))
    session.commit()
    return len(finished)


@router.get("/sync")  # GET so external cron/uptime services can trigger it
@router.post("/sync")
def sync_now(wake: bool = Query(False), session: Session = Depends(get_session)):
    """Snapshot the linked car and log what happened since the last snapshot.

    ``wake=1`` (the manual Sync button) nudges a sleeping car online first.
    The cron never wakes the car, so it can't drain the battery overnight.
    """
    # The road network, if start-up could not fetch it (Overpass down, say).
    # A no-op once loaded, and rate-limited inside to one attempt per six
    # hours, in a background thread — the tick never waits on it.
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        roads.ensure_loaded()
        # A few drives' countries at a time, for the matrix code prefix.
        try:
            _backfill_countries(session)
            _backfill_names(session)
        except Exception:  # noqa: BLE001 — a missing prefix, not a failed tick
            session.rollback()
    # Before anything else, since it needs no network and a failure to reach
    # Tesla must not also cost the trip the car already streamed.
    _settle_shadows(session)
    _auto_check_alerts(session)
    _tell_tools_waiting(session)
    # Carry what the car streamed into the history the dashboard reads. Also
    # before the poll, and for the same reason: this depends on nothing
    # outside the database, so a Tesla API that is down, rate-limited or
    # asleep cannot stop a journey the car already told us about from
    # appearing.
    #
    # Capped, because the first version of this was not. It ran here for one
    # deploy while it could not recognise the rows it had written the tick
    # before, and added the same fourteen journeys every minute — 183 drives
    # that never happened. The cap turns that failure from a corrupted
    # history into a run that does nothing and says so, which is the only
    # acceptable shape for an unattended write to real records.
    # What this tick actually WROTE to the history, for the response's
    # `logged` count. It is the promotion — never the poll — because polling
    # discards the drives and charges its state machine detects (see the long
    # note in _process_vehicle). Counting the discarded ones told the Sync
    # button to say "logged 1 drive(s)" on a tick that wrote no row at all:
    # the same shape as every other bug here, a value produced in one form and
    # read back as another, failing into a confident wrong answer.
    promoted_drives = 0
    try:
        # The full sweep, when due — see _promotion_sweep_due. A refusal or a
        # failure keeps it due on every tick until one gets through.
        if _promotion_sweep_due(session) or _LIVE_DONE:
            changed = _promote_shadow_trips(session, apply=True,
                                            max_add=PROMOTE_AUTO_MAX_ADD)
            promoted_drives = sum(1 for c in changed if c.get("action") == "add")
            _repair_after_new_trips(session, changed)
            _record_promote_result(session, "sync", None)
            _mark_swept(session)
    except Exception as exc:  # noqa: BLE001 — never let this break the sync
        # A correction that cannot be made is a stale figure on the
        # dashboard. A sync that dies here is no figures at all, plus no
        # charges, no alerts and no history — so this is caught and the tick
        # carries on. The next one tries again.
        #
        # Recorded, though. Caught and forgotten, this is a journey that never
        # appears and never explains itself.
        session.rollback()
        _record_promote_result(session, "sync", exc)
    # And give back the ground a trip lost when its stream died before the car
    # finished parking. Tail amendment in the ingest only reaches records that
    # arrive within SHADOW_TAIL_SEC of the end, so a car that parks underground
    # and stays offline keeps a short arrival for ever — and nothing will reach
    # back for it later, deliberately: once the next trip starts, this trip's
    # end is bounded by that start, and folding later ground into an older trip
    # is what once made one journey swallow the next and count its distance
    # twice.
    #
    # Once a day, not every tick: it scans a month of drives against a month of
    # parked readings, and the thing it repairs happens on the timescale of
    # journeys rather than minutes. Rate-limited here rather than run from its
    # own cron so that a fully automatic record needs no fourth job set up by
    # hand.
    #
    # Safe unattended because it refuses on positive evidence rather than
    # assuming: a car seen resting AT the recorded stop and only later further
    # on is a move made during the park, ground already claimed by the next
    # trip's departure stays claimed, and anything past ARRIVAL_EST_MAX_KM is
    # reported for a person rather than folded into an arrival. It is also
    # idempotent — once the boundary matches the reading there is nothing left
    # to find.
    _auto_repair_arrivals(session)
    try:
        return _sync_now_impl(wake, session, promoted_drives=promoted_drives)
    except HTTPException as exc:
        # Logged too. A tick that returned 401 because the token expired, or
        # 503 because Tesla was unreachable, achieved exactly as little as one
        # that crashed — and left exactly the same absence. Recording only
        # uncaught exceptions would leave the tidiest failures the least
        # visible, which is backwards.
        _log_tick_isolated(f"HTTP {exc.status_code}: {exc.detail}", session)
        raise
    except Exception as exc:
        # A tick that CRASHED and a tick that never happened leave the same
        # absence in the log otherwise, because the recorder further down
        # never runs — and those two have completely different fixes. Learned
        # the hard way: a run of 500s read exactly like a dead cron, and the
        # diagnosis went to the wrong place for two rounds.
        reason = f"{type(exc).__name__}: {exc}"
        _log_tick_isolated(reason, session)
        # And put it in the RESPONSE, not only the log. An uncaught exception
        # returns FastAPI's bare 500 with no body, so the dashboard could only
        # ever say "Sync unavailable (500)" — which is exactly what it said for
        # four rounds while the real error sat in host logs unreachable from a
        # phone. The banner already renders `detail` when there is one, so this
        # puts the fault where the fault is noticed.
        #
        # Type and message only, never a traceback: enough to fix from and
        # nothing more, on an endpoint that is passcode-gated anyway.
        raise HTTPException(500, f"sync failed — {reason}") from exc


def _sync_now_impl(wake: bool, session: Session, promoted_drives: int = 0):
    import time

    from .. import sync as sync_mod
    from ..tesla_client import TeslaClient
    import json as _json

    settings = get_settings()
    token = state.active_token(session)
    if not token:
        raise HTTPException(400, "No linked Tesla account — link your account first.")
    base = state.active_base_url(session)
    active_target = state.active_vin(session)

    now_ts = datetime.now().timestamp()

    def make_client(tok):
        return TeslaClient(access_token=tok, base_url=base)

    def refresh_or_401() -> str:
        refresh = state.get(session, state.REFRESH_KEY)
        if not refresh or not auth.oauth_configured():
            raise HTTPException(401, "Token expired — sign in with Tesla again.")
        try:
            tokens = auth.refresh_tokens(refresh)
        except httpx.HTTPStatusError as exc:
            # The refresh token itself was rejected (expired/revoked) — surface
            # a clean re-auth prompt instead of an unhandled 400/401 from Tesla.
            raise HTTPException(401, "Token expired — sign in with Tesla again.") from exc
        state.put(session, state.TOKEN_KEY, tokens["access_token"])
        if tokens.get("refresh_token"):
            state.put(session, state.REFRESH_KEY, tokens["refresh_token"])
        return tokens["access_token"]

    # Nothing on this account can have changed while every car is asleep, so
    # do not spend a request finding that out. The suspend window is set at the
    # end of a tick that found everything quiet, and cleared the moment
    # anything is not (see settings.sleep_recheck_min).
    #
    # A manual sync ignores it outright — the person pressing the button is
    # the reason the button exists.
    suspend_until = float(state.get(session, state.SUSPEND_KEY) or 0)
    # The back-off is an optimisation, and an optimisation must not be able to
    # hold the loop down on a fault it did not cause. state.put commits
    # immediately, so a tick that re-arms the window and THEN crashes leaves
    # the re-arm behind and nothing else — every following tick skips, the
    # next one to do real work crashes the same way, and the cycle is
    # self-sustaining with no way out.
    #
    # Measured: 353 consecutive skipped ticks over 6.2 hours, an unbroken run
    # with not one check in it, while the car sat unpolled. The suspend window
    # was 20 minutes at the time; it should never have survived one of them.
    #
    # So it only counts while a tick has actually COMPLETED recently. Past
    # that, ignore it and do the work — which either succeeds and clears the
    # condition, or fails and gets logged every tick instead of every
    # twentieth. Noisier, and the only version that recovers by itself.
    last_full = float(state.get(session, state.FULL_TICK_KEY) or 0)
    backoff_trusted = (now_ts - last_full) <= SUSPEND_MAX_QUIET_MIN * 60 if last_full else False
    if not wake and suspend_until and now_ts < suspend_until and backoff_trusted:
        # Logged like any other outcome: this tick DID run, it just chose to
        # spend nothing. Without that the back-off is indistinguishable from
        # the cron having stopped, which is the one thing the log is for.
        _log_tick(session, "backoff")
        last = _json.loads(state.get(
            session, state.scoped(state.LAST_STATUS_KEY, active_target)) or "{}")
        return {
            "status": last.get("status") or "asleep",
            "soc": last.get("soc"), "odo_km": last.get("odo_km"),
            "speed_kmh": last.get("speed_kmh") or 0,
            "trip_in_progress": False,
            "poll_fast": False,
            "skipped": "asleep",
            "next_check_sec": round(suspend_until - now_ts),
            "logged": {"drives": promoted_drives, "charges": 0},
        }

    # List every car on the account (with a single token-refresh retry). Tesla
    # returns 401 for an expired access token, but sometimes 403 instead —
    # both are treated as "try refreshing" rather than a hard failure.
    try:
        vehicles = make_client(token).list_vehicles()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            token = refresh_or_401()
            try:
                vehicles = make_client(token).list_vehicles()
            except httpx.HTTPStatusError as exc2:
                raise HTTPException(exc2.response.status_code, f"Tesla error: {exc2}") from exc2
        else:
            raise HTTPException(exc.response.status_code, f"Tesla error: {exc}") from exc
    except httpx.RequestError as exc:
        # Network/timeout reaching Tesla — return a clean 503, never a 500.
        raise HTTPException(503, "Couldn't reach Tesla right now — try again in a moment.") from exc
    if not vehicles:
        raise HTTPException(404, "No vehicles on this Tesla account.")

    # The car the dashboard follows (and the only one the manual button wakes) —
    # keep the current pick if it's still on the account, else default to first.
    account_vins = [vv.get("vin") for vv in vehicles]
    if active_target not in account_vins:
        active_target = account_vins[0]
    state.put(session, state.ACTIVE_VIN_KEY, active_target)
    state.put(session, state.LINKED_VIN_KEY, active_target)

    client = make_client(token)
    total = {"drives": promoted_drives, "charges": 0}
    purged = False
    active_snap = active_vehicle = None
    active_cfg: dict = {}
    active_seen_online = False

    for vv in vehicles:
        vvin = vv.get("vin")
        vid = vv.get("id_s") or vv.get("id")
        vstate = vv.get("state")
        if vvin == active_target and vstate == "online":
            active_seen_online = True
        # Tesla's own reported state, captured before any wake_up() of ours below
        # — the pure signal of whether the car woke up on its own (phone-as-key,
        # a scheduled precondition, remote start) between this poll and the last.
        # list_vehicles() is a cached backend read that never touches the car, so
        # tracking it costs nothing extra regardless of polling frequency.
        raw_vstate = vstate
        vstate_key = state.scoped(state.LAST_VSTATE_KEY, vvin)
        prev_vstate = state.get(session, vstate_key)
        if prev_vstate and prev_vstate != "online" and raw_vstate == "online":
            # It came online without our help — possibly about to drive off.
            # Remember this so the caller can poll tightly for a short bounded
            # window instead of waiting up to a full cron tick to notice.
            state.put(session, state.scoped(state.WOKE_AT_KEY, vvin), str(now_ts))
        state.put(session, vstate_key, raw_vstate or "")

        # Only ever wake the active car, so a multi-car account is never woken
        # (and drained) all at once.
        if wake and vvin == active_target and vstate and vstate != "online":
            try:
                client.wake_up(vid)
                for _ in range(6):  # cars typically wake within ~15-30 s
                    time.sleep(5)
                    fresh = [x for x in client.list_vehicles() if x.get("vin") == vvin]
                    if fresh and fresh[0].get("state") == "online":
                        vstate = "online"
                        break
            except Exception:  # noqa: BLE001 — wake is best-effort
                pass
        if vstate and vstate != "online":
            # A car can only reach true "asleep" while parked and idle — never
            # mid-drive — so it's an immediate, definitive "the trip is over"
            # signal. "offline" is murkier: some accounts/cars report a
            # genuinely-sleeping car as "offline" rather than "asleep", but it
            # can *also* mean a momentary signal gap during an active drive (a
            # tunnel, a dead zone). So "offline" only counts once it's been
            # sustained for UNREACHABLE_CLOSE_MIN straight — long enough that a
            # brief blip would have already recovered, short enough that a
            # short trip still closes promptly rather than waiting hours for
            # the car to happen to wake up again.
            unreachable_key = state.scoped(state.UNREACHABLE_SINCE_KEY, vvin)
            unreachable_since = float(state.get(session, unreachable_key) or 0)
            if not unreachable_since:
                unreachable_since = now_ts
                state.put(session, unreachable_key, str(now_ts))
            sustained_offline = (now_ts - unreachable_since) >= UNREACHABLE_CLOSE_MIN * 60

            if vstate == "asleep" or sustained_offline:
                # Nothing is written or cleared from here any more. A trip
                # whose car went quiet is settled from the records the car
                # already sent, and that is the better close of the two: it
                # ends the journey where the car STOPPED, while this one
                # ended it wherever the poll happened to notice, up to a poll
                # interval later and with an estimated tail bolted on.
                pass
            continue  # asleep/offline — nothing readable right now

        # Back online — this unreachable episode (if any) is over; the next
        # one starts its own fresh clock.
        state.put(session, state.scoped(state.UNREACHABLE_SINCE_KEY, vvin), "")

        # The car is online, but that alone isn't reason enough to read it —
        # it may just not have fallen asleep yet from something unrelated to
        # us. vehicle_data() is the read that resets Tesla's own sleep
        # countdown, so an unthrottled watchdog is a watchdog that keeps the
        # car awake to watch it. Read when the interval has elapsed, or when
        # the person pressing Sync says so.
        #
        # The escalations that used to bypass this are gone with the machine
        # they served. A trip forced a read every tick for distance, peak
        # speed and both boundaries; an unprompted wake escalated to catch a
        # departure. Polling records none of those now — the stream does, to
        # the second — so both were paying per tick for precision that is no
        # longer collected here.
        poll_key = state.scoped(state.LAST_POLL_KEY, vvin)
        last_poll_ts = float(state.get(session, poll_key) or 0)
        # A charge still earns the slower clock, and now on better evidence:
        # the shadow knows a session opened within twenty seconds, where the
        # polled flag it replaces was only ever as fresh as the last tick.
        # Measured on this account, a third of every read request went on
        # watching one charge — it is the one open session that runs for
        # hours, and nothing about it needs a reading a minute.
        _shadow_trip, _shadow_charge = _shadow_open(session, vvin)
        interval = (settings.charge_poll_interval_min
                    if _shadow_charge and not _shadow_trip
                    else settings.sync_poll_interval_min)
        due = (now_ts - last_poll_ts) >= interval * 60
        manual_sync = wake and vvin == active_target
        if not (due or manual_sync):
            continue  # online but idle, not due yet — let it settle toward sleep
        state.put(session, poll_key, str(now_ts))

        try:
            data = client.vehicle_data(vid)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (401, 403):
                token = refresh_or_401()
                client = make_client(token)
                try:
                    data = client.vehicle_data(vid)
                except (httpx.HTTPStatusError, httpx.RequestError):
                    continue
            elif code == 408:
                continue  # fell asleep between the list and the read
            else:
                raise HTTPException(code, f"Tesla error: {exc}") from exc
        except httpx.RequestError:
            continue  # transient network error for this car — skip it this round

        if not purged:
            services.purge_demo(session)  # retire the seeded sample on first real data
            purged = True
        vehicle, snap = _process_vehicle(session, data, vv, settings)
        if vvin == active_target:
            active_snap, active_vehicle = snap, vehicle
            active_cfg = data.get("vehicle_config") or {}

    state.put(session, state.SOURCE_KEY, "linked")

    # Arm or disarm the sleep back-off for the next tick. Quiet means every
    # car on the account read as not online AND none has a trip or charge
    # open — the two things that could still be moving underneath us. Any
    # doubt clears the window rather than setting it: a missed departure
    # costs boundary precision, and being wrong in that direction is the one
    # this whole week was spent undoing.
    opens = {v.get("vin"): _shadow_open(session, v.get("vin")) for v in vehicles}
    any_trip = any(t for t, _c in opens.values())
    any_charge = any(c for _t, c in opens.values())
    all_quiet = bool(vehicles) and not any_trip and not any_charge and not any(
        v.get("state") == "online" for v in vehicles)
    # A CHARGE is quiet enough for the back-off too, and until now it was not.
    #
    # Throttling the read during a charge saved half of what it should have.
    # A throttled tick still reached list_vehicles and paid a request for it,
    # so it cost one instead of two rather than nothing — measured, 3 Sep: a
    # 2h14m charge turned roughly 108 ticks into "idle", and the day's total
    # went from 255 requests to 431 with idle alone rising from 18 to 138.
    #
    # A charging car is not going anywhere. The read is already only every
    # charge_poll_interval_min, so suspending between those reads changes
    # nothing about when the charge's end is noticed — it only stops paying
    # to be told, once a minute, something the throttle has already decided to
    # ignore. A trip is different and stays excluded: a driving car is worth
    # a request every tick to the watchdog.
    #
    # The "has this charge been read at least once" gate that used to guard
    # this is gone. It existed because a polled charge closed on whatever
    # reading polling owned, so a session holding only its opening reading
    # would close on a zero delta and vanish from the totals. Polling does
    # not close charges any more — settle_charge does, from the records — so
    # there is no longer a reading for a suspend to starve.
    charge_quiet = bool(vehicles) and not any_trip and any_charge
    # How long to stay quiet. Longer during the hours this car has essentially
    # never departed in: a recheck at 03:00 guards a departure that has never
    # happened, while one at 06:40 guards the commute, and only the first is
    # worth trading away. The look-ahead in the fit is what makes this safe at
    # the boundary — an hour only qualifies if the next one does too, so a
    # window that spills past the hour cannot spill into a busy one.
    if all_quiet:
        recheck_min = _recheck_interval_min(session, sync_mod.now_local())
    elif charge_quiet:
        # Exactly the read interval, so the next tick to run is the next one
        # that would have read anyway. Any longer would delay the reading;
        # any shorter would pay for ticks the throttle will decline.
        recheck_min = settings.charge_poll_interval_min
    else:
        recheck_min = settings.sleep_recheck_min
    state.put(session, state.SUSPEND_KEY,
              str(now_ts + recheck_min * 60.0) if (all_quiet or charge_quiet) else "")
    # The quiet marker that used to be stamped here is gone with its only
    # reader. It told the polled departure recovery that an overnight park had
    # been rechecked rather than merely unobserved — and that recovery lived
    # in the state machine whose output stopped being written.

    # What this tick did for the car the dashboard follows. Placed before both
    # return paths below so every tick that reaches here is recorded exactly
    # once. "idle" is the throttle declining to read an online car; "asleep"
    # is the car being unreadable; "read" is a snapshot actually taken.
    _log_tick(session, "read" if active_snap is not None
              else ("idle" if active_seen_online else "asleep"))

    # The dashboard's live status reflects the active car specifically.
    if active_snap is None:
        # Distinguish "genuinely asleep/offline" from "online, but this tick
        # deliberately skipped reading it" (the poll-throttle above) — telling
        # a user their online car is "asleep" would be actively misleading.
        # An online car with a charge already open is CHARGING, even on a tick
        # that declined to read it. Before the charge throttle this could not
        # arise — an open charge forced a read every tick — and reporting the
        # throttle's own silence as "parked" would have the dashboard contradict
        # a session it is itself displaying, for as long as the interval lasts.
        charging_open = bool(_shadow_open(session, active_target)[1])
        resp = {
            "status": ("asleep" if not active_seen_online
                       else "charging" if charging_open else "parked"),
            "tried_wake": wake,
            "logged": total,
            "poll_fast": False,
            "note": ("Couldn't wake the car — it may be offline. Try again in a minute."
                     if wake else
                     "Car is asleep — try again while charging or right after a drive."
                     if not active_seen_online else
                     "Car is online but idle — skipping this read to let it settle to "
                     "sleep. It'll be read again shortly if that changes."),
        }
        last_raw = state.get(session, state.scoped(state.SNAPSHOT_KEY, active_target))
        if last_raw:
            last = _json.loads(last_raw)
            resp["last"] = {"soc": last.get("soc"), "ts": last.get("ts"),
                            "odo_km": round(last.get("odo_km", 0), 1)}
        # The last POLLED snapshot can be hours old: with the stream recording
        # trips, this tick rarely reads the car. It showed 27% on 30 September
        # against the car's 22%, after drives the stream had already seen.
        # The stream's BatteryLevel is the car's own figure and current.
        level = _displayed_level(session, SimpleNamespace(vin=active_target),
                                 newer_than=(resp.get("last") or {}).get("ts"))
        if level is not None:
            resp.setdefault("last", {})["soc"] = level
        _save_last_status(
            session, active_target, status=resp["status"], ts=now_ts,
            soc=resp.get("last", {}).get("soc"), odo_km=resp.get("last", {}).get("odo_km"),
            speed_kmh=None, note=resp["note"],
        )
        _mark_full_tick(session, now_ts)
        return resp

    snap, vehicle = active_snap, active_vehicle
    # The stream's open trip, for the status and the live panel below.
    open_trip, _open_charge = _shadow_open(session, active_target)
    if snap["charging"]:
        activity = "charging"
    elif sync_mod.is_driving(snap):
        activity = "driving"
    elif open_trip:
        activity = "stopped"  # trip still open — parked briefly, driver present
    else:
        activity = "parked"

    # Tell the caller (the sync cron) whether it's worth polling again soon
    # instead of waiting for the next scheduled tick.
    #
    # Driving only. The two other terms are gone with the machine that earned
    # them: a short tight window after an unprompted wake, to catch a
    # departure, and one after the car first read stopped, to anchor the
    # arrival where it actually came to rest (trip 314 lost 0.4 km to not
    # having it). Both bought precision on POLLED trip boundaries. The stream
    # records those now, at twenty seconds, and this path no longer writes a
    # trip for either window to improve.
    poll_fast = activity == "driving"

    _save_last_status(
        session, active_target, status=activity, ts=now_ts,
        soc=snap["soc"], odo_km=round(snap["odo_km"], 1),
        speed_kmh=round(snap.get("speed_kmh") or 0.0), note=None,
    )
    _mark_full_tick(session, now_ts)
    return {
        "status": activity,
        "soc": snap["soc"],
        "odo_km": round(snap["odo_km"], 1),
        "speed_kmh": round(snap.get("speed_kmh") or 0.0),
        "trip_in_progress": bool(open_trip),
        "poll_fast": poll_fast,
        # Tells the dashboard whether the token really has location access —
        # the 403 fallback makes a missing scope otherwise invisible.
        "location_access": snap.get("lat") is not None,
        # Config the active car reported this sync — makes wheel detection auditable.
        "wheel_type": active_cfg.get("wheel_type") or None,
        "trim": vehicle.trim,
        "logged": total,
    }


@router.post("/link/refresh")
def refresh_link(session: Session = Depends(get_session)):
    """Mint a fresh access token from the stored refresh token (OAuth links)."""
    refresh = state.get(session, state.REFRESH_KEY)
    if not refresh:
        raise HTTPException(400, "No refresh token stored — link the account first.")
    try:
        tokens = auth.refresh_tokens(refresh)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(401, f"Token refresh failed: {exc}") from exc
    state.put(session, state.TOKEN_KEY, tokens["access_token"])
    if tokens.get("refresh_token"):
        state.put(session, state.REFRESH_KEY, tokens["refresh_token"])
    return {"status": "refreshed"}


@router.get("/vehicles", response_model=list[VehicleOut])
def list_vehicles(session: Session = Depends(get_session)):
    photos = {i: (at, crop) for i, at, crop in session.execute(
        select(CarPhoto.vehicle_id, CarPhoto.at, CarPhoto.crop)).all()}
    out = []
    for v in session.scalars(select(Vehicle).order_by(Vehicle.id)).all():
        o = VehicleOut.model_validate(v)
        if v.id in photos:
            o.photo, o.photo_crop = _car_photo_url(v.id, photos[v.id][0]), photos[v.id][1] or ""
        out.append(o)
    return out


@router.get("/compare")
def compare_vehicles(days: int = Query(30, ge=1, le=730), session: Session = Depends(get_session)):
    """One summary row per real (non-demo/import) car on the account, over
    the same window — a household with more than one Tesla can see at a
    glance which car is driven more, costs more to run, or is degrading
    faster, without switching the active car back and forth."""
    settings = get_settings()
    vehicles = session.scalars(
        select(Vehicle).where(~Vehicle.vin.startswith("DEMO"), ~Vehicle.vin.startswith("IMPORT"))
        .order_by(Vehicle.id)
    ).all()

    rows = []
    for vehicle in vehicles:
        capacity_kwh, _ = _usable_capacity(session, vehicle, settings)
        drives, charges = _window(session, vehicle.id, days)
        driving = driving_analysis.analyze(
            drives, settings.rated_wh_per_km, capacity_kwh,
            tariff.price_fn_from_settings(settings), charges=charges,
            trip_costs=_trip_cost_map(session, vehicle.id),
            vampire_rate_history=_full_history(session, vehicle.id),
        vampire_place_rates=_place_parked_rates(session),
        vampire_readings=_parked_readings(session, vehicle.id),
        vampire_frozen=_frozen_rates(session), mode_cuts=_classify_cuts(session, vehicle.id))
        charging = charging_analysis.analyze(charges, drives)
        readings = _newest_readings(
            session, vehicle.id,
            (BatteryReading.soc, BatteryReading.range_km,
             BatteryReading.ts, BatteryReading.odo_km))
        vin_info = vin_mod.decode(vehicle.vin)
        spec_km = settings.battery_new_range_km or battery_analysis.new_range_for(
            vehicle.model, vehicle.trim, year=vin_info.get("year"))
        battery = battery_analysis.analyze(
            [{"soc": soc, "range_km": rng, "ts": ts, "odo_km": odo}
             for soc, rng, ts, odo in readings],
            new_range_km=spec_km,
        )
        rows.append({
            "vin": vehicle.vin,
            "name": vehicle.name,
            "model": vehicle.model,
            "distance_km": driving.get("total_distance_km") if driving.get("available") else 0.0,
            "drives": driving.get("total_drives") if driving.get("available") else 0,
            "avg_wh_per_km": driving.get("avg_efficiency_wh_per_km") if driving.get("available") else None,
            "driving_cost": driving.get("total_cost") if driving.get("available") else None,
            "cost_per_km": driving.get("cost_per_km") if driving.get("available") else None,
            "charging_cost": charging.get("total_cost") if charging.get("available") else None,
            "energy_charged_kwh": charging.get("total_energy_kwh") if charging.get("available") else None,
            "health_pct": battery.get("health_pct") if battery.get("available") else None,
            "vs_fleet_pct": battery.get("vs_fleet_pct") if battery.get("available") else None,
        })
    return {"window_days": days, "currency": settings.currency, "vehicles": rows}


@router.post("/unlink")
def unlink_account(session: Session = Depends(get_session)):
    """Disconnect the linked Tesla account so a different one can be linked
    (keeps the logged history)."""
    return services.unlink(session)


@router.post("/active-vehicle")
def set_active_vehicle(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Pick which linked car the dashboard follows (multi-car accounts)."""
    vin = (payload.get("vin") or "").strip()
    vehicle = session.query(Vehicle).filter(Vehicle.vin == vin).first()
    if vehicle is None:
        raise HTTPException(404, "Unknown vehicle.")
    state.put(session, state.ACTIVE_VIN_KEY, vin)
    state.put(session, state.LINKED_VIN_KEY, vin)
    return {"status": "ok", "active_vin": vin, "name": vehicle.name}


@router.get("/drives", response_model=list[DriveOut])
def list_drives(
    days: int = Query(30, ge=1, le=730),
    limit: int = Query(200, ge=1, le=2000),
    session: Session = Depends(get_session),
):
    vehicle = _first_vehicle(session)
    drives, _ = _window(session, vehicle.id, days)
    return drives[-limit:]


@router.get("/drives/{drive_id}/boundary")
def drive_boundary(drive_id: int, session: Session = Depends(get_session)):
    """One trip's boundary instrumentation, plus its neighbours' facing edges.

    The dashboard's per-trip diagnostics (the copy button on a trip card) is
    built in the browser from an already-rendered card, so it can only be read
    for a trip currently on screen — and it carries none of the PREVIOUS
    trip's edge, which is what a boundary question actually turns on. This
    serves the same figures from the row itself, for any id, with both
    neighbours attached.

    What it answers: whether two adjacent trips agree about where one ended
    and the next began. ``handover_km`` is the signed difference. Zero is the
    normal case and is NOT proof of correctness — a stale arrival reading that
    the next departure then recovered from also reads zero, because the ground
    is conserved and merely attributed to the wrong trip (odometer_continuity
    hunts gaps, so it cannot see that at all). The tell is a zero handover
    next to a large ``end_gap_sec`` and a large ``start_recovered_km``:
    together they say the earlier trip's last reading was old and the later
    trip reached back across it.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, f"No trip {drive_id}.")

    def edge(d: Drive | None) -> dict | None:
        if d is None:
            return None
        return {
            "id": d.id,
            "route": f"{d.start_location} → {d.end_location}",
            "start_time": d.start_time.isoformat(timespec="minutes"),
            "end_time": d.end_time.isoformat(timespec="minutes"),
            "distance_km": d.distance_km,
            "duration_min": d.duration_min,
            "energy_kwh": d.energy_used_kwh,
            "start_odo_km": d.start_odo_km,
            "end_odo_km": d.end_odo_km,
            "start_gap_sec": d.start_gap_sec,
            "end_gap_sec": d.end_gap_sec,
            "start_lost_km": d.start_lost_km,
            "end_lost_km": d.end_lost_km,
            "start_recovered_km": d.start_recovered_km,
            "start_park_min": d.start_park_min,
            "end_est_km": d.end_est_km,
            "end_est_verified": d.end_est_verified,
            "tail_trim_sec": d.tail_trim_sec,
        }

    def neighbour(before: bool) -> Drive | None:
        q = session.query(Drive).filter(Drive.vehicle_id == drive.vehicle_id)
        if before:
            return (q.filter(Drive.start_time < drive.start_time)
                     .order_by(Drive.start_time.desc()).first())
        return (q.filter(Drive.start_time > drive.start_time)
                 .order_by(Drive.start_time.asc()).first())

    prev_d, next_d = neighbour(True), neighbour(False)

    def handover(a: Drive | None, b: Drive | None) -> float | None:
        if a is None or b is None or a.end_odo_km is None or b.start_odo_km is None:
            return None
        return round(b.start_odo_km - a.end_odo_km, 3)

    return {
        "previous": edge(prev_d),
        "trip": edge(drive),
        "next": edge(next_d),
        "handover_km": {
            "previous_to_trip": handover(prev_d, drive),
            "trip_to_next": handover(drive, next_d),
        },
        "note": "handover 0 means no distance is missing, not that the "
                "boundary is in the right place — see this endpoint's docs.",
    }


@router.get("/standby-evidence")
def standby_evidence(session: Session = Depends(get_session)):
    """Every parked gap the standby rate is fitted from, and what each says.

    The rate this returns is subtracted from real trip energy (a trimmed
    arrival tail, a departure\'s parked minutes) and decides whether
    vampire_drain reports a measured SoC point or a modelled figure — so it
    is worth being able to see it rather than infer it.

    What to look for, because the fit has two known ways to lie:

    ``clipped`` counts gaps where SoC went UP. _gap_rate_kw scores those as
    zero drain rather than negative, which is right for a rate but rectifies
    noise: if the readings scatter either side of the truth, clipping the
    downward halves and keeping the upward ones in full lifts the mean above
    it. This is the exact defect that got parked_awake_kw deleted, and the
    same helper still does it here. ``rate_kw_unclipped`` is the same fit
    without it — a large split between the two is the symptom.

    ``points`` is the raw whole-percent SoC difference, and it is the harder
    problem. One point is ~0.7 kWh on this pack; a night parked at home drains
    a fifth of that. Measured against the car\'s own screen, an overnight park
    that reported 1 point had actually used 0.2%, so the figure was the
    quantum and not the drain. Gaps clustered on exactly 1 point mean the fit
    is reading rounding, however many of them there are.
    """
    vehicle = _first_vehicle(session)
    settings = get_settings()
    capacity_kwh = _usable_capacity(session, vehicle, settings)[0]
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id).order_by(Drive.start_time)
    ).all()
    charges = session.scalars(
        select(Charge).where(Charge.vehicle_id == vehicle.id)
    ).all()
    charge_starts = sorted(c.start_time for c in charges)
    # Whether Sentry was armed during a gap, which the fit currently averages
    # over and the car's own screen reports separately. BatteryReading writes a
    # row on any sentry_mode change (see /api/sync), so a park that armed or
    # disarmed leaves one even when SoC never moved a whole point.
    # The same index the dashboard uses, for the same reason. This walked
    # every reading in the car's history to answer one gap and then did it
    # again for the next gap: at 40,000 readings and a hundred gaps that is
    # four million comparisons, on top of building an ORM object per row to
    # read two columns off it. A pair of bisects answers each gap instead.
    readings = _parked_readings(session, vehicle.id)

    def sentry_during(start, end):
        return driving_analysis.gap_sentry_state(readings, start, end)

    by_place: dict[str, list[float]] = {}
    by_sentry: dict[str, list[float]] = {}
    gaps, total_kwh, total_kwh_signed, total_hours, clipped = [], 0.0, 0.0, 0.0, 0
    for a, b in zip(drives, drives[1:]):
        hours = (b.start_time - a.end_time).total_seconds() / 3600.0
        if hours < driving_analysis.STANDBY_MIN_GAP_HOURS:
            continue
        if any(a.end_time < c < b.start_time for c in charge_starts):
            continue
        points = round(a.end_soc - b.start_soc, 1)
        kwh = points / 100.0 * capacity_kwh
        if points < 0:
            clipped += 1
        total_kwh += max(kwh, 0.0)
        total_kwh_signed += kwh
        total_hours += hours
        armed = sentry_during(a.end_time, b.start_time)
        seen = by_place.setdefault(a.end_location or "?", [0.0, 0.0, 0])
        seen[0] += max(points, 0.0)
        seen[1] += hours
        seen[2] += 1
        row = by_sentry.setdefault(
            "sentry on" if armed else "sentry off" if armed is False else "unknown",
            [0.0, 0.0, 0])
        row[0] += max(points, 0.0)
        row[1] += hours
        row[2] += 1
        gaps.append({
            "after_drive_id": a.id,
            "sentry": armed,
            "at": a.end_time.isoformat(timespec="minutes"),
            "place": a.end_location,
            "hours": round(hours, 2),
            "points": points,
            "kwh": round(kwh, 3),
            "implied_kw": round(kwh / hours, 4) if hours else None,
        })

    def band(rate: float | None) -> float | None:
        lo, hi = driving_analysis.STANDBY_PLAUSIBLE_KW
        return rate if rate is not None and lo <= rate <= hi else None

    rate = round(total_kwh / total_hours, 4) if total_hours else None
    rate_signed = round(total_kwh_signed / total_hours, 4) if total_hours else None
    point_kwh = capacity_kwh / 100.0
    return {
        "capacity_kwh": round(capacity_kwh, 1),
        "soc_point_kwh": round(point_kwh, 3),
        "min_gap_hours": driving_analysis.STANDBY_MIN_GAP_HOURS,
        "min_total_hours": driving_analysis.STANDBY_MIN_TOTAL_HOURS,
        "plausible_kw": list(driving_analysis.STANDBY_PLAUSIBLE_KW),
        "gaps_used": len(gaps),
        "total_hours": round(total_hours, 1),
        "clipped": clipped,
        "rate_kw": rate,
        "rate_kw_unclipped": rate_signed,
        "in_use_kw": band(driving_analysis.standby_kw(
            list(drives), list(charges), capacity_kwh)),
        # How many hours one whole SoC point would have to be spread over to
        # produce the fitted rate. If that is close to a typical gap here, the
        # fit is reading the quantum rather than the drain.
        "hours_per_point_at_this_rate": round(point_kwh / rate, 1) if rate else None,
        # The split that matters more than the duration band does: Sentry is
        # excluded at home and work and armed everywhere else, so this car has
        # two parked regimes about 6x apart and a single fit lands between
        # them, describing neither. ``in_use_kw`` is what each place actually
        # gets — its own figure where its history can carry one (see
        # driving.place_standby_kw), the blended rate where it cannot.
        # The split the fit cannot currently see. This car's own screen puts a
        # Sentry-off park at about 14 W and the fit reads 35 W at Home, which is
        # not a contradiction: the fit averages armed and unarmed parks
        # together and the screen was measuring one window with Sentry at 0.0%.
        # If these two rows separate cleanly the rate should follow the state,
        # not the place alone.
        "by_sentry": sorted(
            ({"sentry": k, "gaps": n, "hours": round(h, 1), "points": round(pts, 1),
              "rate_kw": round(pts / 100.0 * capacity_kwh / h, 4) if h else None}
             for k, (pts, h, n) in by_sentry.items()),
            key=lambda r: -r["hours"]),
        "by_place": sorted(
            ({"place": p,
              "gaps": n,
              "hours": round(h, 1),
              "points": round(pts, 1),
              "rate_kw": round(pts / 100.0 * capacity_kwh / h, 4) if h else None,
              "in_use_kw": band(driving_analysis.place_standby_kw(
                  list(drives), list(charges), capacity_kwh, p)) or rate}
             for p, (pts, h, n) in by_place.items()),
            key=lambda r: -r["hours"]),
        "gaps": gaps,
    }


@router.get("/charges", response_model=list[ChargeOut])
def list_charges(
    days: int = Query(30, ge=1, le=730),
    limit: int = Query(200, ge=1, le=2000),
    session: Session = Depends(get_session),
):
    vehicle = _first_vehicle(session)
    _, charges = _window(session, vehicle.id, days)
    return charges[-limit:]


@router.post("/charges/manual")
def add_manual_charge(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Log a charging session by hand — for a session the sync loop never
    saw (missed before the account was linked, or dropped by a bug that's
    since been fixed) and has no live snapshot data left to reconstruct
    from. Purely additive: inserts one Charge row for the active vehicle
    and touches nothing else, unlike /api/import (which replaces the
    entire dataset).
    """
    settings = get_settings()
    try:
        start_time = datetime.fromisoformat(payload["start_time"])
        end_time = datetime.fromisoformat(payload["end_time"])
    except (KeyError, ValueError):
        raise HTTPException(400, "Missing or invalid 'start_time'/'end_time' (expected ISO format).")
    if end_time <= start_time:
        raise HTTPException(400, "'end_time' must be after 'start_time'.")
    try:
        energy_added_kwh = float(payload["energy_added_kwh"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "Missing or invalid 'energy_added_kwh'.")
    # isfinite: "nan" parses and passes "<= 0", then poisons every total.
    if not math.isfinite(energy_added_kwh) or energy_added_kwh <= 0:
        raise HTTPException(400, "'energy_added_kwh' must be greater than 0.")

    charge_type = str(payload.get("charge_type") or "AC").upper()
    if charge_type not in ("AC", "DC"):
        raise HTTPException(400, "'charge_type' must be 'AC' or 'DC'.")
    try:
        start_soc = float(payload.get("start_soc") or 0.0)
        end_soc = float(payload.get("end_soc") or 0.0)
        max_power_kw = float(payload.get("max_power_kw") or 0.0)
        outside_temp_c = float(payload.get("outside_temp_c") or 20.0)
        cost = payload.get("cost")
        cost = float(cost) if cost not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid numeric field.")
    if not all(math.isfinite(x) for x in (start_soc, end_soc, max_power_kw, outside_temp_c)) \
            or (cost is not None and (not math.isfinite(cost) or cost < 0)):
        raise HTTPException(400, "Invalid numeric field.")
    location = str(payload.get("location") or "")[:120]
    # No telemetry field reliably marks a free session (e.g. a Tesla
    # Destination Charger) apart from a paid AC charger, so this is a
    # manual flag rather than something auto-detected.
    is_free = bool(payload.get("is_free"))

    # A source is only recorded when the rate was auto-resolved — a free
    # session or one given an explicit cost isn't tied to any of the three
    # presets, so the dashboard falls back to guessing from location text.
    price_source = ""
    charger_profile = ""
    payable = 0.0
    if is_free:
        cost = 0.0
    elif cost is None:
        price_source, rate, charger_profile = pricing_prefs.resolve_pricing(
            session, settings, location, charge_type == "DC", start_time, max_power_kw)
        if charger_profile and (max_power_kw or 0.0) > pricing_prefs.CONDO_DC_MIN_KW:
            charge_type = "DC"   # too fast for AC: the condo's DC charger
        payable = pricing_prefs.payable_kwh(energy_added_kwh, charge_type, settings,
                                            session=session)
        cost = round(payable * rate, 2)

    vehicle = _first_vehicle(session)
    charge = Charge(
        vehicle_id=vehicle.id, start_time=start_time, end_time=end_time,
        duration_min=round((end_time - start_time).total_seconds() / 60.0, 1),
        start_soc=start_soc, end_soc=end_soc, energy_added_kwh=round(energy_added_kwh, 2),
        charge_type=charge_type, max_power_kw=max_power_kw, location=location,
        cost=cost, outside_temp_c=outside_temp_c, is_free=is_free, price_source=price_source,
        payable_kwh=round(payable, 3), charger_profile=charger_profile,
    )
    session.add(charge)
    session.commit()
    return {"id": charge.id}


@router.post("/charges/edit-rate")
def edit_charge_rate(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Recalculate one charging session's cost from a per-kWh rate you
    supply — for a session priced at something other than the configured
    AC/DC default (a promo rate, a pricier one-off public charger, ...).
    0 doubles as marking the session free.

    An optional 'source' (from the dashboard's 🌐/🏠/🏢/🏷️ quick-rate
    buttons — Public/Home/Office/Others) is persisted so the row's
    selected-icon indicator can show it later, and keeps showing it even
    after rates change, unlike re-deriving it from the numbers each time.
    """
    charge_id = payload.get("id")
    if not isinstance(charge_id, int):
        raise HTTPException(400, "Missing or invalid 'id'.")
    try:
        rate = float(payload["price_per_kwh"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "Missing or invalid 'price_per_kwh'.")
    if not math.isfinite(rate) or rate < 0:
        raise HTTPException(400, "'price_per_kwh' must be >= 0.")
    source = payload.get("source") or ""
    if source and source not in pricing_prefs.EDIT_SOURCES:
        raise HTTPException(400, "'source' must be 'public', 'home', 'office', or 'other'.")

    charge = session.get(Charge, charge_id)
    if charge is None:
        raise HTTPException(404, "Charge not found.")
    # What the charger billed, when the owner has the receipt; blank keeps
    # the estimate (the car's figure plus the AC loss).
    billed = payload.get("billed_kwh")
    if billed not in (None, ""):
        try:
            billed = float(billed)
        except (TypeError, ValueError):
            raise HTTPException(400, "Invalid 'billed_kwh'.")
        if not math.isfinite(billed) or billed <= 0:
            raise HTTPException(400, "'billed_kwh' must be above 0.")
        pack = charge.energy_added_kwh or 0.0
        if pack and not 0.60 <= pack / billed <= 1.02:
            raise HTTPException(
                422, f"{billed} kWh billed against {pack:.2f} kWh into the pack is "
                     f"{pack / billed * 100:.0f}% efficient: that receipt is not "
                     "this session.")
        charge.billed_kwh = billed
    elif payload.get("billed_kwh") == "":
        charge.billed_kwh = 0.0
    if charge.charge_type == "DC" and "billed_kwh" in payload:
        session.flush()
        pricing_prefs.learn_dc_loss(session)
    settings = get_settings()
    pk = pricing_prefs.payable_kwh(charge.energy_added_kwh, charge.charge_type,
                                   settings, charge.billed_kwh or 0.0, session=session)
    # Only recorded where it differs from the car's figure.
    charge.payable_kwh = round(pk, 3) if abs(pk - (charge.energy_added_kwh or 0.0)) > 1e-6 else 0.0
    charge.cost = round(pk * rate, 2)
    charge.is_free = rate == 0
    charge.price_source = source
    session.commit()
    return {
        "id": charge.id, "cost": charge.cost, "is_free": charge.is_free,
        "source": charge.price_source or None,
        "payable_kwh": round(pk, 3), "billed_kwh": charge.billed_kwh or None,
    }


@router.post("/charges/edit-location")
def edit_charge_location(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Rename one charging session's location label.

    A charge is labeled with whatever the geocoder resolved when it was
    logged — sometimes the neighbouring shop rather than the charger, and
    just "lat, lon" when nothing resolved at all. This renames it by hand.

    With 'apply_all', every other session of the same vehicle carrying the
    *same stored label* is renamed too, so naming one charger fixes its
    whole history in one go. Matching is on the stored label, not the one on
    screen: a charge whose card shows a name inferred from a nearby trip has
    no stored label of its own, and a blank label isn't treated as something
    sessions have in common, so apply_all can't sweep up unrelated rows.

    A name is required — clearing one back to blank would throw away the
    raw coordinates, which are the only geographic record a Charge keeps.

    Cost and price source are left alone: what a place is called doesn't
    change what the session was billed at.
    """
    charge_id = payload.get("id")
    if not isinstance(charge_id, int):
        raise HTTPException(400, "Missing or invalid 'id'.")
    name = str(payload.get("location") or "").strip()[:120]
    if not name:
        raise HTTPException(400, "'location' must not be empty.")

    charge = session.get(Charge, charge_id)
    if charge is None:
        raise HTTPException(404, "Charge not found.")

    old = charge.location or ""
    charge.location = name
    updated = 1
    if payload.get("apply_all") and old and old != name:
        others = session.scalars(
            select(Charge).where(
                Charge.vehicle_id == charge.vehicle_id,
                Charge.location == old,
                Charge.id != charge.id,
            )
        ).all()
        for other in others:
            other.location = name
        updated += len(others)
    session.commit()
    return {"id": charge.id, "location": charge.location, "updated": updated}


def _clock_or_iso(value: str, day: datetime) -> datetime:
    """"HH:MM" on ``day``'s date, or a full ISO datetime."""
    value = (value or "").strip()
    if len(value) <= 5 and ":" in value:
        h, m = (int(x) for x in value.split(":", 1))
        return day.replace(hour=h, minute=m, second=0, microsecond=0)
    got = datetime.fromisoformat(value)
    if got.tzinfo is not None:
        got = got.astimezone(sync_mod.MYT).replace(tzinfo=None)
    return got


@router.api_route("/charges/edit-time", methods=["GET", "POST"])
def edit_charge_time(
    charge_id: int = Query(..., alias="id", description="Charge row id"),
    start: str = Query("", description="New start: HH:MM on the same day, or ISO"),
    end: str = Query("", description="New end: HH:MM on the same day, or ISO"),
    session: Session = Depends(get_session),
):
    """Correct one charging session's start and/or end time by hand.

    Polling could only see a session at its ticks, so an older row's start is
    wherever a tick first found the car charging, which can be hours off. The
    duration is recalculated; energy and cost are left alone — the kWh is the
    car's own figure whenever it was read, and the rate applied is edited
    separately (/charges/edit-rate) if it needs to change too.

    GET as well as POST so it can be tapped from a phone, like the other
    corrections. HH:MM keeps the session's own date.
    """
    charge = session.get(Charge, charge_id)
    if charge is None:
        raise HTTPException(404, "Charge not found.")
    if not start and not end:
        raise HTTPException(422, "Give start and/or end, e.g. start=16:45")
    try:
        new_start = _clock_or_iso(start, charge.start_time) if start else charge.start_time
        new_end = _clock_or_iso(end, charge.end_time) if end else charge.end_time
    except ValueError:
        raise HTTPException(422, "Times must be HH:MM or ISO, e.g. 16:45 or 2026-09-08T16:45")
    if new_end <= new_start:
        raise HTTPException(422, "The end must be after the start.")
    was = {"start": charge.start_time.isoformat(timespec="minutes"),
           "end": charge.end_time.isoformat(timespec="minutes")}
    charge.start_time, charge.end_time = new_start, new_end
    charge.duration_min = round((new_end - new_start).total_seconds() / 60.0, 1)
    session.commit()
    return {"id": charge.id, "was": was,
            "start": new_start.isoformat(timespec="minutes"),
            "end": new_end.isoformat(timespec="minutes"),
            "duration_min": charge.duration_min}


@router.api_route("/charges/edit-type", methods=["GET", "POST"])
def edit_charge_type(
    charge_id: int = Query(..., alias="id", description="Charge row id"),
    charge_type: str = Query(..., description="AC or DC"),
    session: Session = Depends(get_session),
):
    """Correct one charging session's AC/DC label by hand.

    GET, like the other manual-correction endpoints (add-park-reading,
    add-car-reading, repair-arrivals) — something typed into a URL bar or
    tapped as a link on a phone, not a dashboard button yet, so it takes
    plain query params rather than a JSON body.

    _charge_close used to decide this from only the shadow's opening and
    most-recently-seen snapshots — and a DC session that opened and tapered
    off on the same generic DetailedChargeStateCharging an AC one uses,
    reporting DetailedChargeStateDCCharging only in the stretch between,
    could be filed AC if neither boundary record happened to be the DC one.
    Fixed going forward (the flag now accumulates across every snapshot the
    session saw), but a row already written under the old logic stays wrong
    until corrected — there is no raw telemetry left to re-derive it from,
    only this session's own finished, already-mislabelled record.

    Cost and price source are deliberately left alone, the same as
    edit-location: AC and DC often bill at different rates, but guessing
    which one applies here would trade a wrong label for a wrong price.
    Use /charges/edit-rate afterwards with the rate actually billed, if it
    needs correcting too.
    """
    charge_type = str(charge_type or "").strip().upper()
    if charge_type not in ("AC", "DC"):
        raise HTTPException(400, "'charge_type' must be 'AC' or 'DC'.")

    charge = session.get(Charge, charge_id)
    if charge is None:
        raise HTTPException(404, "Charge not found.")

    was = charge.charge_type or "AC"
    charge.charge_type = charge_type
    session.commit()
    return {"id": charge.id, "was": was, "charge_type": charge.charge_type}


@router.get("/pricing-prefs")
def get_pricing_prefs(session: Session = Depends(get_session)):
    """Current Public/Home/Office AC+DC rates and which source new charges
    default to — the Rates page reads this to populate its form."""
    settings = get_settings()
    return {
        "rates": pricing_prefs.get_rates(session, settings),
        "default_source": pricing_prefs.get_default_source(session),
        "match_radius_km": pricing_prefs.HOME_OFFICE_MATCH_RADIUS_KM,
        "updated_at": pricing_prefs.get_updated_at(session),
    }


@router.post("/pricing-prefs")
def save_pricing_prefs(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Save the Rates page. Only affects charges priced from now on — never
    retroactive (use the ✎ edit-rate button on a session to fix one already
    logged)."""
    raw_rates = payload.get("rates") or {}
    if not isinstance(raw_rates, dict):
        raise HTTPException(400, "'rates' must be an object.")
    rates: dict[str, float] = {}
    for key in ("public_ac", "public_dc", "home_ac", "home_dc", "office_ac", "office_dc"):
        if key not in raw_rates or raw_rates[key] in (None, ""):
            continue
        try:
            value = float(raw_rates[key])
        except (TypeError, ValueError):
            raise HTTPException(400, f"'{key}' must be a number.")
        # isfinite: "nan" parses, and is neither < 0 nor anything else —
        # saved, it made every charge priced from it cost NaN.
        if not math.isfinite(value) or value < 0:
            raise HTTPException(400, f"'{key}' must be >= 0.")
        rates[key] = value

    default_source = str(payload.get("default_source") or "public")
    if default_source not in pricing_prefs.SOURCES:
        raise HTTPException(400, "'default_source' must be 'public', 'home', or 'office'.")

    pricing_prefs.save(session, rates, default_source)
    settings = get_settings()
    return {
        "rates": pricing_prefs.get_rates(session, settings),
        "default_source": pricing_prefs.get_default_source(session),
        "updated_at": pricing_prefs.get_updated_at(session),
    }


def _profile_payload(session: Session) -> dict:
    return {
        "profile": pricing_prefs.get_profile(session),
        "min_kw": pricing_prefs.CONDO_DC_MIN_KW,
        "past_count": len(pricing_prefs.past_profile_candidates(session))
        if pricing_prefs.get_profile(session) else 0,
    }


@router.get("/charger-profile")
def get_charger_profile(session: Session = Depends(get_session)):
    """The saved Home charger profile (the condo's chargers), or
    null, plus how many past sessions it would tag."""
    return _profile_payload(session)


@router.post("/charger-profile")
def save_charger_profile(payload: dict = Body(default={}), session: Session = Depends(get_session)):
    """Save the Home charger profile: a name and an optional RM/kWh, nothing
    else. 'charge_id' (the card that was tapped) supplies the default rate —
    what that session was billed at — and that one session is tagged; every
    other past session waits for /charger-profile/apply-past."""
    name = str(payload.get("name") or "").strip()[:40]
    rate = payload.get("rate")
    charge = None
    if payload.get("charge_id") is not None:
        charge = session.get(Charge, payload.get("charge_id"))
        if charge is None:
            raise HTTPException(404, "Charge not found.")
    if rate in (None, ""):
        rate = pricing_prefs.charge_rate(charge) if charge is not None else None
    else:
        try:
            rate = float(rate)
        except (TypeError, ValueError):
            raise HTTPException(400, "'rate' must be a number.")
        if not math.isfinite(rate) or rate < 0:
            raise HTTPException(400, "'rate' must be >= 0.")
    profile = pricing_prefs.save_profile(session, name, rate)
    if charge is not None and not charge.is_free:
        pricing_prefs.tag_condo(session, get_settings(), charge, profile["name"])
    session.commit()
    return _profile_payload(session)


@router.delete("/charger-profile")
def delete_charger_profile(session: Session = Depends(get_session)):
    """Forget the profile. Sessions already tagged keep their tag."""
    pricing_prefs.clear_profile(session)
    return _profile_payload(session)


@router.post("/charger-profile/apply-past")
def apply_charger_profile_to_past(payload: dict = Body(default={}), session: Session = Depends(get_session)):
    """Tag past DC sessions at Home with the profile. Without
    {"confirm": true} it only previews the count. Changes the tag only
    (price source, profile name, DC label) - never energy, SoC, kWh, cost
    or location."""
    if pricing_prefs.get_profile(session) is None:
        raise HTTPException(409, "Save a charger profile first.")
    rows = pricing_prefs.past_profile_candidates(session)
    if payload.get("confirm") is not True:
        return {"preview": True, "count": len(rows), "ids": [c.id for c in rows]}
    return {"preview": False, "count": pricing_prefs.apply_to_past(session, get_settings())}


@router.get("/export")
def export_data(
    days: int = Query(730, ge=1, le=3650), session: Session = Depends(get_session)
):
    """Export stored drives & charges as JSON (re-importable via /api/import)."""
    vehicle = _first_vehicle(session)
    drives, charges = _window(session, vehicle.id, days)
    return {
        "vehicle": VehicleOut.model_validate(vehicle).model_dump(),
        "drives": [DriveOut.model_validate(d).model_dump() for d in drives],
        "charges": [ChargeOut.model_validate(c).model_dump() for c in charges],
    }


def _csv_text(headers, rows) -> str:
    """One CSV sheet as text — shared by the ZIP export and the per-section
    downloads so both quote/escape identically."""
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    w.writerows(rows)
    return buf.getvalue()


def _battery_readings_csv(session: Session, vehicle_id: int) -> str:
    """Every battery reading for one car, as its own sheet.

    These are not derived and they are not recoverable. Tesla's own data
    export has no such granularity, so if this table goes, the parked-drain
    evidence, the Sentry history and the battery-health trend go with it — and
    the fits that read them fall back to a whole-history average with nothing
    to say which parks were armed.

    Under analysis/ so the importer skips it (see importer._is_junk): this is
    a record to keep, not rows to re-import, and the import path only knows
    how to make drives and charges anyway.
    """
    rows = session.execute(
        select(BatteryReading.ts, BatteryReading.soc, BatteryReading.range_km,
               BatteryReading.odo_km, BatteryReading.sentry_mode,
               BatteryReading.sentry_state, BatteryReading.climate_on,
               BatteryReading.cabin_overheat_protection,
               BatteryReading.cabin_overheat_protection_actively_cooling)
        .where(BatteryReading.vehicle_id == vehicle_id)
        .order_by(BatteryReading.ts)).all()
    return _csv_text(
        ["ts", "soc", "range_km", "odo_km", "sentry_mode", "sentry_state",
         "climate_on", "cabin_overheat_protection",
         "cabin_overheat_protection_actively_cooling"],
        [[r.ts.isoformat(sep=" ", timespec="seconds") if r.ts else "",
          r.soc, r.range_km, r.odo_km, r.sentry_mode, r.sentry_state or "",
          r.climate_on, r.cabin_overheat_protection or "",
          r.cabin_overheat_protection_actively_cooling]
         for r in rows])


def _build_export_zip(drives: list[Drive], charges: list[Charge],
                      extras: dict[str, str] | None = None) -> bytes:
    """The drives.csv + charges.csv ZIP bytes, shared by the download
    endpoint and the backup webhook so both produce an identically
    re-importable archive.

    ``extras`` adds further ``{filename: csv_text}`` sheets alongside those
    two — the dashboard's full export uses it to ship the analysis sections
    (battery readings, per-section breakdowns, ...) in the same archive,
    while the backup webhook keeps to the lean re-importable pair. Callers
    put those under ``analysis/``, which the importer skips (see
    importer._is_junk) so re-importing this ZIP restores the raw rows without
    the derived sheets double-counting them.
    """
    import io
    import zipfile

    sheet = _csv_text
    ts = lambda t: t.isoformat(sep=" ", timespec="minutes")  # noqa: E731
    drives_csv = sheet(
        # start/end_coords are the raw fixes each trip's boundary was actually
        # recorded at, kept alongside the resolved names — without them an
        # export can't answer "did this trip really start where it says", which
        # is the only way to tell a wrong *label* from a genuinely misplaced
        # split point between two consecutive trips.
        ["start_time", "end_time", "distance_km", "duration_min", "start_soc",
         "end_soc", "energy_used_kwh", "avg_speed_kmh", "max_speed_kmh",
         "outside_temp_c", "start_location", "end_location",
         "start_coords", "end_coords"],
        [[ts(d.start_time), ts(d.end_time), d.distance_km, d.duration_min,
          d.start_soc, d.end_soc, d.energy_used_kwh, d.avg_speed_kmh,
          d.max_speed_kmh, d.outside_temp_c, d.start_location, d.end_location,
          d.start_coords, d.end_coords]
         for d in drives],
    )
    charges_csv = sheet(
        ["start_time", "end_time", "duration_min", "start_soc", "end_soc",
         "energy_added_kwh", "charge_type", "max_power_kw", "location",
         "cost", "outside_temp_c", "is_free"],
        # is_free last, so an older reader that stops at outside_temp_c still
        # parses the rest; without it a free charge came back priced.
        [[ts(c.start_time), ts(c.end_time), c.duration_min, c.start_soc,
          c.end_soc, c.energy_added_kwh, c.charge_type, c.max_power_kw,
          c.location, c.cost, c.outside_temp_c, bool(c.is_free)] for c in charges],
    )

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("drives.csv", drives_csv)
        z.writestr("charges.csv", charges_csv)
        for fname, text in (extras or {}).items():
            z.writestr(fname, text)
    return zbuf.getvalue()


# Every exportable dashboard section: key -> (filename stem, human label).
# The per-section download buttons and the full export's extra sheets both
# read from this one table, so a section can never appear in one and not the
# other.
EXPORT_SECTIONS: dict[str, tuple[str, str]] = {
    # Stems must not collide with the raw drives.csv / charges.csv sheets the
    # ZIP always carries — these are the analysed views, not the raw tables.
    "kpis": ("summary-kpis", "Summary KPIs"),
    "trips": ("recent-trips", "Recent trips"),
    "charges": ("recent-charges", "Recent charges"),
    "routes": ("top-routes", "Top routes"),
    "speed": ("distance-by-speed", "Distance by speed band"),
    "hours": ("trips-by-hour", "Trips by hour"),
    "efficiency": ("efficiency-by-temp", "Efficiency vs temperature"),
    "eff-trend": ("efficiency-trend", "Efficiency trend"),
    "charging": ("charging-ac-dc", "Charging AC vs DC"),
    "soc-target": ("charge-targets", "Charge target (end SoC)"),
    "battery": ("battery-health", "Battery health"),
    "tips": ("recommendations", "Assessment & recommendations"),
}


def _section_csv(name: str, data: dict) -> str | None:
    """One dashboard section rendered as CSV, built from the same ``/api/summary``
    payload the dashboard draws from — so an export always matches exactly what
    was on screen for that window. None for an unknown section."""
    drv = data.get("driving") or {}
    chg = data.get("charging") or {}
    eff = data.get("efficiency") or {}
    bat = data.get("battery") or {}
    cur = data.get("currency") or ""

    if name == "kpis":
        rows = [
            ["Window", data.get("window_label") or f"{data.get('window_days')} days"],
            ["Distance (km)", drv.get("total_distance_km")],
            ["Drives", drv.get("total_drives")],
            ["Avg efficiency (Wh/km)", eff.get("avg_efficiency_wh_per_km")],
            ["Energy used (kWh)", drv.get("total_energy_used_kwh")],
            ["Avg speed (km/h)", drv.get("avg_speed_kmh")],
            [f"Driving cost ({cur})", drv.get("total_cost")],
            [f"Cost per km ({cur})", drv.get("cost_per_km")],
            ["Eco score", drv.get("eco_score")],
            ["Eco grade", drv.get("eco_grade")],
            ["Energy charged (kWh)", chg.get("total_energy_kwh")],
            [f"Charging cost ({cur})", chg.get("total_cost")],
            ["Battery health (%)", bat.get("health_pct")],
            ["Degradation (%)", bat.get("degradation_pct")],
        ]
        return _csv_text(["metric", "value"], [r for r in rows if r[1] is not None])

    if name == "trips":
        trips = drv.get("recent_trips") or []
        return _csv_text(
            ["start_time", "end_time", "route", "distance_km", "duration_min",
             "avg_speed_kmh", "max_speed_kmh", "energy_kwh", "wh_per_km",
             "soc_used_pct", "cost", "tag", "conditions", "eco_score"],
            [[t.get("start_time"), t.get("end_time"), t.get("route"),
              t.get("distance_km"), t.get("duration_min"), t.get("avg_speed_kmh"),
              t.get("max_speed_kmh"), t.get("energy_kwh"), t.get("wh_per_km"),
              t.get("soc_used_pct"), t.get("cost"), t.get("tag"),
              t.get("conditions"), t.get("eco_score")] for t in trips])

    if name == "charges":
        rows = chg.get("recent_charges") or []
        return _csv_text(
            ["start_time", "end_time", "location", "charge_type", "energy_added_kwh",
             "duration_min", "start_soc", "end_soc", "max_power_kw", "cost",
             "rate_per_kwh"],
            [[c.get("start_time"), c.get("end_time"), c.get("location"),
              c.get("charge_type"), c.get("energy_added_kwh"), c.get("duration_min"),
              c.get("start_soc"), c.get("end_soc"), c.get("max_power_kw"),
              c.get("cost"), c.get("rate_per_kwh")] for c in rows])

    if name == "routes":
        return _csv_text(["route", "trips"],
                         [[r[0], r[1]] for r in (drv.get("top_routes") or [])])

    if name == "speed":
        band = drv.get("distance_by_speed_band") or {}
        return _csv_text(["speed_band_kmh", "distance_km"], list(band.items()))

    if name == "hours":
        return _csv_text(["hour", "trips"],
                         list((drv.get("trips_by_hour") or {}).items()))

    if name == "efficiency":
        by_temp = eff.get("efficiency_by_temp") or {}
        return _csv_text(
            ["temp_band_c", "wh_per_km", "trips", "avg_speed_kmh"],
            [[k, v.get("wh_per_km"), v.get("n"), v.get("avg_speed_kmh")]
             for k, v in by_temp.items()])

    if name == "eff-trend":
        weekly = eff.get("weekly_efficiency") or {}
        daily = eff.get("daily_efficiency") or {}
        rows = [["weekly", k, v] for k, v in weekly.items()]
        rows += [["daily", k, v] for k, v in daily.items()]
        return _csv_text(["series", "period", "wh_per_km"], rows)

    if name == "charging":
        rows = [
            ["AC energy (kWh)", chg.get("ac_energy_kwh")],
            ["DC energy (kWh)", chg.get("dc_energy_kwh")],
            ["DC share (%)", chg.get("dc_energy_share_pct")],
            [f"AC cost ({cur})", chg.get("ac_cost")],
            [f"DC cost ({cur})", chg.get("dc_cost")],
            ["Sessions", chg.get("total_sessions")],
            [f"Avg cost per kWh ({cur})", chg.get("avg_cost_per_kwh")],
        ]
        rows = [r for r in rows if r[1] is not None]
        rows += [[f"Charges started at {h}:00", n]
                 for h, n in (chg.get("charges_by_hour") or {}).items() if n]
        return _csv_text(["metric", "value"], rows)

    if name == "soc-target":
        return _csv_text(["end_soc_pct", "charges"],
                         list((chg.get("end_soc_targets") or {}).items()))

    if name == "battery":
        rows = [
            ["Health (%)", bat.get("health_pct")],
            ["Degradation (%)", bat.get("degradation_pct")],
            ["Estimated full range (km)", bat.get("est_full_range_km")],
            ["Reference (km)", bat.get("reference_km")],
            ["Reference basis", bat.get("reference")],
            ["Readings", bat.get("n_readings")],
            ["Odometer (km)", bat.get("current_odo_km")],
            ["Fleet degradation (%)", bat.get("fleet_degradation_pct")],
            ["vs fleet (pt)", bat.get("vs_fleet_pct")],
        ]
        rows = [r for r in rows if r[1] is not None]
        rows += [[f"Trend {p.get('month')} (km)", p.get("full_range_km")]
                 for p in (bat.get("trend") or [])]
        return _csv_text(["metric", "value"], rows)

    if name == "tips":
        recs = (data.get("assessment") or {}).get("recommendations") \
            or data.get("recommendations") or []
        return _csv_text(
            ["priority", "category", "title", "detail", "estimated_saving",
             "saving_kwh", "saving_cost"],
            [[r.get("priority"), r.get("category"), r.get("title"), r.get("detail"),
              r.get("estimated_saving"), r.get("saving_kwh"), r.get("saving_cost")]
             for r in recs])

    return None


@router.get("/export/csv")
def export_csv(
    days: int = Query(3650, ge=1, le=3650),
    since_charge: bool = Query(False),
    current_drive: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Download the whole dashboard as a ZIP of CSVs.

    drives.csv + charges.csv are the raw, re-importable pair; alongside them
    every analysis section the dashboard shows (KPIs, top routes, speed bands,
    efficiency, charging, battery health, recommendations, ...) is written as
    its own sheet, so the archive is a complete extract rather than just the
    two raw tables. Defaults to everything; pass ``days``, ``since_charge`` or
    ``current_drive`` to export only the currently viewed window.
    """

    from fastapi.responses import Response

    vehicle = _first_vehicle(session)
    since = None
    label = "all"
    if current_drive:
        # From the stream, so the export covers the same journey the dashboard
        # is showing rather than whatever the last poll happened to hold.
        open_trip, _ = _live_from_stream(session, vehicle.vin)
        if open_trip:
            from .. import sync as sync_mod

            since = datetime.fromtimestamp(open_trip["ts"], sync_mod.MYT).replace(tzinfo=None)
        else:
            since = session.scalar(
                select(func.max(Drive.start_time)).where(Drive.vehicle_id == vehicle.id)
            )
        if since is not None:
            label = "current-drive"
    elif since_charge:
        last_end = session.scalar(
            select(func.max(Charge.end_time)).where(Charge.vehicle_id == vehicle.id)
        )
        if last_end is not None:
            since = last_end
            label = "since-charge"
    elif days < 3650:
        label = f"{days}d"
    drives, charges = _window(session, vehicle.id, days, since=since)

    # Every analysis section as its own sheet, from the same payload the
    # dashboard renders — so the archive matches what was on screen.
    extras: dict[str, str] = {}
    try:
        data = summary(days=days, since_charge=since_charge,
                       current_drive=current_drive, trips_limit=500, session=session)
        for key, (stem, _label) in EXPORT_SECTIONS.items():
            text = _section_csv(key, data)
            if text:
                # Under analysis/ so the importer ignores them on re-import.
                extras[f"analysis/{stem}.csv"] = text
    except Exception:  # noqa: BLE001 — a section failing must never block the
        # raw drives/charges export, which is the part people re-import.
        extras = {}

    zip_bytes = _build_export_zip(drives, charges, extras)
    name = f"ev-analyzer-{vehicle.vin[-6:]}-{label}.zip"
    return Response(
        zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/export/section")
def export_section(
    name: str = Query(..., min_length=1),
    days: int = Query(90, ge=1, le=730),
    since_charge: bool = Query(False),
    current_drive: bool = Query(False),
    session: Session = Depends(get_session),
):
    """One dashboard section as a single CSV — the per-card download buttons.

    Uses the same window parameters as /api/summary so a section exports
    exactly the rows currently on screen.
    """
    from fastapi.responses import Response

    if name not in EXPORT_SECTIONS:
        raise HTTPException(404, f"Unknown export section “{name}”.")
    data = summary(days=days, since_charge=since_charge,
                   current_drive=current_drive, trips_limit=500, session=session)
    text = _section_csv(name, data)
    if text is None:
        raise HTTPException(404, f"Unknown export section “{name}”.")
    stem = EXPORT_SECTIONS[name][0]
    vehicle = _first_vehicle(session)
    window = ("current-drive" if current_drive else
              "since-charge" if since_charge else f"{days}d")
    filename = f"ev-analyzer-{vehicle.vin[-6:]}-{stem}-{window}.csv"
    return Response(
        text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/backup")
def backup_now(session: Session = Depends(get_session)):
    """POST the full-history export ZIP to the configured backup webhook.

    Cron-callable the same way /api/sync is (the sync_key query param passes
    the passcode gate) — call this on whatever schedule you want a backup
    (daily/weekly) from the same external cron that already hits /api/sync.
    No internal scheduling: every call sends a fresh full backup, so the
    calling cron's own interval is the backup interval.
    """
    settings = get_settings()
    url = settings.backup_webhook_url.strip()
    if not url:
        raise HTTPException(400, "No BACKUP_WEBHOOK_URL configured.")

    vehicle = _first_vehicle(session)
    drives, charges = _window(session, vehicle.id, days=3650)
    # Readings travel with it now. The lean pair was the right archive while
    # polling wrote everything and these were a convenience; they are the
    # parked-drain evidence and the Sentry history since, and nothing can
    # regenerate them — so a backup without them restores a car that has
    # forgotten how much it draws while it sits.
    extras = {}
    try:
        readings_csv = _battery_readings_csv(session, vehicle.id)
        if readings_csv:
            extras["analysis/battery-readings.csv"] = readings_csv
    except Exception:  # noqa: BLE001 — a backup missing one sheet beats no
        # backup at all, which is what raising here would produce.
        extras = {}
    zip_bytes = _build_export_zip(drives, charges, extras)
    name = f"ev-analyzer-{vehicle.vin[-6:]}-backup.zip"

    try:
        resp = httpx.post(
            url, content=zip_bytes,
            headers={"Content-Type": "application/zip",
                    "Content-Disposition": f'attachment; filename="{name}"'},
            timeout=30.0,
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Backup webhook delivery failed: {exc}") from exc

    return {
        "sent": True, "bytes": len(zip_bytes),
        "drives": len(drives), "charges": len(charges),
        "webhook_status": resp.status_code,
    }


def _monthly_report_payload(session: Session, vehicle: Vehicle, settings, days: int) -> dict:
    """Driving/charging/efficiency summary for the last ``days`` days, plus a
    plain-text rendering — Slack and Discord incoming webhooks both read a
    top-level "text" field directly, so the same payload works untouched
    there while still carrying the structured figures for anything else."""
    capacity_kwh, _ = _usable_capacity(session, vehicle, settings)
    drives, charges = _window(session, vehicle.id, days)
    price_fn = tariff.price_fn_from_settings(settings)
    trip_costs = _trip_cost_map(session, vehicle.id)
    driving = driving_analysis.analyze(
        drives, settings.rated_wh_per_km, capacity_kwh, price_fn, charges=charges,
        trip_costs=trip_costs,
        vampire_rate_history=_full_history(session, vehicle.id),
        vampire_place_rates=_place_parked_rates(session),
        vampire_readings=_parked_readings(session, vehicle.id),
        vampire_frozen=_frozen_rates(session))
    charging = charging_analysis.analyze(charges, drives)
    efficiency = efficiency_analysis.analyze(drives, settings.rated_wh_per_km)
    cur = settings.currency

    lines = [f"📊 {vehicle.name} — last {days} days"]
    if driving.get("available"):
        lines.append(
            f"🚗 {driving['total_distance_km']} km over {driving['total_drives']} drives "
            f"({driving['total_duration_h']} h)"
        )
        if driving.get("total_cost") is not None:
            lines.append(f"💵 {cur} {driving['total_cost']} in driving energy cost")
    else:
        lines.append("🚗 No drives logged in this period.")
    if efficiency.get("available") and efficiency.get("avg_efficiency_wh_per_km"):
        vs = efficiency["vs_rated_pct"]
        lines.append(
            f"📈 {efficiency['avg_efficiency_wh_per_km']} Wh/km "
            f"({'+' if vs >= 0 else ''}{vs}% vs rated)"
        )
    if charging.get("available"):
        lines.append(
            f"⚡ {charging['total_energy_kwh']} kWh charged across "
            f"{charging['total_sessions']} sessions — {cur} {charging['total_cost']}"
        )
    else:
        lines.append("⚡ No charging sessions logged in this period.")

    # Data-driven narrative: this period vs the equal-length one immediately
    # before it, so "you drove more/less than usual" is a real comparison
    # instead of a stats table with no context.
    now = sync_mod.now_local()   # MYT wall-clock, to match stored start_time
    since = now - timedelta(days=days)
    prev_since = since - timedelta(days=days)
    prev_drives, prev_charges = _window(session, vehicle.id, days, since=prev_since, until=since)
    prev_driving = driving_analysis.analyze(
        prev_drives, settings.rated_wh_per_km, capacity_kwh, price_fn, charges=prev_charges,
        trip_costs=trip_costs,
        vampire_rate_history=_full_history(session, vehicle.id),
        vampire_place_rates=_place_parked_rates(session),
        vampire_readings=_parked_readings(session, vehicle.id),
        vampire_frozen=_frozen_rates(session))
    prev_charging = charging_analysis.analyze(prev_charges, prev_drives)
    prev_efficiency = efficiency_analysis.analyze(prev_drives, settings.rated_wh_per_km)
    narrative_lines = narrative_engine.build(
        {"driving": driving, "charging": charging, "efficiency": efficiency},
        {"driving": prev_driving, "charging": prev_charging, "efficiency": prev_efficiency},
        cur,
    )

    return {
        "text": "\n".join(lines) + "\n\n📝 " + " ".join(narrative_lines),
        "narrative": narrative_lines,
        "vehicle": vehicle.name,
        "period_days": days,
        "driving": driving,
        "charging": charging,
        "efficiency": efficiency,
    }


@router.get("/reports/monthly")
def monthly_report(days: int = Query(30, ge=1, le=365), session: Session = Depends(get_session)):
    """POST a driving/charging/efficiency summary to the configured report
    webhook — cron-callable the same way /api/sync and /api/backup are (the
    sync_key query param passes the passcode gate). No internal scheduling:
    call this on whatever schedule you want the report at (monthly is the
    intended use — see README) from the same external cron that already
    hits /api/sync; ``days`` controls how far back each report looks.
    """
    settings = get_settings()
    url = settings.report_webhook_url.strip()
    if not url:
        raise HTTPException(400, "No REPORT_WEBHOOK_URL configured.")

    vehicle = _first_vehicle(session)
    payload = _monthly_report_payload(session, vehicle, settings, days)

    try:
        resp = httpx.post(url, json=payload, timeout=15.0)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Report webhook delivery failed: {exc}") from exc

    return {"sent": True, "webhook_status": resp.status_code, "period_days": days}


def _standby_longest(session: Session, vehicle: Vehicle, drives, charges,
                     capacity_kwh: float, price_fn,
                     since: datetime | None = None) -> dict | None:
    """The single biggest recent parked-drain event, for the standby alert:
    the charge-free gap that lost the most kWh, with its %/kWh/hours, the
    likely inducer, and a cost. None when there's no material parked drain.
    ``since`` limits it to gaps that ended after that moment — applied BEFORE
    the biggest is picked, so an old large gap cannot hide a fresh one."""
    vd = driving_analysis.vampire_drain(
        drives, charges, capacity_kwh,
        rate_history=_full_history(session, vehicle.id),
        place_rates=_place_parked_rates(session),
        readings=_parked_readings(session, vehicle.id),
        frozen=_frozen_rates(session))
    gaps = vd.get("gap_list") or []
    if since is not None:
        gaps = [g for g in gaps if (g.get("end") or "") >= since.isoformat(timespec="seconds")]
    if not gaps:
        return None
    top = max(gaps, key=lambda g: g.get("kwh", 0.0))
    if not top.get("kwh"):
        return None
    inducer = _idle_inducer(session, vehicle.id, top["start"], top["end"])
    rate = price_fn(datetime.fromisoformat(top["end"])) if price_fn else None
    return {
        "kwh": top["kwh"], "pct": top.get("pct", 0.0), "hours": top.get("hours", 0.0),
        "end": top["end"], "inducer": inducer,
        "cost": round(top["kwh"] * rate, 2) if rate else None,
    }


# GET *and* POST: the other cron endpoints (/api/sync, /api/reports/monthly)
# are GET so an external cron — or a browser address bar, for a quick test —
# can hit them without configuring a request method. Accept both here for the
# same ergonomics; the de-dup below keeps a stray GET from re-notifying.
@router.api_route("/alerts/check", methods=["GET", "POST"])
def alerts_check(days: int = Query(30, ge=7, le=90),
                 session: Session = Depends(get_session)):
    """Evaluate proactive alerts and push any that fire — cron-callable the
    same way /api/sync and /api/reports/monthly are (the sync_key query param
    passes the passcode gate). Meant to run daily. De-duplicates internally,
    so calling it more often is harmless: a standing condition is re-sent only
    when it changes or after a cooldown (see alerts.py). ``days`` is the window
    each trend compares against the equal-length window before it."""
    now = sync_mod.now_local()   # MYT wall-clock, to match stored start_time
    vehicle = _first_vehicle(session)
    settings = get_settings()
    capacity_kwh, _ = _usable_capacity(session, vehicle, settings)
    price_fn = tariff.price_fn_from_settings(settings)

    cur_since = now - timedelta(days=days)
    prev_since = cur_since - timedelta(days=days)
    drives, charges = _window(session, vehicle.id, days)
    prev_drives, _ = _window(session, vehicle.id, days, since=prev_since, until=cur_since)
    efficiency = efficiency_analysis.analyze(drives, settings.rated_wh_per_km)
    prev_efficiency = efficiency_analysis.analyze(prev_drives, settings.rated_wh_per_km)

    readings = _newest_readings(
        session, vehicle.id,
        (BatteryReading.soc, BatteryReading.range_km,
         BatteryReading.ts, BatteryReading.odo_km))
    vin_info = vin_mod.decode(vehicle.vin)
    spec_km = settings.battery_new_range_km or battery_analysis.new_range_for(
        vehicle.model, vehicle.trim, year=vin_info.get("year"))
    battery = battery_analysis.analyze(
        [{"soc": s, "range_km": r, "ts": t, "odo_km": o} for s, r, t, o in readings],
        new_range_km=spec_km)

    records = session.scalars(
        select(ServiceRecord).where(ServiceRecord.vehicle_id == vehicle.id)).all()
    current_odo = session.scalar(
        select(func.max(BatteryReading.odo_km)).where(BatteryReading.vehicle_id == vehicle.id))
    service_rows = service_analysis.due_status(
        [{"type": r.type, "date": r.date, "odo_km": r.odo_km} for r in records],
        current_odo_km=current_odo, now=now)

    candidates = alerts.evaluate(
        now=now, efficiency=efficiency, prev_efficiency=prev_efficiency,
        battery=battery, service_rows=service_rows,
        standby_longest=_standby_longest(
            session, vehicle, drives, charges, capacity_kwh, price_fn,
            since=now - timedelta(days=alerts.STANDBY_ALERT_MAX_AGE_DAYS)),
        currency=settings.currency,
    )
    sent = alerts.dispatch(
        session, candidates,
        notify=lambda title, body, tag: notifications.notify(session, title, body, tag),
        now=now,
    )
    return {"fired": [c["key"] for c in candidates], "sent": sent}


@router.get("/plan/route")
def plan_route(to: str = Query(..., min_length=1),
               depart: str = Query("", description="HH:MM local; next occurrence is used"),
               session: Session = Depends(get_session)):
    """Resolve a typed destination to a driving distance for the Trip Planner.

    Origin is where the car is now — its last parked location (the most recent
    trip's end point) — falling back to a Place named "Home" if there are no
    trips yet. Destination is geocoded (Google when a key is set, else OSM);
    distance is Google Directions driving distance when available, else a
    straight-line estimate scaled for real roads. ``method`` says which, so the
    planner can label a rough estimate honestly."""
    dest = _forward_geocode(to)
    if not dest:
        raise HTTPException(404, f"Couldn't find a place matching “{to}”.")
    dest_lat, dest_lon, dest_label = dest
    dest_coords = f"{dest_lat}, {dest_lon}"

    vehicle = _first_vehicle(session)
    last_drive = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.end_coords != "")
        .order_by(Drive.start_time.desc()).limit(1)
    ).first()
    origin_coords = last_drive.end_coords if last_drive else None
    origin_label = (last_drive.end_location or "last parked location") if last_drive else None
    if not origin_coords:
        home = session.scalars(
            select(Place).where(func.lower(Place.name) == "home")).first()
        if home:
            origin_coords, origin_label = f"{home.lat}, {home.lon}", "Home"
    if not origin_coords:
        raise HTTPException(
            409, "No known starting point yet — log a trip or add a Home place first, "
                 "or just type the distance in the planner.")

    # A departure time asks Google for its traffic prediction. Google's own
    # clock is UTC-based epoch seconds and it rejects a departure in the past,
    # so an HH:MM that's already gone today is read as tomorrow.
    #
    # The HH:MM is the *driver's* wall clock (the planner's "Leaving" field),
    # which is what makes both steps below timezone-sensitive: building the
    # datetime on datetime.now() dated it by the server's clock, and
    # .timestamp() then read it back as the server's zone too. Nothing pins
    # the server to MYT, so on the deployed host an 18:00 departure reached
    # Google as 02:00 the next morning — a peak-hour trip priced off
    # dead-of-night traffic, and optimistically, since app.js prefers the
    # traffic basis over the (correctly zoned) departure-hour history one.
    # Both steps go through the MYT helpers now.
    depart_epoch = None
    hhmm = (depart or "").strip()
    if hhmm:
        try:
            hh, mm = (int(p) for p in hhmm.split(":", 1))
            now = sync_mod.now_local()
            when = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if when <= now:
                when += timedelta(days=1)
            depart_epoch = int(sync_mod.to_epoch(when))
        except (ValueError, TypeError):
            depart_epoch = None

    result = _driving_distance_km(origin_coords, dest_coords, depart_epoch)
    if result is None:
        raise HTTPException(502, "Couldn't work out the distance to there.")
    km, method, traffic_kmh = result
    # What this direction of this route has actually cost, when it's been
    # driven enough times. Every other basis the planner has is an average
    # over other roads — this one is the road itself, which is also the only
    # thing that prices the climb, since a route's elevation cancels out of
    # any figure that pools both directions (see driving.route_asymmetry).
    route_eff = None
    if last_drive is not None:
        _dest_place, dest_area = _place_and_area(dest_coords, session)
        past = session.scalars(
            select(Drive).where(Drive.vehicle_id == vehicle.id)
        ).all()
        route_eff = driving_analysis.direction_wh_per_km(
            list(past), last_drive.end_area or last_drive.end_location, dest_area)
    return {
        "km": km, "method": method,
        "origin_label": origin_label, "dest_label": dest_label,
        "dest_coords": dest_coords,
        # None unless this direction has enough history of its own; the
        # planner keeps its broader basis rather than trading down to a
        # thinner measurement.
        "route_wh_per_km": route_eff["wh_per_km"] if route_eff else None,
        "route_trips": route_eff["n"] if route_eff else None,
        # Google's predicted average speed for this route at this departure —
        # the planner converts it to Wh/km through the driver's OWN measured
        # speed/efficiency slope. None when no departure was given, no key is
        # set, or Google returned no traffic estimate.
        "traffic_kmh": traffic_kmh,
    }


# --- Web push notifications -------------------------------------------------


def _google_map(session: Session) -> tuple[str, str, str]:
    """(key, map id, where the key came from: "app", "server" or "")."""
    env = (get_settings().google_maps_key or "").strip()
    try:
        own = _json_mod.loads(state.get(session, state.GOOGLE_MAP_KEY) or "null")
    except ValueError:
        own = None
    if isinstance(own, dict):
        key = str(own.get("key") or "")
        return key or env, str(own.get("map_id") or ""), "app" if key else "server" if env else ""
    return env, (get_settings().google_maps_map_id or "").strip(), "server" if env else ""


@router.get("/map-key")
def map_key(session: Session = Depends(get_session)) -> dict:
    """What the Google map form shows: the key's last 4 characters only."""
    key, map_id, source = _google_map(session)
    return {"set": bool(key), "ends": key[-4:], "map_id": map_id, "source": source,
            "in_app": bool(state.get(session, state.GOOGLE_MAP_KEY))}


@router.post("/map-key")
def map_key_save(payload: dict = Body(...), session: Session = Depends(get_session)) -> dict:
    """Keep a Google Maps key and Map ID typed in the app, used at once. A blank
    key keeps the one there is; {"remove": true} goes back to the server's own
    setting, or to the Saver map."""
    if payload.get("remove") is True:
        state.put(session, state.GOOGLE_MAP_KEY, "")
        session.commit()
        return map_key(session)
    key = re.sub(r"\s", "", str(payload.get("key") or ""))
    map_id = re.sub(r"\s", "", str(payload.get("map_id") or ""))
    if key and not re.fullmatch(r"AIza[A-Za-z0-9_-]{20,80}", key):
        raise HTTPException(400, "That does not look like a Google key. It starts with AIza.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{0,64}", map_id):
        raise HTTPException(400, "That does not look like a Map ID.")
    now, _, source = _google_map(session)
    if not key and not now:
        raise HTTPException(400, "Paste the Google key first.")
    state.put(session, state.GOOGLE_MAP_KEY,
              _json_mod.dumps({"key": key or (now if source == "app" else ""), "map_id": map_id}))
    session.commit()
    return map_key(session)


@router.get("/map-config")
def map_config(session: Session = Depends(get_session)):
    """What the Live page's map is drawn with: the Google Maps key when one is
    set (a browser key, restricted to this site in Google Cloud, so it is
    public by design), else none and the page uses CARTO's tiles."""
    key, map_id, _ = _google_map(session)
    carto = (get_settings().carto_key or "").strip()
    return {"google_key": key or None, "traffic": bool(key),
            "map_id": (map_id or None) if key else None, "heading_up": bool(key and map_id),
            # The backup map's tiles: CARTO's dark ones with a key, else
            # OpenStreetMap's, darkened on the page.
            "carto_key": carto or None}


@router.get("/push/vapid-public-key")
def push_vapid_public_key():
    """The VAPID application server key the browser needs to call
    PushManager.subscribe(). 404 (not just an empty value) when push isn't
    configured, so the frontend can cleanly hide the "Enable notifications"
    control rather than offer a subscribe button that would fail."""
    key = notifications.public_key_b64()
    if not key:
        raise HTTPException(404, "Push notifications aren't configured on this server.")
    return {"key": key}


@router.post("/push/subscribe")
def push_subscribe(payload: dict = Body(...), session: Session = Depends(get_session)):
    """Register a browser's push subscription. Body matches the browser's
    own PushSubscription.toJSON() shape: {endpoint, keys: {p256dh, auth}}."""
    if not notifications.enabled():
        raise HTTPException(404, "Push notifications aren't configured on this server.")
    endpoint = payload.get("endpoint")
    keys = payload.get("keys") or {}
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        raise HTTPException(400, "Malformed subscription payload.")
    notifications.subscribe(session, endpoint, keys["p256dh"], keys["auth"])
    return {"subscribed": True}


@router.post("/push/unsubscribe")
def push_unsubscribe(payload: dict = Body(...), session: Session = Depends(get_session)):
    endpoint = payload.get("endpoint")
    if endpoint:
        notifications.unsubscribe(session, endpoint)
    return {"unsubscribed": True}


@router.api_route("/push/test", methods=["GET", "POST"])
def push_test(session: Session = Depends(get_session)):
    """Send a test notification through every configured channel.

    GET as well as POST, and no longer refused when web push is unconfigured.
    This is the "does an alert actually reach my phone" check, and the person
    running it is on a phone where the address bar is the only way to issue a
    request — so POST-only made it unreachable by the person who needs it.
    Gating it on push alone was wrong for the same reason: notify() also
    reaches Telegram and the event webhook, and someone using those has no
    other way to find out whether they work before an alarm depends on it.
    """
    settings = get_settings()
    channels = {
        "push": notifications.enabled(),
        "telegram": bool(settings.telegram_bot_token.strip()
                         and settings.telegram_chat_id.strip()),
        "webhook": bool(settings.event_webhook_url.strip()),
    }
    if not any(channels.values()):
        raise HTTPException(
            404, "No notification channel is configured — set TELEGRAM_BOT_TOKEN "
                 "and TELEGRAM_CHAT_ID, EVENT_WEBHOOK_URL, or the VAPID keys.")
    sent = notifications.notify(
        session,
        "EV Analyzer",
        "Test notification — if you can see this, alerts are working. 🎉",
        "test",
    )
    # sent counts push subscriptions only, so report what was attempted too —
    # otherwise a working Telegram setup reads as {"sent": 0} and looks broken.
    return {"sent": sent, "channels_configured": channels}


def _settings_shown(session: Session) -> dict:
    from .. import car_extras, one_server

    s, used = get_settings(), car_extras.usage(session)
    n = used.get("n", 0) + _readings["n"]
    token = s.telegram_bot_token.strip()
    return {"telegram": {"token_ends": token[-4:], "chat_id": s.telegram_chat_id.strip(),
                         "on": bool(token and s.telegram_chat_id.strip())},
            "low_soc_notify_pct": s.low_soc_notify_pct,
            "sentry_drain_notify_pct": s.sentry_drain_notify_pct,
            "charge_soon_min": s.charge_soon_min,
            # Switching needs the server's own tools: absent where it cannot.
            "extras": one_server.extras_on(),
            "usage": {"readings": n, "usd": round(n / car_extras.READINGS_PER_USD, 2), "since": used.get("from"),
                      "free_usd": car_extras.FREE_USD} if n else None,
            "push": notifications.enabled()}


@router.get("/settings")
def settings_shown(session: Session = Depends(get_session)) -> dict:
    """What the Settings form shows. Of the Telegram token, only its end."""
    return _settings_shown(session)


@router.post("/settings")
def settings_save(payload: dict = Body(...), session: Session = Depends(get_session)) -> dict:
    """Keep settings typed in the app (app/app_settings.py), used at once."""
    from .. import app_settings

    try:
        app_settings.save(session, payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _settings_shown(session)


@router.post("/settings/telegram-test")
def settings_telegram_test(session: Session = Depends(get_session)) -> dict:
    """Send one message to Telegram alone, and say whether Telegram took it."""
    if not _settings_shown(session)["telegram"]["on"]:
        raise HTTPException(400, "Telegram is not set up yet.")
    if not notifications.send_telegram("EV Analyzer", "Test message: your alerts reach Telegram. 🎉"):
        raise HTTPException(502, "Telegram did not take the message. Open your bot in Telegram, tap Start, and try again.")
    return {"sent": True}


@router.get("/telegram/chat-id")
def telegram_chat_id():
    """Look up the Telegram chat ID for the configured bot.

    Telegram's own answer to "which chat should I send to" is to fetch
    api.telegram.org/bot<TOKEN>/getUpdates yourself. That is fine at a
    keyboard and miserable on a phone: the token is ~46 characters, one
    autocorrected capital or a missing "bot" prefix returns a bare 404 that
    names no cause, and the token ends up in browser history either way.

    So do it here instead. The token is already on the server; this reads
    the pending updates and reports just the chat IDs seen, leaving the
    caller to paste a 10-digit number rather than a secret. Setup order is
    then: TELEGRAM_BOT_TOKEN first, this endpoint, TELEGRAM_CHAT_ID second.
    """
    token = get_settings().telegram_bot_token.strip()
    if not token:
        raise HTTPException(
            404, "There is no bot token yet. Add it first, then try again.")
    try:
        resp = httpx.get(
            f"https://api.telegram.org/bot{token}/getUpdates", timeout=15.0)
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001 — surface the cause, don't 500
        # The kind only: the full text carries the address, token included.
        raise HTTPException(502, f"Could not reach Telegram ({type(exc).__name__}). Try again in a minute.")

    if not payload.get("ok"):
        # 404 here means Telegram rejected the token, not that the URL was
        # mistyped — this one is built in code. Say which it is.
        raise HTTPException(502, (
            "Telegram rejected the token (%s: %s). Check that it "
            "was pasted whole — send /token to @BotFather to see it again."
            % (payload.get("error_code"), payload.get("description"))))

    # Name the bot the token belongs to. An empty result reads as "Telegram
    # never saw my messages", but the likelier cause after a few rounds of
    # /newbot and /revoke is that the token is a different bot's — in which
    # case the messages did arrive, just not to this one. Only the username
    # is reported; it is public, unlike the token that produced it.
    bot = ""
    try:
        me = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15.0).json()
        if me.get("ok"):
            bot = "@" + (me["result"].get("username") or "")
    except Exception:  # noqa: BLE001 — a diagnostic, never the reason to fail
        pass

    chats: list[dict] = []
    for update in payload.get("result", []):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update.get(key) or {}).get("chat")
            if not chat or any(c["chat_id"] == chat.get("id") for c in chats):
                continue
            chats.append({
                "chat_id": chat.get("id"),
                "type": chat.get("type"),
                "name": chat.get("title") or " ".join(
                    p for p in (chat.get("first_name"), chat.get("last_name")) if p
                ) or chat.get("username") or "",
            })

    if not chats:
        return {
            "bot": bot,
            "chats": [],
            "hint": f"No messages yet for {bot or 'this bot'}. Open exactly "
                    f"that bot in Telegram, tap Start, send it any text, "
                    f"then try again.",
        }
    return {
        "bot": bot,
        "chats": chats,
        "hint": "Choose your chat in Settings, then send a test message.",
    }


# GET as well as POST: these are hand-run repair tools, and the person
# running them is on a phone where the only way to issue a request is the
# address bar — which sends GET. POST-only made them look like they had
# run while returning 405 and changing nothing. Mutating on GET is
# normally wrong; here nothing writes without an explicit apply=true that
# no prefetcher will ever guess, and the app is passcode-gated.
@router.api_route("/repair-trip-boundary", methods=["GET", "POST"])
def repair_trip_boundary(
    closed_id: int = Query(...),
    open_id: int = Query(...),
    boundary_odo_km: float = Query(..., allow_inf_nan=False),
    closed_end_time: str | None = Query(None),
    closed_end_coords: str | None = Query(None),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Move the odometer boundary between two consecutive trips.

    Written to undo a specific piece of damage: the place-split reverted in
    cc40c8e credited an arriving trip 1.311 km it never drove and starved the
    departing one by the same amount. Nothing self-heals that — both rows are
    already written — so the boundary has to be put back by hand.

    Kept general and explicit rather than hard-coding those two trips: the
    caller supplies where the boundary belongs, and every derived figure
    follows from it. Energy moves with distance, holding each trip's own
    Wh/km constant, which is the same rule energy_for_blind_distance uses and
    the exact inverse of how the bad figure was produced. soc_used_pct is left
    alone — it is measured from SoC readings, not derived from distance, and
    was never touched by the fault.

    Dry run by default.
    """
    closed = session.get(Drive, closed_id)
    opened = session.get(Drive, open_id)
    if closed is None or opened is None:
        raise HTTPException(404, "One of those trips doesn't exist.")
    if closed.end_odo_km is None or opened.start_odo_km is None:
        raise HTTPException(409, "Those trips predate odometer instrumentation.")
    if abs(closed.end_odo_km - opened.start_odo_km) > 0.002:
        raise HTTPException(
            409, f"Those trips don't share a boundary: {closed.end_odo_km} vs "
                 f"{opened.start_odo_km}. Repairing a gap needs a different fix.")

    delta = round(boundary_odo_km - closed.end_odo_km, 3)
    # Where a poll last actually saw the car: the recorded end minus whatever
    # of it the arrival model had estimated rather than read.
    last_seen_odo = closed.end_odo_km - (closed.end_est_km or 0.0)
    closed_new_dist = round(closed.distance_km + delta, 1)
    opened_new_dist = round(opened.distance_km - delta, 1)
    if closed_new_dist <= 0 or opened_new_dist <= 0:
        raise HTTPException(409, "That boundary would leave a trip with no distance.")

    def rescaled(drive, new_dist):
        """Energy at the trip's own Wh/km over its corrected distance."""
        if not drive.energy_used_kwh or drive.distance_km <= 0:
            return drive.energy_used_kwh
        return round(drive.energy_used_kwh * new_dist / drive.distance_km, 2)

    plan = {
        "delta_km": delta,
        "closed": {
            "id": closed.id, "route": f"{closed.start_location} → {closed.end_location}",
            "distance_km": [closed.distance_km, closed_new_dist],
            "energy_kwh": [closed.energy_used_kwh, rescaled(closed, closed_new_dist)],
            "end_odo_km": [closed.end_odo_km, boundary_odo_km],
            "end_coords": [closed.end_coords, closed_end_coords or closed.end_coords],
        },
        "open": {
            "id": opened.id, "route": f"{opened.start_location} → {opened.end_location}",
            "distance_km": [opened.distance_km, opened_new_dist],
            "energy_kwh": [opened.energy_used_kwh, rescaled(opened, opened_new_dist)],
            "start_odo_km": [opened.start_odo_km, boundary_odo_km],
        },
    }
    if apply:
        closed.energy_used_kwh = rescaled(closed, closed_new_dist)
        closed.distance_km, closed.end_odo_km = closed_new_dist, boundary_odo_km
        opened.energy_used_kwh = rescaled(opened, opened_new_dist)
        opened.distance_km, opened.start_odo_km = opened_new_dist, boundary_odo_km
        # The stretch handed back to the departing trip arrived without a
        # reading of its own, which is what start_recovered_km records.
        if delta < 0:
            opened.start_recovered_km = round(
                (opened.start_recovered_km or 0.0) - delta, 3)
        # The fault also restamped the arrival with whichever place it matched,
        # which is how a trip home came to read "-> QBM". Coordinates are what
        # the label is derived from, so restoring them and re-deriving is the
        # only way to put the name back without asserting it directly.
        if closed_end_coords:
            closed.end_coords = closed_end_coords
            closed.end_location, closed.end_area = _place_and_area(
                closed_end_coords, session)
        if closed_end_time:
            closed.end_time = datetime.fromisoformat(closed_end_time)
            start = closed.start_time
            closed.duration_min = round(
                (closed.end_time - start).total_seconds() / 60.0, 1)
        for d, dist in ((closed, closed_new_dist), (opened, opened_new_dist)):
            if d.duration_min and d.duration_min > 0:
                d.avg_speed_kmh = round(dist / (d.duration_min / 60.0), 1)
        # Moving the boundary FORWARD measures the closed trip's arrival tail:
        # the ground between the last reading a poll actually took and where
        # the car turned out to have stopped. That is the quantity the arrival
        # model now runs on (see _place_tail_km), and the only source of it at
        # a place with no signal is a check like this one — so record it rather
        # than let a measurement be spent on one row and thrown away.
        #
        # Measured from the last real reading, which is the old end minus
        # whatever of it was estimated: 337 ended at 29008.311 with 0.04
        # estimated, so a poll last saw 29008.271 and the true tail was 0.193.
        if delta > 0:
            seen = last_seen_odo
            _record_tail_sample(session, closed, closed.end_est_km or 0.0,
                                max(boundary_odo_km - seen, 0.0),
                                reason="verified")
            # And it is no longer a guess: still unseen by any poll, which is
            # what end_est_km means, but now checked against the car itself.
            closed.end_est_km = round(boundary_odo_km - seen, 3) or None
            closed.end_est_verified = True
        # Or the next promotion sweep puts the streamed boundary back.
        closed.hand_repaired = opened.hand_repaired = True
        session.commit()
    return {"applied": apply, **plan}


@router.api_route("/repair-departure-start", methods=["GET", "POST"])
def repair_departure_start(
    drive_id: int = Query(...),
    true_duration_min: float | None = Query(None, allow_inf_nan=False),
    true_wh_per_km: float | None = Query(None, allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Move a trip's start off a park it swallowed, and take the drain with it.

    The mirror of the trimmed tail, and the same correction: a trip anchored
    before the car actually set off carries both the standing time and the
    standby drain of the interval it swallowed. Measured, trip 340: an
    11-minute park fell just under the threshold that would have re-anchored
    it, so the trip read 16 minutes against the car's own 5 and 0.50 kWh
    against 0.38.

    Fixed in sync for everything logged since, but a row already written keeps
    it, and neither odometer repair can touch this: the distance and the
    boundary are right, it is the clock that is wrong.

    Distance is never altered — the odometer measured it and the park added
    none of it. Energy is, because the swallowed minutes really did draw power,
    and taking them off at this car's own measured parked rate is exactly what
    trim_standby_kwh does at the other end.

    Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    if true_duration_min is None and true_wh_per_km is None:
        raise HTTPException(
            409, "Give true_duration_min, true_wh_per_km, or both — there is "
                 "nothing to correct from otherwise.")
    if true_duration_min is not None and true_duration_min <= 0:
        raise HTTPException(409, "A trip cannot have no duration.")
    shift_sec = (round((drive.duration_min - true_duration_min) * 60.0, 1)
                 if true_duration_min is not None else 0.0)
    if shift_sec < 0:
        raise HTTPException(
            409, f"Trip {drive_id} already runs {drive.duration_min} min, which "
                 f"is shorter than the {true_duration_min} given. This moves a "
                 f"start FORWARD off a swallowed park; a trip reading short is "
                 f"a different fault.")
    past_drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == drive.vehicle_id)).all()
    past_charges = session.scalars(
        select(Charge).where(Charge.vehicle_id == drive.vehicle_id)).all()
    vehicle = session.get(Vehicle, drive.vehicle_id)
    capacity_kwh = _usable_capacity(session, vehicle, get_settings())[0]
    rate_kw = _trim_rate_kw(list(past_drives), list(past_charges), capacity_kwh)
    if true_wh_per_km is not None:
        # The car's own figure for the drive, which beats charging the park at
        # an average rate. That rate is this car's mean across every park it
        # has taken, and a specific one can be far from it: trip 340's eleven
        # minutes in a 34 degree car park, awake with climate running, drew
        # about 1.07 kW where the average said 0.323 — so the drain correction
        # left it a third high. Where the car has measured the drive itself,
        # measurement wins, exactly as true_distance_km does for the arrival.
        if not (sync_mod.MIN_PLAUSIBLE_WH_PER_KM <= true_wh_per_km
                <= sync_mod.MAX_PLAUSIBLE_WH_PER_KM):
            raise HTTPException(
                409, f"{true_wh_per_km} Wh/km is outside what a real drive can "
                     f"average ({sync_mod.MIN_PLAUSIBLE_WH_PER_KM:.0f}-"
                     f"{sync_mod.MAX_PLAUSIBLE_WH_PER_KM:.0f}). Refusing rather "
                     f"than writing a figure no drive could produce.")
        new_energy = true_wh_per_km * drive.distance_km / 1000.0
    else:
        new_energy = sync_mod.trim_standby_kwh(
            drive.energy_used_kwh, drive.distance_km, shift_sec, rate_kw)
    new_start = drive.start_time + timedelta(seconds=shift_sec)
    new_duration = (true_duration_min if true_duration_min is not None
                    else drive.duration_min)
    new_speed = (round(drive.distance_km / (new_duration / 60.0), 1)
                 if new_duration else drive.avg_speed_kmh)
    plan = {
        "drive_id": drive_id,
        "route": f"{drive.start_location} → {drive.end_location}",
        "moved_sec": shift_sec,
        # Null when the car's own Wh/km was given instead — nothing was
        # charged at a modelled rate, so reporting one would mislead.
        "standby_rate_kw": (round(rate_kw, 3) if rate_kw and true_wh_per_km is None
                            else None),
        "energy_source": "car" if true_wh_per_km is not None else "standby model",
        "start_time": [drive.start_time.isoformat(), new_start.isoformat()],
        "duration_min": [drive.duration_min, new_duration],
        "energy_kwh": [drive.energy_used_kwh, round(new_energy, 2)],
        "avg_speed_kmh": [drive.avg_speed_kmh, new_speed],
        # Untouched, and stated so rather than left to be noticed: the park
        # added no distance, so none comes off.
        "distance_km": drive.distance_km,
    }
    if apply:
        drive.start_time = new_start
        drive.duration_min = new_duration
        drive.energy_used_kwh = round(new_energy, 2)
        drive.avg_speed_kmh = new_speed
        # Idle time cannot exceed a duration that just shrank.
        drive.idle_min = round(min(drive.idle_min or 0.0, new_duration), 1)
        session.commit()
    return {"applied": apply, **plan}


@router.api_route("/clear-duplicated-loss", methods=["GET", "POST"])
def clear_duplicated_loss(
    drive_id: int | None = Query(None),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Clear an end_lost_km that the FOLLOWING trip already accounts for.

    A trip closed offline could be stamped with the whole odometer movement
    since its last reading, even when the next contact caught the car already
    driving — in which case that movement spans two trips and the next one's
    departure recovery claims the same ground. Both then describe it, one as
    lost and one as recovered. Fixed going forward in 41db2e3; rows written
    before that keep the claim.

    Deliberately not a field-blanker. It re-derives the duplication from the
    two rows and refuses when it does not hold: the next trip must start
    exactly where this one ended, and must have recovered at least as much as
    this one claims to have lost. A trip that really did lose distance keeps
    saying so — erasing that would destroy the only record of a genuine
    boundary error, which is the opposite of what this instrumentation is for.

    With no drive_id, reports every candidate and changes nothing.
    """
    def candidate(d: Drive) -> dict | None:
        lost = d.end_lost_km or 0.0
        if lost <= 0 or d.end_odo_km is None:
            return None
        nxt = session.scalars(
            select(Drive).where(Drive.vehicle_id == d.vehicle_id,
                                Drive.start_time > d.start_time)
            .order_by(Drive.start_time).limit(1)
        ).first()
        if nxt is None or nxt.start_odo_km is None:
            return None
        # Same boundary, and the next trip pulled back over at least the
        # stretch this one calls lost. Either failing means the two rows are
        # describing different ground and this is not a duplication.
        if abs(nxt.start_odo_km - d.end_odo_km) > 0.002:
            return None
        if (nxt.start_recovered_km or 0.0) + 0.002 < lost:
            return None
        return {
            "drive_id": d.id,
            "route": f"{d.start_location} → {d.end_location}",
            "end_lost_km": lost,
            "next_drive_id": nxt.id,
            "next_start_recovered_km": nxt.start_recovered_km,
            "shared_odo_km": d.end_odo_km,
        }

    if drive_id is None:
        rows = session.scalars(
            select(Drive).where(Drive.end_lost_km.isnot(None))
            .order_by(Drive.start_time.desc()).limit(200)
        ).all()
        found = [c for c in (candidate(d) for d in rows) if c]
        return {"applied": False, "count": len(found), "candidates": found,
                "note": "Re-run with drive_id=<id>&apply=true to clear one."}

    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    found = candidate(drive)
    if found is None:
        raise HTTPException(
            409, f"Trip {drive_id}'s end_lost_km is not duplicated by the "
                 f"following trip — either they don't share a boundary, or the "
                 f"next trip didn't recover that ground. Refusing: this tool "
                 f"clears a double-report, not a real loss.")
    if apply:
        drive.end_lost_km = None
        session.commit()
    return {"applied": apply, **found}


@router.api_route("/repair-trip-overlap", methods=["GET", "POST"])
def repair_trip_overlap(
    closed_id: int = Query(...),
    open_id: int = Query(...),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Pull a trip's start forward off ground the previous trip already holds.

    repair_trip_boundary cannot do this and refuses to try: it MOVES a shared
    boundary, conserving distance by giving one trip what it takes from the
    other, and it checks the two anchors agree before touching anything. An
    overlap is the case where they do not agree, and it is not a transfer —
    the earlier trip is already correct, so the later trip's excess belongs to
    nobody and simply leaves.

    That is trip 333: it anchored to the last reading before the car park dead
    zone, 0.320 km behind where trip 332 had already been verified to stop, and
    so counted that stretch twice — 11.0 km against the car's own 10.7.

    The closed trip is treated as the authority and is not touched. Only use
    this when that is actually true; where the LATER trip is the trustworthy
    one, its start is right and the earlier trip's end is what needs moving.

    Dry run by default.
    """
    closed = session.get(Drive, closed_id)
    opened = session.get(Drive, open_id)
    if closed is None or opened is None:
        raise HTTPException(404, "One of those trips doesn't exist.")
    if closed.end_odo_km is None or opened.start_odo_km is None:
        raise HTTPException(409, "Those trips predate odometer instrumentation.")
    overlap = round(closed.end_odo_km - opened.start_odo_km, 3)
    if overlap <= 0:
        raise HTTPException(
            409, f"Trip {open_id} starts at {opened.start_odo_km} and trip "
                 f"{closed_id} ends at {closed.end_odo_km} — no overlap. "
                 f"A gap between them is the opposite fault and needs "
                 f"/api/repair-trip-boundary.")
    if opened.end_odo_km is None:
        raise HTTPException(409, "The later trip has no end odometer to measure from.")
    new_dist = round(opened.end_odo_km - closed.end_odo_km, 1)
    if new_dist <= 0:
        raise HTTPException(
            409, f"Removing {overlap} km would leave trip {open_id} with no "
                 f"distance. These two are not simply overlapping.")
    # Scaled on the odometer spans, not on distance_km. distance_km is stored
    # to 0.1, so the ratio of two rounded figures carries rounding twice over —
    # here it prices the trip at 1.91 kWh where the spans give 1.90, which is
    # the car's own reading. Same argument repair_arrival_tail makes for
    # measuring the difference from the anchors.
    old_span = opened.end_odo_km - opened.start_odo_km
    new_span = opened.end_odo_km - closed.end_odo_km
    new_energy = (round(opened.energy_used_kwh * new_span / old_span, 2)
                  if opened.energy_used_kwh and old_span > 0 else
                  opened.energy_used_kwh)
    # What the departure recovery reclaimed is measured from the anchor it
    # reclaimed to, so moving the anchor moves this by the same amount. Left at
    # its old value it would claim to have pulled back ground that now belongs
    # to the previous trip.
    new_recovered = (round(max((opened.start_recovered_km or 0.0) - overlap, 0.0), 3)
                     if opened.start_recovered_km is not None else None)
    new_speed = (round(new_dist / (opened.duration_min / 60.0), 1)
                 if opened.duration_min else opened.avg_speed_kmh)
    plan = {
        "overlap_km": overlap,
        "closed": {"id": closed.id, "end_odo_km": closed.end_odo_km,
                   "note": "unchanged — treated as the authority"},
        "open": {
            "id": opened.id,
            "route": f"{opened.start_location} → {opened.end_location}",
            "start_odo_km": [opened.start_odo_km, closed.end_odo_km],
            "distance_km": [opened.distance_km, new_dist],
            "energy_kwh": [opened.energy_used_kwh, new_energy],
            "avg_speed_kmh": [opened.avg_speed_kmh, new_speed],
            "start_recovered_km": [opened.start_recovered_km, new_recovered],
        },
    }
    if apply:
        opened.start_odo_km = closed.end_odo_km
        opened.distance_km = new_dist
        opened.energy_used_kwh = new_energy
        opened.avg_speed_kmh = new_speed
        if new_recovered is not None:
            opened.start_recovered_km = new_recovered
        session.commit()
    return {"applied": apply, **plan}


@router.get("/arrival-estimates")
def arrival_estimates(
    limit: int = Query(100),
    session: Session = Depends(get_session),
):
    """The arrival model's predictions scored against what was measured.

    Every pair the app has: what it predicted a no-network arrival would still
    cover, and what a later reading or a check against the car's own trip meter
    showed it actually did.

    The ``places`` block is the model itself rather than a summary of it. The
    estimate runs on the median tail each car park has shown (see
    _place_tail_km), so those medians ARE what a future arrival will be
    credited, and ``in_use`` says whether a place has enough measurements to be
    trusted yet.

    There is no window left to suggest. The speed-and-window model this
    replaced needed 17, 51, 119 and 868 seconds to fit four arrivals, so the
    per-sample error here is a scorecard, not a parameter waiting to be tuned.
    """
    rows = session.scalars(
        select(ArrivalTailSample).order_by(ArrivalTailSample.ts.desc()).limit(limit)
    ).all()
    out = []
    for r in rows:
        out.append({
            "ts": r.ts.isoformat(timespec="minutes"),
            "drive_id": r.drive_id,
            "est_km": r.est_km,
            "measured_km": r.measured_km,
            "error_km": round(r.est_km - r.measured_km, 3),
            "speed_kmh": r.speed_kmh,
            "est_sec": round(r.est_sec, 1) if r.est_sec else r.est_sec,
            "place": _sample_place(session, r) or "(unknown)",
            "elapsed_min": r.elapsed_min,
            "reason": r.reason,
        })
    # What each place has actually shown, which is what the estimate now runs
    # on. The medians here ARE the model (see _place_tail_km), so this is not a
    # summary of the samples but a readout of what they have decided.
    by_place: dict[str, list[float]] = {}
    for r in rows:
        if r.measured_km is not None:
            by_place.setdefault(_sample_place(session, r) or "(unknown)",
                                []).append(r.measured_km)
    places = [{
        "place": p,
        "samples": len(v),
        "median_tail_km": round(percentile(sorted(v), 0.5), 3),
        "min_km": min(v), "max_km": max(v),
        "in_use": len(v) >= PLACE_TAIL_MIN_SAMPLES,
    } for p, v in sorted(by_place.items(), key=lambda kv: -len(kv[1]))]
    summary = {
        "samples": len(out),
        "min_samples_per_place": PLACE_TAIL_MIN_SAMPLES,
        "places_estimating": sum(1 for p in places if p["in_use"]),
        "places_short_of_data": sum(1 for p in places if not p["in_use"]),
    }
    if out:
        # The model's scorecard, not a parameter: positive means it has been
        # crediting more ground than the car covered.
        summary["mean_error_km"] = round(
            sum(r["error_km"] for r in out) / len(out), 3)
        summary["over_predicting"] = summary["mean_error_km"] > 0
    return {"summary": summary, "places": places, "samples": out}


@router.get("/estimated-tails")
def estimated_tails(
    limit: int = Query(50),
    session: Session = Depends(get_session),
):
    """Every trip still carrying an estimated arrival tail, worst share first.

    end_est_km made a single trip's estimate visible; this makes the set of
    them visible. Without it the only way to ask "which of my trips read long?"
    is to open them one at a time, which is how trip 332 went a day unnoticed.

    Sorted by the share of the trip that is estimated rather than the raw
    kilometres: 0.5 km on a 2 km trip distorts its Wh/km twelve times as much
    as the same 0.5 km on a 25 km one, and Wh/km is what these figures are
    mostly read through.

    Read-only. Each row carries what repair_arrival_tail needs, so checking one
    against the car's own trip meter and correcting it are the same two steps.
    """
    rows = session.scalars(
        select(Drive).where(Drive.end_est_km.isnot(None))
        .where(Drive.end_est_verified.isnot(True))
        .order_by(Drive.start_time.desc()).limit(max(limit, 1) * 4)
    ).all()
    out = []
    for d in rows:
        est = d.end_est_km or 0.0
        if est <= 0 or not d.distance_km:
            continue
        out.append({
            "drive_id": d.id,
            "route": f"{d.start_location} → {d.end_location}",
            "start_time": d.start_time.isoformat(timespec="minutes"),
            "distance_km": d.distance_km,
            "end_est_km": round(est, 3),
            "estimated_share_pct": round(est / d.distance_km * 100.0, 1),
            # What the trip would read if the whole estimate turned out to be
            # wrong — the other end of the range the true figure sits in, so
            # the car's own number can be placed against both.
            "distance_if_no_tail": round(d.distance_km - est, 1),
            "wh_per_km": (round(d.energy_used_kwh * 1000.0 / d.distance_km, 1)
                          if d.energy_used_kwh else None),
        })
    out.sort(key=lambda r: r["estimated_share_pct"], reverse=True)
    return {
        "count": len(out[:limit]),
        # An estimate is not a defect — it is the honest reading for an arrival
        # no poll could see. This lists what to CHECK, not what to fix.
        "note": "Estimated distance awaiting a measurement. Check against the "
                "car's own trip meter; correct with /api/repair-arrival-tail.",
        "trips": out[:limit],
    }


@router.api_route("/repair-arrival-tail", methods=["GET", "POST"])
def repair_arrival_tail(
    drive_id: int = Query(...),
    true_distance_km: float = Query(..., allow_inf_nan=False),
    true_duration_min: float | None = Query(None, allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Take back an estimated arrival tail the car's own screen disproves.

    repair_trip_boundary can't do this job: it trades distance BETWEEN two
    trips that share a boundary, and an over-estimated tail has no counterpart
    to trade with — the kilometres belong to nobody, which is exactly the
    complaint. Here the distance simply leaves.

    There is no automatic correction to wait for either: the one that used to
    run belonged to the polled sleep-close and went with it. A row with an
    over-estimated tail is written and nothing revisits it. This is that
    repair, driven by the one authority that settles it: the car's own trip
    meter.

    Both figures come from the same screen and are applied together, because
    the estimate produced both from one assumption. Give distance alone and the
    clock stays where the estimate left it, leaving a trip whose average speed
    now disagrees with its own distance and duration.

    Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    # Measured from the odometer span, not from distance_km. distance_km is
    # stored to 0.1 and the car's screen reads to 0.1, so their difference
    # carries up to 0.1 km of pure rounding — enough on its own to fail the
    # "is this really the estimate?" check below and refuse a correct repair.
    # The odometer anchors are stored to 0.001 and are what the estimate
    # actually moved, so they give the difference exactly (trip 332: 14.063
    # against the car's 13.9 is 0.163, precisely the estimate; the rounded
    # 14.1 would have said 0.2).
    span = (drive.end_odo_km - drive.start_odo_km
            if drive.end_odo_km is not None and drive.start_odo_km is not None
            else drive.distance_km)
    # `or 0.0` collapses negative zero, which float subtraction produces
    # whenever the two agree exactly (28957.009 - 28943.109 lands a hair under
    # 13.9). It is arithmetically fine and reads terribly: this endpoint uses
    # the sign of this number to mean "the trip is SHORTER than the car says",
    # so reporting a match as -0.0 shows the reader the one symbol that has
    # been given the opposite meaning.
    km = round(span - true_distance_km, 3) or 0.0
    # "It already matches" is a real outcome of checking a trip, and the common
    # one — most estimates are close, and this tool is how a trip gets checked
    # at all. Refusing it as an error left trip 332 stuck: repaired before
    # end_est_verified existed, then unable to be marked, because asking again
    # produced a difference of exactly zero and got a 409. A check that cannot
    # return "correct" is not a check.
    #
    # The tolerance is half the car's own display resolution: the screen reads
    # to 0.1 km, so anything inside 0.05 is agreement, not a discrepancy worth
    # rewriting a row over.
    ARRIVAL_MATCH_KM = 0.05
    confirmed_only = abs(km) <= ARRIVAL_MATCH_KM
    if km < -ARRIVAL_MATCH_KM:
        raise HTTPException(
            409, f"Trip {drive_id} reads {drive.distance_km} km, SHORTER than "
                 f"the {true_distance_km} km given. This tool only removes "
                 f"estimated distance; a trip reading short is a different "
                 f"fault (see end_lost_km).")
    est = est_before = drive.end_est_km or 0.0
    if not confirmed_only and km > max(est, 0.0) + 0.002:
        raise HTTPException(
            409, f"Trip {drive_id} carries {est} km of estimated tail but the "
                 f"correction asks for {km} km. The excess isn't the estimate's "
                 f"to give back, so removing it here would hide a real "
                 f"measurement error rather than fix an estimate.")
    sec = (max(drive.duration_min - true_duration_min, 0.0) * 60.0
           if true_duration_min is not None else 0.0)
    before = {
        "distance_km": drive.distance_km, "energy_used_kwh": drive.energy_used_kwh,
        "duration_min": drive.duration_min, "avg_speed_kmh": drive.avg_speed_kmh,
        "end_odo_km": drive.end_odo_km, "end_est_km": drive.end_est_km,
        "end_time": drive.end_time.isoformat(),
    }
    # Applied to a throwaway copy for the dry run, so the preview is produced
    # by the same code that would do the work rather than by a second
    # description of it that can drift from it.
    target = drive if apply else _DetachedDrive(before)
    if confirmed_only and sec > 0:
        # The distance already agrees, but the clock can still be carrying the
        # minutes the estimate invented alongside it. Those are two halves of
        # one assumption and the retraction below moves both — which is no help
        # once the distance has been fixed by an earlier call, because it
        # returns early when there is nothing left to take off. Trip 341 kept
        # the three minutes its estimate added and read 9 against the car's 6.
        #
        # Distance and energy stay put: they already match, and the minutes
        # being removed were never driven, so there is nothing to reprice.
        target.end_time = target.end_time - timedelta(seconds=sec)
        target.duration_min = round(true_duration_min, 1)
        if target.duration_min > 0:
            target.avg_speed_kmh = round(
                target.distance_km / (target.duration_min / 60.0), 1)
    if not confirmed_only:
        _retract_estimated_tail(target, km, sec)
        # _retract_estimated_tail declines rather than raises when the
        # retraction would consume the whole trip — right for the automatic
        # caller, which should leave a row alone rather than mangle it, but
        # wrong to report as a successful repair. Caught here so a repair that
        # reports a change has made one.
        if target.distance_km == before["distance_km"]:
            raise HTTPException(
                409, f"That would take {km} km off a {before['distance_km']} km "
                     f"trip, which is the whole of it. Refusing rather than "
                     f"leaving a trip with no distance.")
    after = {
        "distance_km": target.distance_km, "energy_used_kwh": target.energy_used_kwh,
        "duration_min": target.duration_min, "avg_speed_kmh": target.avg_speed_kmh,
        "end_odo_km": target.end_odo_km, "end_est_km": target.end_est_km,
        "end_time": target.end_time.isoformat(),
    }
    # No automatic correction can be pending on this trip. The one that used
    # to run lived on a marker the polled sleep-close wrote, and polling no
    # longer closes trips — so there is nothing here to stand down, and
    # nothing to hand over to the next trip either. What remains is this
    # repair and /api/repair-arrivals, and both measure the ground from the
    # odometer rather than inheriting an estimate from a close.
    # A trip that already has a successor cannot have its end moved alone. The
    # correction proves the car parked EARLIER than recorded, so the next trip
    # set off from there too — and if it was logged before this repair ran, its
    # start still sits at the old, fictional end. Measured: trip 341's end came
    # back 0.269 km and trip 342, logged hours earlier, kept starting where the
    # estimate had wrongly put the car, leaving 0.269 km of real driving
    # belonging to no trip at all. It read 11.1 km against the car's own 11.3.
    #
    # Keyed on the gap that is actually there rather than on this call having
    # created it. Checking a trip a second time retracts nothing — the first
    # check already did — but the successor is just as misaligned, and a repair
    # that only works the first time is a trap for anyone who runs it twice.
    #
    # The mirror of repair_trip_overlap: there the later trip gives ground back,
    # here it takes ground on. Both exist because a boundary is one position
    # shared by two rows, and moving it in one is never enough.
    #
    # Bounded by the largest tail this app will ever estimate: past that, a hole
    # between two trips is not a misplaced boundary but a journey nobody logged,
    # and quietly handing it to the next trip would bury that.
    nxt = session.scalars(
        select(Drive).where(Drive.vehicle_id == drive.vehicle_id,
                            Drive.start_time > drive.start_time)
        .order_by(Drive.start_time).limit(1)
    ).first()
    gap_plan = None
    if (nxt is not None and nxt.start_odo_km is not None and nxt.end_odo_km
            and nxt.distance_km > 0):
        gap = round(nxt.start_odo_km - target.end_odo_km, 3)
        new_span = nxt.end_odo_km - target.end_odo_km
        if 0 < gap <= sync_mod.ARRIVAL_EST_MAX_KM and new_span > 0:
            new_energy = (round(nxt.energy_used_kwh * new_span
                                / (nxt.end_odo_km - nxt.start_odo_km), 2)
                          if nxt.energy_used_kwh else nxt.energy_used_kwh)
            gap_plan = {
                "drive_id": nxt.id, "gap_km": gap,
                "start_odo_km": [nxt.start_odo_km, round(target.end_odo_km, 3)],
                "distance_km": [nxt.distance_km, round(new_span, 1)],
                "energy_kwh": [nxt.energy_used_kwh, new_energy],
            }
            if apply:
                nxt.energy_used_kwh = new_energy
                nxt.start_odo_km = round(target.end_odo_km, 3)
                nxt.distance_km = round(new_span, 1)
                # The ground it gains was never seen by a poll — it is the first
                # metres of that trip's own departure, which start_recovered_km
                # is what records.
                nxt.start_recovered_km = round(
                    (nxt.start_recovered_km or 0.0) + gap, 3)
                if nxt.duration_min:
                    nxt.avg_speed_kmh = round(
                        nxt.distance_km / (nxt.duration_min / 60.0), 1)
    if apply:
        # Whatever estimate survives the retraction has now been checked
        # against the car's own trip meter and found right — still unseen by
        # any poll, which is what end_est_km records, but no longer an open
        # question. Marked so the review list can be worked down rather than
        # showing the same reconciled rows forever.
        drive.end_est_verified = True
        # And it is a MEASUREMENT of that place's tail, which is the one thing
        # that predicts the next one (see _place_tail_km). The automatic path
        # needs a poll that finds the car parked after a no-network arrival —
        # the exact case a car park defeats — so at Home it has never once
        # fired. Checking a trip against the car's own screen is the only
        # source there is, and this makes that check feed the model instead of
        # only correcting one row.
        _record_tail_sample(
            session, drive, est_before,
            # What the trip's own anchors say was never seen: the ground
            # between the last reading and where the car really stopped.
            max(true_distance_km - (span - est_before), 0.0),
            reason="verified")
        session.commit()
    return {
        "applied": apply, "drive_id": drive_id,
        "route": f"{drive.start_location} → {drive.end_location}",
        "retracted_km": 0.0 if confirmed_only else km,
        "retracted_sec": 0.0 if confirmed_only else sec,
        # Which of the two outcomes this was. "The trip already agrees with the
        # car" and "the trip was wrong and has been corrected" both end with a
        # verified trip, and a caller reading only the numbers cannot tell them
        # apart when the numbers did not move.
        "outcome": "already_matches" if confirmed_only else "corrected",
        "difference_km": km,
        # So a dry run says whether it is racing the automatic correction, and
        # an applied one says it stood it down.
        # The successor, when moving this end left a hole under it.
        "next_trip": gap_plan,
        "before": before, "after": after,
    }


class _DetachedDrive:
    """A stand-in carrying only the fields _retract_estimated_tail touches.

    So the dry run can run the real function without a session anywhere near
    it — no row to accidentally leave dirty, and no second implementation of
    the arithmetic to keep in step with the first.
    """

    def __init__(self, before: dict):
        self.distance_km = before["distance_km"]
        self.energy_used_kwh = before["energy_used_kwh"]
        self.duration_min = before["duration_min"]
        self.avg_speed_kmh = before["avg_speed_kmh"]
        self.end_odo_km = before["end_odo_km"]
        self.end_est_km = before["end_est_km"]
        self.end_time = datetime.fromisoformat(before["end_time"])


@router.api_route("/repair-arrivals", methods=["GET", "POST"])
def repair_arrivals(
    days: int = Query(30, ge=1, le=730),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Give every short arrival back the ground the parked readings saw.

    /api/continuity finds these; repair-trip-boundary fixes one. Ten findings
    is ten hand-built URLs, and the whole point of the check was that nobody
    had ever looked at its output — so making the fix tedious is a good way to
    ensure it goes unused again.

    Measured live: 10 of 78 trips over 30 days, 4.49 km. Nine cluster tightly
    at 0.15-0.40 km, median 0.32, which is one mechanism firing repeatedly
    rather than scattered noise.

    The cap is the code's own: ARRIVAL_EST_MAX_KM, how far an arrival can
    plausibly go on after the last reading. Under it, a short close is a tail
    the poll missed. Over it, the likelier story is a journey nobody logged —
    measured, a 1.82 km overnight gap at Home — and quietly folding that into
    the arriving trip would bury the evidence that it happened. Those are
    reported for a person to judge, never applied.

    Each repair also RECORDS the tail it measured (see repair_trip_boundary's
    apply path), which matters more than the distance. The arrival model learns
    only from arrivals a later poll could measure in time, so it never sees the
    long ones and its median came out 0.152 km against a true ~0.47. Every fix
    here feeds it a measurement from the unbiased source, so the estimate that
    caused these stops being wrong in the same direction.

    Dry run by default.
    """
    vehicle = _first_vehicle(session)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time >= since)
        .order_by(Drive.start_time)
    ).all()
    readings = session.scalars(
        select(BatteryReading).where(BatteryReading.vehicle_id == vehicle.id,
                                     BatteryReading.ts >= since)
        .order_by(BatteryReading.ts)
    ).all()
    found = driving_analysis.odometer_continuity(list(drives), list(readings))

    repaired: list[dict[str, Any]] = []
    manual: list[dict[str, Any]] = []
    for g in found.get("gaps", []):
        closed_id, open_id = g.get("drive_id"), g.get("next_drive_id")
        boundary = g.get("boundary_odo_km")
        if not (closed_id and open_id and boundary):
            continue
        # The car was seen sitting AT the recorded stop and only later further
        # on. An arrival tail cannot do that: it is the last minutes of one
        # drive, so the car reaches its bay and stays. Ground appearing after a
        # confirmed stop is a second movement — repositioning inside a car
        # park, most often — and folding it into the arriving trip credits that
        # trip with distance it did not drive.
        #
        # Measured, trip 422: the parked readings put the car 0.35 km past its
        # recorded stop at Intel, while the car's own trip meter agreed with
        # the recorded figure exactly (10.2 km). Both are right. The 0.35 km
        # happened in between, during a three-hour park, and this job would
        # have quietly added it to the arrival.
        #
        # last_at_recorded is only set when a reading actually landed at the
        # recorded odometer, so this refuses on positive evidence of a
        # two-stage park rather than on the absence of anything.
        if g.get("last_at_recorded"):
            manual.append({
                **g,
                "why": ("the car was seen parked AT the recorded stop "
                        f"({g['last_at_recorded']}) and only later "
                        f"{g['unrecorded_km']} km further on — that is a move "
                        "during the park, not an arrival tail"),
                "run": (f"/api/repair-missing-trip?start_time={g['last_at_recorded']}"
                        f"&end_time={g['observed_at']}"
                        f"  (only if that move really happened)"),
            })
            continue
        # Already claimed by the following trip's departure recovery — see
        # odometer_continuity. Moving the boundary would take ground from the
        # trip that drove it and credit the one that did not.
        if g.get("claimed_by_departure"):
            manual.append({
                **g,
                "why": (f"the next trip already recovered "
                        f"{g.get('claimed_by_next_km')} km of blind departure over "
                        f"this ground — it is claimed, not lost"),
                "run": None,
            })
            continue
        if g["unrecorded_km"] > sync_mod.ARRIVAL_EST_MAX_KM:
            manual.append({
                **g,
                "why": (f"{g['unrecorded_km']} km is past ARRIVAL_EST_MAX_KM "
                        f"({sync_mod.ARRIVAL_EST_MAX_KM}) — likelier a drive "
                        f"nobody logged than an arrival tail"),
                "run": (f"/api/repair-trip-boundary?closed_id={closed_id}"
                        f"&open_id={open_id}&boundary_odo_km={boundary}"
                        f"  (only if the car was merely repositioned)"),
            })
            continue
        try:
            plan = repair_trip_boundary(
                closed_id=closed_id, open_id=open_id, boundary_odo_km=boundary,
                closed_end_time=None, closed_end_coords=None,
                apply=apply, session=session)
        except HTTPException as exc:
            manual.append({**g, "why": f"refused: {exc.detail}", "run": None})
            continue
        repaired.append(plan)

    unchecked = found.get("unchecked", [])
    if not readings:
        note = "No parked readings in this window — nothing could be checked."
    elif repaired or manual:
        note = "Dry run. Add &apply=true to write these." if not apply else None
    elif unchecked:
        # Not the same claim as "every trip stopped where the car was seen
        # resting" — that would be true only of the trips actually compared.
        # A trip with no parked reading before the next one started (see
        # unchecked, below) was never compared at all, and saying nothing
        # went wrong there would be the same silent zero this endpoint exists
        # to catch everywhere else.
        checked = found.get("trips_checked", 0) - len(unchecked)
        note = (f"No gap found in the {checked} trip(s) with a parked reading "
                f"to check against. {len(unchecked)} more had none before the "
                f"next trip started, so nothing could be said about them "
                f"either way — see unchecked.")
    else:
        note = "Every trip stopped where the car was seen resting."
    return {
        "days": days,
        "trips_checked": found.get("trips_checked", 0),
        "readings_checked": len(readings),
        "applied": apply,
        "repaired": len(repaired),
        "reclaimed_km": round(sum(r["delta_km"] for r in repaired), 3),
        "needs_a_human": len(manual),
        "repairs": repaired,
        "manual": manual,
        "unchecked": unchecked,
        "note": note,
    }


@router.api_route("/repair-overcredit", methods=["GET", "POST"])
def repair_overcredit(
    days: int = Query(30, ge=1, le=730),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Give back ground sync.recover_sleep_gap credited blind, now that a real
    reading says it took too much.

    recover_sleep_gap fires the moment a trip's arrival is bounded by the NEXT
    trip's own opening odometer — the only evidence available at the time,
    because no parked reading exists yet to check it against. That guess is
    right roughly as often as it is wrong: measured live on the first four
    trips this became checkable for, two came back within 0.1% of the car's
    own screen and two overshot past it, because the "next trip" itself had a
    blind departure head of its own and the credit took ground that belonged
    there instead.

    This is the other half of that same fact. odometer_continuity keeps
    checking a trip's end against parked readings for as long as it stays in
    the window, so a credit that looked like the best available answer on the
    day can be caught and reversed the moment a real reading disagrees with
    it — not by refusing the credit going forward, which would lose the cases
    that turn out right, but by taking back the ones a later reading proves
    wrong.

    Bounded by the credit itself, never further: ``reverse_km`` can only give
    back what recover_sleep_gap actually added to THIS trip. It cannot push a
    trip short of where it was before that credit ever ran — that would be
    the identical mistake, pointed the other way, on evidence no more solid
    than the one being corrected.

    Dry run by default.
    """
    vehicle = _first_vehicle(session)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time >= since)
        .order_by(Drive.start_time)
    ).all()
    readings = session.scalars(
        select(BatteryReading).where(BatteryReading.vehicle_id == vehicle.id,
                                     BatteryReading.ts >= since)
        .order_by(BatteryReading.ts)
    ).all()
    found = driving_analysis.odometer_continuity(list(drives), list(readings))

    corrections: list[dict[str, Any]] = []
    for oc in found.get("overcredit", []):
        drive_id = oc.get("drive_id")
        reverse_km = oc.get("reverse_km") or 0.0
        if not drive_id or reverse_km <= 0:
            continue
        drive = session.get(Drive, drive_id)
        if drive is None or not drive.end_odo_km:
            continue
        recovered_km = drive.recovered_km or 0.0
        recovered_kwh = drive.recovered_kwh or 0.0
        frac = min(reverse_km / recovered_km, 1.0) if recovered_km else 0.0
        reverse_kwh = round(recovered_kwh * frac, 3)
        before = {"end_odo_km": drive.end_odo_km, "distance_km": drive.distance_km,
                  "energy_used_kwh": drive.energy_used_kwh}
        if apply:
            drive.end_odo_km = round(drive.end_odo_km - reverse_km, 3)
            if drive.start_odo_km is not None:
                drive.distance_km = round(drive.end_odo_km - drive.start_odo_km, 3)
            if drive.energy_used_kwh is not None:
                drive.energy_used_kwh = round(
                    max(drive.energy_used_kwh - reverse_kwh, 0.0), 3)
            drive.recovered_km = round(recovered_km - reverse_km, 3) or None
            drive.recovered_kwh = round(recovered_kwh - reverse_kwh, 3) or None
        corrections.append({
            "drive_id": drive_id,
            "route": oc.get("route"),
            "reverse_km": round(reverse_km, 3),
            "reverse_kwh": reverse_kwh,
            "before": before,
        })
    if apply and corrections:
        session.commit()

    return {
        "days": days,
        "trips_checked": found.get("trips_checked", 0),
        "readings_checked": len(readings),
        "applied": apply,
        "reversed": len(corrections),
        "corrections": corrections,
        "note": ("Dry run. Add &apply=true to write these." if corrections and not apply
                 else "No blind credit contradicted by a later reading right now."
                 if not corrections else None),
    }


def _screen_capacity(session: Session) -> dict[str, Any]:
    """What the CAR says the pack holds, from readings typed off its screen.

    The only independent check there is. Every energy figure this app computes
    runs through _energy_kwh, which returns a fraction of ``capacity_kwh`` by
    either of its branches — so pooling this app's own trips to "measure" the
    pack returns the constant it started from, differing only by how far the
    range-based estimate sits from the SoC-based one. That was tried here and
    read 68.52 against a constant of 68.8: not a measurement of the pack, a
    measurement of the 0.4% between two internal estimators.

    Tesla's energy app computes its Since-Charge kWh and percentage from the
    car's own pack model, which owes nothing to ours, and the Fleet API does
    not expose either. So they are entered, exactly like a place's parked draw
    or its departure pace: a real quantity this app cannot measure, from an
    instrument that can.

    Pooled — total kWh over total percent — so the rounding on each screen
    averages out instead of compounding reading by reading.
    """
    import json as _json

    try:
        rows = _json.loads(state.get(session, state.SCREEN_CAPACITY_KEY) or "[]")
    except ValueError:
        rows = []
    kwh = sum(float(r.get("kwh") or 0) for r in rows)
    pct = sum(float(r.get("pct") or 0) for r in rows)
    if pct <= 0:
        return {"kwh": None, "readings": 0,
                "how": "Add one with /api/add-screen-reading?kwh=&pct= from the "
                       "car's Energy screen, Since Last Charge."}
    each = sorted(float(r["kwh"]) / (float(r["pct"]) / 100.0)
                  for r in rows if float(r.get("pct") or 0) > 0)
    pooled = kwh / (pct / 100.0)
    # How far the readings disagree with EACH OTHER, which is the uncertainty
    # that actually matters and is not the same thing as how finely the screen
    # rounds. Reported because the rounding figure alone read 0.05% on four
    # readings that spanned 1.6% between them — thirty times its own claim —
    # and it was the number used to argue this side was sharper than the
    # charge side. It is not sharper by anything like that margin; its case is
    # that it is the only reading here that does not pass through this app's
    # own efficiency constant.
    spread = (each[-1] - each[0]) / pooled * 100.0 if len(each) > 1 else None
    stderr = None
    if len(each) > 1:
        mean = sum(each) / len(each)
        var = sum((v - mean) ** 2 for v in each) / (len(each) - 1)
        stderr = (var ** 0.5) / (len(each) ** 0.5) / mean * 100.0
    return {
        "kwh": round(pooled, 2),
        "readings": len(rows),
        "soc_points": round(pct, 1),
        # What the SCREEN's own rounding allows — a floor on the error, never
        # the whole of it.
        "rounding_pct": round(0.05 / pct * 100.0, 2),
        # What the readings themselves say. Trust this one.
        "spread_pct": round(spread, 2) if spread is not None else None,
        "stderr_pct": round(stderr, 2) if stderr is not None else None,
        "each_kwh": [round(v, 2) for v in each],
        "latest": rows[-1].get("at") if rows else None,
    }


def _energy_basis_agreement(session: Session, vehicle: Any) -> dict[str, Any]:
    """How far this app's two ways of reading a trip's energy disagree.

    _energy_kwh prefers the rated-range delta and falls back to the SoC delta.
    Both are multiplied by the same capacity constant, so their RATIO is
    independent of it — which makes this a real internal check even though
    the same pooling cannot measure the pack.
    """
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id)
        .order_by(Drive.start_time.desc()).limit(400)).all()
    kwh = pct = 0.0
    used = 0
    for d in drives:
        soc = (d.start_soc or 0) - (d.end_soc or 0)
        if (not d.energy_used_kwh or soc <= 0
                or driving_analysis._data_quality(d) != "measured"):
            continue
        kwh += d.energy_used_kwh
        pct += soc
        used += 1
    in_use, _ = _usable_capacity(session, vehicle, get_settings())
    return {
        # Stated even when there is nothing to state it about: the whole point
        # of this field is what it must not be read as, and a shape that drops
        # the caveat exactly when the number is absent invites the number to
        # be reintroduced later without it.
        "means": "range-delta energy over SoC-delta energy. 1.0 is agreement; "
                 "this is NOT a capacity measurement, since both carry the "
                 "same constant.",
        "ratio": (round(kwh / (pct / 100.0) / in_use, 4)
                  if pct > 0 and used and in_use else None),
        "trips": used,
        "soc_points": round(pct, 1),
    }


@router.api_route("/add-screen-reading", methods=["GET", "POST"])
def add_screen_reading(
    kwh: float = Query(..., gt=0, allow_inf_nan=False),
    pct: float = Query(..., gt=0, le=100, allow_inf_nan=False),
    session: Session = Depends(get_session),
):
    """Record one Since-Charge reading off the car's Energy screen.

    Both numbers come from the same panel: the kWh consumed and the percentage
    beside it. Together they are the one measurement of this pack that owes
    nothing to any constant in this app, which is why they are worth the
    typing — see _screen_capacity.
    """
    import json as _json

    # Refuse a reading that cannot describe this pack before it is stored, not
    # after. These readings now OUTRANK every other capacity estimate, so a
    # transposed decimal — 89 for 8.9 — would not merely add noise, it would
    # become the constant every kWh and every ringgit is scaled by. Same clamp
    # the charge side uses on a single session.
    implied = kwh / (pct / 100.0)
    if not 45.0 <= implied <= 95.0:
        raise HTTPException(
            422, f"{kwh} kWh over {pct}% implies a {implied:.1f} kWh pack, which "
                 f"is outside anything this could be — check the two figures "
                 f"came from the same panel.")
    try:
        rows = _json.loads(state.get(session, state.SCREEN_CAPACITY_KEY) or "[]")
    except ValueError:
        rows = []
    # The same panel read twice is one measurement, not two. These are plain
    # links, so a refresh or a second tap re-sends them — on 30 September one
    # was counted twice and pulled the pooled pack from 68.33 to 68.17 kWh.
    if any(round(float(r.get("kwh") or 0), 2) == round(kwh, 2)
           and round(float(r.get("pct") or 0), 2) == round(pct, 2) for r in rows):
        return {"added": None, "note": "this reading is already recorded",
                "pooled": _screen_capacity(session)}
    rows.append({"kwh": round(kwh, 2), "pct": round(pct, 2),
                 "at": sync_mod.now_local().isoformat(timespec="minutes")})
    # A pack's capacity moves over years, not weeks, so a long tail of old
    # readings is history rather than evidence — and pooling them all would
    # let a reading from a different state of health outvote a current one.
    state.put(session, state.SCREEN_CAPACITY_KEY, _json.dumps(rows[-20:]))
    return {"added": {"kwh": kwh, "pct": pct, "implied_kwh": round(kwh / (pct / 100.0), 2)},
            "pooled": _screen_capacity(session)}

@router.api_route("/drop-screen-reading", methods=["GET", "POST"])
def drop_screen_reading(
    all: bool = Query(False),
    kwh: float | None = Query(None, description="The reading's kWh, as listed", allow_inf_nan=False),
    pct: float | None = Query(None, description="The reading's %, as listed", allow_inf_nan=False),
    session: Session = Depends(get_session),
):
    """Remove one screen reading by its figures, or all of them.

    These set the capacity constant outright, so a wrong one is not noise to
    be averaged away — it has to be removable. And a wrong one is easy to
    make: the Park tab shows a "% consumed" too, and pairing that with the
    Since Charge kWh gives a plausible-looking number that means nothing.
    Neither the entry clamp nor the pooling can catch that, because the result
    is still the right size for a pack.

    By its figures, not "the newest": this is a plain link, and "drop the
    newest" opened twice drops two — on 30 September it removed the reading
    it was meant to keep. A reading's kWh and % identify it, since an exact
    repeat is refused on entry. Without them this only says what the newest
    is and gives the link that removes exactly that one, safe to open again.
    """
    import json as _json

    try:
        rows = _json.loads(state.get(session, state.SCREEN_CAPACITY_KEY) or "[]")
    except ValueError:
        rows = []
    if not rows:
        return {"dropped": None, "pooled": _screen_capacity(session)}
    if all:
        state.put(session, state.SCREEN_CAPACITY_KEY, "")
        return {"dropped": rows, "pooled": _screen_capacity(session)}
    if kwh is None or pct is None:
        newest = rows[-1]
        return {"dropped": None, "newest": newest,
                "to_drop_it": (f"/api/drop-screen-reading?kwh={newest.get('kwh')}"
                               f"&pct={newest.get('pct')}"),
                "pooled": _screen_capacity(session)}

    def same(r: dict) -> bool:
        return (round(float(r.get("kwh") or 0), 2) == round(kwh, 2)
                and round(float(r.get("pct") or 0), 2) == round(pct, 2))

    dropped = [r for r in rows if same(r)]
    if dropped:
        state.put(session, state.SCREEN_CAPACITY_KEY,
                  _json.dumps([r for r in rows if not same(r)]))
    return {"dropped": dropped or None, "pooled": _screen_capacity(session)}

# Measured trips needed before this car's own Wh/km is used to price one that
# has none. A rate is what is being borrowed, and a rate over a handful of
# trips is whatever those trips happened to be — a motorway run and a car park
# crawl differ by more than threefold.
PRICED_ENERGY_MIN_SAMPLES = 20


@router.api_route("/repair-missing-energy", methods=["GET", "POST"])
def repair_missing_energy(
    days: int = Query(90, ge=1, le=3650),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Give a trip that has no energy the cost it plainly had.

    A trip whose battery reading never arrived — or arrived implying an
    impossible Wh/km — carries no energy, and therefore no cost. That is the
    honest thing to store and the wrong thing to total: the trip is real,
    fuel was spent on it, and it silently leaves every monthly figure it
    belongs in. Measured on this car: six such trips, including two that were
    more than half reclaimed across a blackout and four whose SoC reading
    could not describe the distance driven.

    Priced at the median Wh/km of this car's own MEASURED trips, which is the
    same thing energy_for_blind_distance already does for the unseen head of a
    trip — this simply does it for a trip whose whole energy is unseen rather
    than part of it. Median rather than mean, and over measured trips only, so
    a previously priced trip can never feed the rate that prices the next one.

    Every repaired trip is flagged energy_estimated, which keeps it out of
    "measured" for good (see driving._data_quality). The flag matters more
    than the number: distance, duration and the idle record can all be perfect
    on a trip whose energy was never read, so nothing else distinguishes a
    figure this app invented from one the car reported.

    Dry run by default.
    """
    vehicle = _first_vehicle(session)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time >= since)
        .order_by(Drive.start_time)).all()

    rates = sorted(
        d.energy_used_kwh * 1000.0 / d.distance_km
        for d in drives
        if d.distance_km and d.energy_used_kwh
        and driving_analysis._data_quality(d) == "measured"
    )
    if len(rates) < PRICED_ENERGY_MIN_SAMPLES:
        return {"days": days, "priced": 0, "rate_wh_per_km": None,
                "note": (f"Only {len(rates)} measured trips in this window — "
                         f"too few to borrow a rate from. Widen ``days``.")}
    rate = percentile(rates, 0.5)

    planned, skipped = [], []
    for d in drives:
        if not d.distance_km or d.distance_km <= 0:
            continue
        if d.energy_used_kwh:
            continue
        kwh = round(rate * d.distance_km / 1000.0, 2)
        # A priced figure still has to be a possible one. The rate is this
        # car's own median, so the only way out of range is a distance that
        # was itself wrong — and inventing energy on top of a bad distance
        # would bury the distance problem under a plausible-looking cost.
        if not (sync_mod.MIN_PLAUSIBLE_WH_PER_KM
                <= kwh * 1000.0 / d.distance_km
                <= sync_mod.MAX_PLAUSIBLE_WH_PER_KM):
            skipped.append({"drive_id": d.id, "why": "priced energy is itself implausible"})
            continue
        planned.append({
            "drive_id": d.id,
            "route": f"{d.start_location} → {d.end_location}",
            "start": d.start_time.isoformat(timespec="minutes"),
            "distance_km": round(d.distance_km, 2),
            "energy_kwh": kwh,
        })
        if apply:
            d.energy_used_kwh = kwh
            d.energy_estimated = True
    if apply and planned:
        session.commit()

    return {
        "days": days,
        "applied": apply,
        "rate_wh_per_km": round(rate),
        "measured_trips": len(rates),
        "priced": len(planned),
        "kwh_restored": round(sum(p["energy_kwh"] for p in planned), 2),
        "trips": planned,
        "skipped": skipped,
        "note": ("Nothing to price — every trip in this window already has "
                 "energy." if not planned and not skipped else
                 "Dry run. Add &apply=1 to write these." if not apply else None),
    }

def _parked_hours_since_last_charge(session: Session) -> float | None:
    """Hours the car has stood still since its last charge ended.

    The denominator the Park tab's "N% consumed" actually belongs over. The
    screen's own "Since Charge ... 8 hrs 53 min" is time in MOTION — proved by
    watching it advance by exactly one trip's duration across half a day — so
    it is the wrong number, and asking anyone to type in the right one is
    asking them to compute it.

    Elapsed since the charge, less the time driving. Charging time inside the
    window is not subtracted: a session after the one being measured from would
    have restarted the window, so there is none by construction.
    """
    vehicle = _first_vehicle(session)
    if vehicle is None:
        return None
    last_charge_end = session.scalar(
        select(func.max(Charge.end_time)).where(Charge.vehicle_id == vehicle.id))
    if last_charge_end is None:
        return None
    now = sync_mod.now_local()
    elapsed_h = (now - last_charge_end).total_seconds() / 3600.0
    if elapsed_h <= 0:
        return None
    driving_min = session.scalar(
        select(func.sum(Drive.duration_min)).where(
            Drive.vehicle_id == vehicle.id,
            Drive.start_time >= last_charge_end)) or 0.0
    parked = elapsed_h - float(driving_min) / 60.0
    return parked if parked > 0 else None


@router.api_route("/add-park-reading", methods=["GET", "POST"])
def add_park_reading(
    readings: str = Query(..., description="total:sentry:standby:screen[:hours]"),
    session: Session = Depends(get_session),
):
    """Record the car's own Park tab — parked consumption, split by cause.

    This is PK, ID and SE measured instead of fitted, and it is better evidence
    than anything this app can derive. The car attributes parked drain by CAUSE
    and reports it to 0.1%: Sentry Mode, Vehicle Standby, Screen Time,
    Preconditioning, Cabin Overheat Protection, Mobile App, Summon Standby. The
    app infers the same quantity from a 1% gauge read at the two ends of whole
    gaps, which is an order of magnitude coarser and cannot separate what was
    drawing.

    It is also a BETTER DEFINITION of SE. The gap method charges everything
    that happened during an armed park to Sentry, standby included, because all
    it can see is the total drop. The car charges Sentry with what Sentry
    actually drew. "Sentry impact saja" is the car's definition, not the gap
    method's, and where they disagree the car is right.

    Read off Energy -> Park with the window set to Since Last Charge:

        total    the "N% consumed" headline
        sentry   the Sentry Mode line
        standby  the Vehicle Standby line
        screen   the Screen Time line

    The Since Charge panel's "N hrs" is NOT wanted and is not the elapsed time:
    it counts time in motion, which is where the parked drain did not happen.
    Pass it if you like and it is kept as driving_h_since_charge, but the
    parked hours are worked out from the history instead.

    Everything else on that tab (Preconditioning, Cabin Overheat Protection,
    Mobile App, Summon Standby) is derived as the remainder rather than typed
    in, the same rule add_car_reading uses for the terms it does not model.
    """
    import json as _json

    try:
        rows = _json.loads(state.get(session, state.PARK_READINGS_KEY) or "[]")
    except ValueError:
        rows = []
    parts = [p.strip() for p in readings.split(":") if p.strip() != ""]
    if len(parts) not in (4, 5):
        raise HTTPException(
            422, f"{readings!r} is not total:sentry:standby:screen, "
                 "optionally followed by :hours")
    try:
        total, sentry, standby, screen = (float(parts[0]), float(parts[1]),
                                          float(parts[2]), float(parts[3]))
        hours = float(parts[4]) if len(parts) == 5 else None
    except ValueError:
        raise HTTPException(422, f"{readings!r} has a value that is not a number") from None
    if total <= 0:
        raise HTTPException(422, "total must be positive — that is the headline "
                                 "percentage off the Park tab")
    for name, value in (("sentry", sentry), ("standby", standby),
                        ("screen", screen)):
        if value < 0:
            raise HTTPException(422, f"{name} cannot be negative")
    named = sentry + standby + screen
    # The parts have to fit inside the whole, or they were read off two
    # different windows — the same check add_car_reading makes, and for the
    # same reason: a mismatched pair would enter the study as evidence.
    if named > total + 0.05:
        raise HTTPException(
            422, f"sentry {sentry}% + standby {standby}% + screen {screen}% is "
                 f"{named}%, more than the {total}% the tab says was consumed — "
                 f"those did not come from the same window")
    row = {
        "at": sync_mod.now_local().isoformat(timespec="minutes"),
        "total_pct": total, "sentry_pct": sentry,
        "standby_pct": standby, "screen_pct": screen,
        # What the tab lists but this does not ask for, as the remainder.
        "other_pct": round(total - named, 2),
    }
    if hours is not None:
        # DRIVING time, not elapsed time, and the panel does not say so.
        #
        # Proved from two screenshots twelve and a half hours apart: the figure
        # went from 8 h 22 min to 8 h 53 min — thirty-one minutes, which is
        # exactly the one trip driven between them. So it counts time in motion
        # since the charge, and the parked drain on the Park tab did NOT happen
        # during it. Dividing one by the other, which is what this did, is a
        # rate of nothing.
        row["driving_h_since_charge"] = hours
    # The parked hours are worked out here instead, from the history the app
    # already has: everything since the last charge ended, less the time spent
    # driving. Nobody has to read it off a screen, and it is the denominator
    # the Park tab's percentage actually belongs over.
    parked_h = _parked_hours_since_last_charge(session)
    if parked_h:
        # Derived from the ROUNDED hours, the ones the row shows, so a reader
        # can divide the two figures in front of them and get the third.
        row["parked_h"] = round(parked_h, 2)
        row["implied_kw"] = round(
            total / 100.0 * _usable_capacity(
                session, _first_vehicle(session), get_settings())[0]
            / row["parked_h"], 4)
    rows.append(row)
    # Newest last, and capped: this is typed in by hand, so it grows slowly and
    # the old ones stay interesting — a Sentry habit that changed shows up as a
    # change across them.
    state.put(session, state.PARK_READINGS_KEY, _json.dumps(rows[-60:]))
    return {
        "stored": row,
        "readings": len(rows[-60:]),
        # Said back, because this is the decomposition the matrix reports and
        # seeing it restated is how a typo gets caught at the door.
        "means": {
            "PK": f"{total}% parked in total",
            "SE": f"{sentry}% of the battery went to Sentry",
            "ID": f"{round(total - sentry, 2)}% went to everything else parked",
        },
    }


# Per-trip Wh/km calibrated to the car's own Current Drive figure. The owner
# asked for it (3 November): Live and saved trips read 1-2% above the car's
# card (#3305 186 vs 183.8, #3308 171 vs 167.2), from the trip meter running
# a little ahead of the odometer and the card's energy a little under the
# pack's. Learned from the car readings (add-car-reading), applied only once
# enough of them agree, and only to a single trip's Wh/km: totals over a
# charge already match the car (since charge 176.0 against 176.2) and are
# left measured. Kept in memory so the Live path never reads the database.
WHKM_CAL_MIN_READINGS = 5
WHKM_CAL_MIN_KM = 3.0          # shorter trips are mostly the car's 0.1 km rounding
WHKM_CAL_MAX_SPREAD = 0.03     # interquartile range of the ratios: "they agree"
WHKM_CAL_MAX_SHIFT = 0.06      # never more than 6% either way
WHKM_CAL_RECENT = 15
_WHKM_CAL: dict = {"factor": None, "n": 0, "spread": None, "loaded": False}


def _whkm_calibration_refresh(session: Session) -> dict:
    """Re-learn the factor from the saved car readings. Never raises."""
    import json as _json
    out = {"factor": None, "n": 0, "spread": None, "loaded": True}
    try:
        rows = _json.loads(state.get(session, state.CAR_READINGS_KEY) or "[]") or []
        ratios = []
        for r in sorted(rows, key=lambda r: str(r.get("at") or ""))[-WHKM_CAL_RECENT * 2:]:
            d = session.get(Drive, int(r["drive_id"]))
            if (d is None or getattr(d, "energy_estimated", False)
                    or (d.distance_km or 0.0) < WHKM_CAL_MIN_KM or not d.energy_used_kwh
                    or d.energy_used_kwh <= 0):
                continue
            app_whkm = d.energy_used_kwh * 1000.0 / d.distance_km
            ratios.append(float(r["wh_per_km"]) / app_whkm)
        ratios = ratios[-WHKM_CAL_RECENT:]
        out["n"] = len(ratios)
        if len(ratios) >= WHKM_CAL_MIN_READINGS:
            q = sorted(ratios)
            spread = percentile(q, 0.75) - percentile(q, 0.25)
            out["spread"] = round(spread, 4)
            mid = percentile(q, 0.5)
            if spread <= WHKM_CAL_MAX_SPREAD and abs(mid - 1.0) <= WHKM_CAL_MAX_SHIFT \
                    and abs(mid - 1.0) >= 0.003:
                out["factor"] = round(mid, 4)
    except Exception:   # noqa: BLE001 - uncalibrated is the safe answer
        pass
    _WHKM_CAL.update(out)
    return out


def _whkm_calibrated(whkm, digits: int = 1):
    """A single trip's Wh/km as the car's card would show it (to one decimal,
    as the card does), or as measured when there is no agreed factor."""
    f = _WHKM_CAL.get("factor")
    if whkm is None or not f:
        return whkm
    return round(float(whkm) * f, digits)


@router.get("/whkm-calibration")
def whkm_calibration(session: Session = Depends(get_session)):
    """The per-trip Wh/km calibration in force, and the readings behind it."""
    cal = _whkm_calibration_refresh(session)
    return {**cal, "min_readings": WHKM_CAL_MIN_READINGS,
            "max_spread": WHKM_CAL_MAX_SPREAD,
            "applied": cal["factor"] is not None}


@router.api_route("/add-car-reading", methods=["GET", "POST"])
def add_car_reading(
    readings: str = Query(..., description="drive_id:km:pct:wh_per_km, comma-separated"),
    session: Session = Depends(get_session),
):
    """Record what the car's own Energy screen said about trips this app logged.

    Four figures per trip, all off the Current Drive panel: the drive's
    distance, its "% consumed", and its Wh/km. Comma-separate several.

    This exists because accuracy has been argued from screenshots held in a
    conversation rather than measured. Eight pairs is enough to see a pattern
    and far too few to fit anything, and nothing in the app remembered them.
    """
    import json as _json

    try:
        rows = _json.loads(state.get(session, state.CAR_READINGS_KEY) or "[]")
    except ValueError:
        rows = []
    by_id = {int(r["drive_id"]): r for r in rows}
    added = []
    for chunk in readings.split(","):
        parts = [p.strip() for p in chunk.split(":") if p.strip() != ""]
        if len(parts) not in (4, 6):
            raise HTTPException(
                422, f"{chunk!r} is not drive_id:km:pct:wh_per_km, "
                     "optionally followed by :driving_pct:climate_pct")
        try:
            drive_id, km, pct, whkm = (int(parts[0]), float(parts[1]),
                                       float(parts[2]), float(parts[3]))
            # The Consumption breakdown on the same panel, when it is to hand.
            # Two figures, not five: Driving is the one the app models against,
            # and Climate is the term it models. Battery Conditioning,
            # Elevation and Everything Else are the remainder and need not be
            # typed in — the app derives them as what is left.
            split = ((float(parts[4]), float(parts[5])) if len(parts) == 6
                     else None)
        except ValueError:
            raise HTTPException(422, f"{chunk!r} has a value that is not a number") from None
        if split and not (0.0 <= split[0] <= pct and 0.0 <= split[1] <= pct):
            raise HTTPException(
                422, f"{chunk!r}: driving {split[0]}% and climate {split[1]}% "
                     f"have to sit inside the {pct}% the drive consumed.")
        if session.get(Drive, drive_id) is None:
            raise HTTPException(404, f"No trip {drive_id}.")
        if km <= 0 or pct <= 0 or whkm <= 0:
            raise HTTPException(422, f"{chunk!r}: all three figures must be positive.")
        # The car's own three figures have to agree with each other before they
        # can judge anything: kWh is Wh/km x km, and % is that over the pack.
        # A pair read off two different panels, or at two different moments,
        # fails this and would otherwise enter the study as evidence.
        implied = whkm * km / 1000.0 / (pct / 100.0)
        if not 45.0 <= implied <= 95.0:
            raise HTTPException(
                422, f"{chunk!r}: {whkm} Wh/km over {km} km is "
                     f"{whkm * km / 1000.0:.2f} kWh, which at {pct}% implies a "
                     f"{implied:.0f} kWh pack — those figures did not come from "
                     f"the same drive.")
        row = {"drive_id": drive_id, "km": km, "pct": pct, "wh_per_km": whkm,
               "at": sync_mod.now_local().isoformat(timespec="minutes")}
        if split:
            row["driving_pct"], row["climate_pct"] = split
        elif drive_id in by_id:
            # A reading re-entered without the split keeps the split it had:
            # correcting a distance should not silently discard a measurement
            # of something else.
            for key in ("driving_pct", "climate_pct"):
                if key in by_id[drive_id]:
                    row[key] = by_id[drive_id][key]
        by_id[drive_id] = row
        added.append(drive_id)
    state.put(session, state.CAR_READINGS_KEY,
              _json.dumps(sorted(by_id.values(), key=lambda r: r["drive_id"])))
    cal = _whkm_calibration_refresh(session)
    return {"added": added, "readings": len(by_id),
            "whkm_calibration": {"factor": cal["factor"], "n": cal["n"]}}


@router.get("/accuracy")
def accuracy(
    target_pct: float = Query(2.0, gt=0, allow_inf_nan=False),
    since_charge_kwh: float | None = Query(None, gt=0, allow_inf_nan=False),
    since_charge_km: float | None = Query(None, gt=0, allow_inf_nan=False),
    session: Session = Depends(get_session),
):
    """How far this app is from the car, decomposed, over every recorded pair.

    THE FIRST THING TO KNOW is that battery % and Wh/km are not two
    independent accuracy questions. The trip card derives soc_used_pct as
    energy / capacity (see driving.recent_trips), so both are the same energy
    figure divided by two different constants. There are only two independent
    measurements to be wrong about: ENERGY and DISTANCE.

        Wh/km error  =  energy error  -  distance error
        battery % error = energy error - capacity error

    THE SECOND is that both of this app's errors are ABSOLUTE, not
    proportional — a roughly fixed number of kWh and of kilometres per trip,
    from arrival tails, blind heads and trip windows that differ from the
    car's by a few seconds at each end. Divided by a long trip they vanish;
    divided by a short one they dominate. That is why the same app reads
    within 3% on a 44 km drive and 28% out on a 4 km one, with nothing having
    changed in between.

    So the target is reported per trip AND as the trip length at which the
    measured offsets fall inside it, which is the only form of the question
    with a stable answer.

    THE THIRD is that the car is not an infinitely precise reference. Its
    "% consumed" is shown to a tenth, so a trip consuming 1.0% carries +/-5%
    of reference uncertainty before this app is even consulted. A 2% claim
    about such a trip cannot be tested, in either direction, and this reports
    where that floor sits rather than pretending the comparison is clean.

    ``since_charge_kwh`` and ``since_charge_km`` add the best comparison
    available, and the one every per-trip figure above is a noisy sample of:
    the car's Since Charge panel against this app's own total for the same
    window. Both sides then span tens of kilowatt-hours, so the tenth-of-a-unit
    display that makes a single short trip untestable costs a fraction of a
    percent here.

    DRIVING ONLY on both sides. The car's Since Charge kWh excludes parked
    consumption — that sits on its Park tab, and was 2.2% against the Drive
    tab's 29.0% on the reading that prompted this. So the app's side sums
    trips and leaves vampire drain out; including it would compare 31.2% of a
    pack against 29.0% and call the difference an error.

    Read-only.
    """
    import json as _json

    vehicle = _first_vehicle(session)
    capacity_kwh, _ = _usable_capacity(session, vehicle, get_settings())
    try:
        rows = _json.loads(state.get(session, state.CAR_READINGS_KEY) or "[]")
    except ValueError:
        rows = []
    if not rows:
        return {"trips": 0,
                "how": "Add pairs with /api/add-car-reading?readings=<id>:<km>:<pct>:<wh_per_km>"}

    out, d_err, e_err = [], [], []
    # The climate/accessory model, judged against the car's own breakdown.
    #
    # driving_only_kwh subtracts the loads that run on a clock rather than on
    # distance, and until the Consumption panel was recorded there was nothing
    # to check it against — it was fitted constants answering to nobody. The
    # car states the answer directly: what it bills to Driving is what this
    # model is trying to leave behind.
    split_err = []
    for r in rows:
        d = session.get(Drive, int(r["drive_id"]))
        if d is None or not d.distance_km or not d.energy_used_kwh:
            continue
        car_kwh = r["wh_per_km"] * r["km"] / 1000.0
        app_whkm = d.energy_used_kwh * 1000.0 / d.distance_km
        app_pct = d.energy_used_kwh / capacity_kwh * 100.0 if capacity_kwh else None
        dk, ek = d.distance_km - r["km"], d.energy_used_kwh - car_kwh
        d_err.append(dk)
        e_err.append(ek)
        out.append({
            "drive_id": d.id,
            "route": f"{d.start_location} → {d.end_location}",
            "km": [round(d.distance_km, 2), r["km"]],
            "kwh": [round(d.energy_used_kwh, 2), round(car_kwh, 2)],
            "pct": [round(app_pct, 1) if app_pct else None, r["pct"]],
            "wh_per_km": [round(app_whkm), round(r["wh_per_km"], 1)],
            "distance_err_km": round(dk, 3),
            "energy_err_kwh": round(ek, 3),
            "wh_per_km_err_pct": round((app_whkm - r["wh_per_km"]) / r["wh_per_km"] * 100.0, 1),
            "pct_err_points": round(app_pct - r["pct"], 2) if app_pct else None,
            # What the car's own tenth-of-a-percent display allows, before
            # this app is consulted at all. A claim tighter than this about
            # this trip is untestable rather than true or false.
            "reference_floor_pct": round(0.05 / r["pct"] * 100.0, 1),
            "blind_km": round(d.start_recovered_km or 0.0, 2),
            "within_target": abs((app_whkm - r["wh_per_km"]) / r["wh_per_km"] * 100.0) <= target_pct,
        })
        if r.get("driving_pct") is not None and capacity_kwh and d.duration_min:
            # Both sides as the non-propulsion kWh, because that is the
            # quantity the model produces. The car's is everything it did not
            # bill to Driving: climate, accessories, and the elevation credit
            # this app has no way to see.
            car_driving = float(r["driving_pct"]) / 100.0 * capacity_kwh
            car_other = car_kwh - car_driving
            app_driving = sync_mod.driving_only_kwh(
                d.energy_used_kwh, d.duration_min, d.outside_temp_c,
                d.climate_min, d.distance_km)
            app_other = d.energy_used_kwh - app_driving
            hours = max(d.duration_min, 1.0) / 60.0
            out[-1]["non_propulsion_kwh"] = [round(app_other, 3), round(car_other, 3)]
            out[-1]["non_propulsion_kw"] = [round(app_other / hours, 3),
                                            round(car_other / hours, 3)]
            # What the car's own display allows, expressed in the same units.
            # Its Consumption lines are whole tenths of a percent, so on a
            # short drive the rounding alone outweighs anything this model
            # could be wrong by: the 12-minute trip of 11 September carries a
            # 0.17 kW floor against an effect size near 0.25. Reported per
            # reading, and kept out of the aggregate below, because averaging
            # a measurement with its own noise does not make it one.
            floor_kw = round(0.05 / 100.0 * capacity_kwh / hours, 3)
            out[-1]["kw_floor"] = floor_kw
            if r.get("climate_pct") is not None:
                out[-1]["climate_kw"] = [
                    round(sync_mod.climate_kwh(
                        d.duration_min, d.outside_temp_c,
                        1.0 if (d.climate_min is None or d.climate_min > 0) else 0.0)
                        / hours, 3),
                    round(float(r["climate_pct"]) / 100.0 * capacity_kwh / hours, 3)]
            if floor_kw <= CLIMATE_JUDGE_MAX_FLOOR_KW:
                split_err.append((app_other - car_other) / hours)
            else:
                out[-1]["kw_excluded"] = "the car's own rounding is larger than the effect"
    if not out:
        return {"trips": 0, "note": "None of the recorded readings match a trip with energy."}

    def _mid(xs):
        return round(percentile(sorted(xs), 0.5), 3)

    # The offsets as absolute quantities, which is the form they actually take.
    # Median rather than mean so one badly reconstructed trip cannot set the
    # figure every conclusion below rests on.
    dist_off, energy_off = _mid(d_err), _mid(e_err)
    # And the trip length at which those offsets fall inside the target. Wh/km
    # error is the energy offset over the trip's energy MINUS the distance
    # offset over its distance, so both are expressed per kilometre at this
    # car's own rate and the length follows directly.
    rate = _mid([r["wh_per_km"] for r in rows]) / 1000.0
    per_km = abs(energy_off / rate - dist_off)
    window = None
    if since_charge_kwh and since_charge_km:
        last = session.scalars(
            select(Charge).where(Charge.vehicle_id == vehicle.id)
            .order_by(Charge.end_time.desc()).limit(1)).first()
        if last is None or last.end_time is None:
            window = {"note": "No charge on record to measure a window from."}
        else:
            since = session.scalars(
                select(Drive).where(Drive.vehicle_id == vehicle.id,
                                    Drive.start_time >= last.end_time)).all()
            app_kwh = sum(d.energy_used_kwh or 0.0 for d in since)
            app_km = sum(d.distance_km or 0.0 for d in since)
            window = {
                "since": last.end_time.isoformat(timespec="minutes"),
                "trips": len(since),
                # Priced rather than measured trips are counted but named: they
                # were estimated from this car's own median, so a window
                # containing them is testing that median as much as anything.
                "priced_trips": sum(1 for d in since
                                    if getattr(d, "energy_estimated", False)),
                "kwh": [round(app_kwh, 2), since_charge_kwh],
                "km": [round(app_km, 1), since_charge_km],
                "kwh_err_pct": (round((app_kwh - since_charge_kwh)
                                      / since_charge_kwh * 100.0, 1)
                                if since_charge_kwh else None),
                "km_err_pct": (round((app_km - since_charge_km)
                                     / since_charge_km * 100.0, 1)
                               if since_charge_km else None),
                "wh_per_km": [round(app_kwh * 1000.0 / app_km) if app_km else None,
                              round(since_charge_kwh * 1000.0 / since_charge_km)],
                # What the car's own display allows on figures this size —
                # a fraction of what a single short trip carries.
                "reference_floor_pct": round(0.05 / since_charge_kwh * 100.0, 2),
                "driving_only": "Vampire drain excluded from the app's side, "
                                "because the car's Since Charge kWh excludes "
                                "its own Park tab.",
            }
    return {
        "trips": len(out),
        "target_pct": target_pct,
        "since_charge": window,
        "capacity_kwh": capacity_kwh,
        "median_distance_error_km": dist_off,
        "median_energy_error_kwh": energy_off,
        "per_trip_median_err_pct": _mid([abs(r["wh_per_km_err_pct"]) for r in out]),
        # The length at which the PER-TRIP offsets fall inside the target.
        # Only meaningful while those offsets are the app's — see the verdict
        # below, which is the whole reason this is no longer the headline.
        "target_met_above_km": round(per_km / (target_pct / 100.0), 1) if per_km else None,
        "within_target": sum(1 for r in out if r["within_target"]),
        # Which recent trips have no car reading yet. The pairs collected so
        # far were chosen by a person noticing something, and every one reads
        # high while the window they sit inside reads +0.5% — eight positives
        # from a distribution centred near zero is a coincidence at 1 in 256,
        # so they sample the tail rather than the trips. Per-trip SCATTER
        # cannot be estimated from a set selected on the value of the thing
        # being measured, and scatter is the whole question once the window
        # has settled the mean.
        #
        # So this says what is missing, to be captured because it is next
        # rather than because it looks wrong.
        "unmeasured_recent": [
            {"drive_id": d.id,
             "route": f"{d.start_location} → {d.end_location}",
             "start": d.start_time.isoformat(timespec="minutes"),
             "km": round(d.distance_km, 1)}
            for d in session.scalars(
                select(Drive).where(Drive.vehicle_id == vehicle.id)
                .order_by(Drive.start_time.desc()).limit(12)).all()
            if d.id not in {int(r["drive_id"]) for r in rows} and d.distance_km
        ],
        # WHICH FIGURE TO BELIEVE. A per-trip comparison contains the app's
        # error, the car's tenth-of-a-unit display, and any energy this app
        # attributed to the neighbouring trip instead of this one. A whole
        # charge cycle contains only the first: the display rounding shrinks
        # with the size of the number, and a boundary misplaced between two
        # trips cancels inside a window holding both.
        #
        # So when the window disagrees with the per-trip median, the window is
        # the app's accuracy and the difference is the other two. Measured:
        # 0.5% over 103 km and twelve trips, against a per-trip median of
        # 4.9% and not one of eight trips inside 2%. Reading the second as
        # this app's error would have sent a week of tuning at a constant
        # that is already right to half a percent.
        "verdict": (
            f"Over a whole charge cycle this app is within "
            f"{abs(window['kwh_err_pct'])}% on energy and "
            f"{abs(window['km_err_pct'])}% on distance. The per-trip median of "
            f"{_mid([abs(r['wh_per_km_err_pct']) for r in out])}% is mostly the "
            f"car's own per-trip rounding and energy attributed to the "
            f"neighbouring trip — both of which cancel over a window. Trust the "
            f"window."
            if window and window.get("kwh_err_pct") is not None
            and abs(window["kwh_err_pct"]) * 2 < _mid([abs(r["wh_per_km_err_pct"]) for r in out])
            else "No window comparison supplied, so only per-trip figures are "
                 "available — and those carry the car's own rounding and any "
                 "energy attributed to the neighbouring trip. Pass "
                 "since_charge_kwh and since_charge_km for the measurement "
                 "that isolates this app's own error."),
        "note": ("Battery % and Wh/km are the same energy figure over two "
                 "different constants — see this endpoint's docs. The two "
                 "independent errors are energy and distance."),
        # The climate/accessory model against the car's own breakdown, in kW
        # because that is the form both sides are actually a rate of — a
        # kilowatt-hour error on a hundred-minute crawl and on a ten-minute
        # hop are the same mistake at very different sizes.
        #
        # Positive means this app subtracts MORE than the car bills to
        # everything-but-driving, which understates propulsion and drags
        # driving_wh_per_km down with it.
        "climate_model": ({
            "trips": len(split_err),
            "kw_err": round(sum(split_err) / len(split_err), 3),
            **{k: v for k, v in _totals_significance(split_err).items()
               if k != "kwh_err_verdict"},
            "verdict": _totals_significance(split_err)["kwh_err_verdict"],
            "how": ("Record the Consumption panel with the trip: "
                    "/api/add-car-reading?readings=<id>:<km>:<pct>:<wh_per_km>"
                    ":<driving_pct>:<climate_pct>"),
        } if split_err else {
            "trips": 0,
            "how": ("Nothing to judge the climate model on yet. Add the "
                    "Consumption panel's Driving and Climate percentages to a "
                    "reading: /api/add-car-reading?readings=<id>:<km>:<pct>"
                    ":<wh_per_km>:<driving_pct>:<climate_pct>"),
        }),
        "readings": out,
    }

@router.api_route("/set-charge-billed", methods=["GET", "POST"])
def set_charge_billed(
    charge_id: int = Query(...),
    kwh: float = Query(..., gt=0, allow_inf_nan=False),
    paid: float | None = Query(None, ge=0, allow_inf_nan=False),
    session: Session = Depends(get_session),
):
    """Record what a charger's receipt said: energy delivered, and paid.

    The car reports the energy that reached its pack. A charger bills what
    left the dispenser, and the onboard conversion sits between the two — so
    pricing the car's figure under-charges every AC session by the loss.
    Measured, 3 Sep at Intel PG15: 17.194 kWh delivered and MYR 13.93 paid
    against 16 kWh into the pack, a 7% under-charge on that session and on
    every trip costed from it.

    Nothing in the vehicle API sees the meter, so this cannot be fitted, only
    told. ``paid`` is the total actually charged — after any membership
    discount, since that is what left your account — and becomes this
    session's cost outright.

    Each receipt also measures a loss nothing else here can: CHARGER TO PACK,
    delivered over what arrived. That is not the constant this app already
    carries. sync.CHARGE_EFFICIENCY is PACK TO USABLE — the round trip
    between energy stored and energy you get back out — and it is applied to
    a figure that is already pack-side, so the two describe different halves
    of the same journey and multiply rather than compete.

        wall -> pack   this measurement, 0.931 on the first receipt
        pack -> wheels sync.CHARGE_EFFICIENCY, 0.96
        wall -> wheels the product, about 0.89

    The first version of this reported the two side by side as though one
    were a check on the other. They are not comparable, and reading them that
    way would put the capacity constant 3% out on the strength of a number
    that says nothing about it.
    """
    charge = session.get(Charge, charge_id)
    if charge is None:
        raise HTTPException(404, f"No charge {charge_id}.")
    pack = charge.energy_added_kwh or 0.0
    # A meter cannot deliver less than reached the pack, and a 60%-efficient
    # onboard charger does not exist. Either end means the receipt and the
    # session do not belong together.
    if pack and not 0.60 <= pack / kwh <= 1.02:
        raise HTTPException(
            422, f"{kwh} kWh delivered against {pack:.2f} kWh into the pack is "
                 f"{pack / kwh * 100:.0f}% efficient — that receipt is not this "
                 f"session.")
    charge.billed_kwh = kwh
    if charge.charge_type == "DC":
        session.flush()
        pricing_prefs.learn_dc_loss(session)
    if paid is not None:
        charge.cost = round(paid, 2)
        charge.is_free = paid == 0
        charge.price_source = "receipt"
    session.commit()

    told = session.scalars(
        select(Charge).where(Charge.billed_kwh > 0)).all()
    effs = sorted((c.energy_added_kwh or 0.0) / c.billed_kwh
                  for c in told if c.energy_added_kwh)
    return {
        "charge_id": charge_id,
        "billed_kwh": kwh,
        "pack_kwh": round(pack, 3),
        "cost": charge.cost,
        "wall_to_pack": round(pack / kwh, 3) if pack else None,
        "receipts": len(effs),
        "median_wall_to_pack": round(percentile(effs, 0.5), 3) if effs else None,
        # Named so it cannot be read as a check on the figure above. It
        # describes the OTHER half of the journey and is applied to a
        # pack-side number, so the two multiply.
        "pack_to_wheels": sync_mod.CHARGE_EFFICIENCY,
        "wall_to_wheels": (round(pack / kwh * sync_mod.CHARGE_EFFICIENCY, 3)
                           if pack else None),
        "note": ("Cost set from the receipt. Trips drawing on this charge "
                 "reprice automatically." if paid is not None else
                 "Delivered energy recorded; cost unchanged. Pass &paid= to "
                 "set what you were actually billed."),
    }

@router.get("/capacity-evidence")
def capacity_evidence(
    min_swing_pct: float = Query(15.0, ge=1.0, le=90.0, allow_inf_nan=False),
    session: Session = Depends(get_session),
):
    """What this car's own charges say its usable pack is.

    The constant in use comes from spec minus measured degradation, and four
    readings off the car's energy screen have disagreed with it the same way
    every time — 69.01, 68.69, 68.14, 68.82 against 69.5. Four screenshots is
    a thin basis for changing a number every kWh and every ringgit depends on,
    and the arithmetic behind them has already been revised twice.

    Every charge is an independent measurement of the same quantity and none
    have been looked at. A session adds a known energy and moves SoC a known
    amount; the ratio is the pack. No screenshots, no window bookkeeping, and
    the sample grows on its own.

    The precision is the whole story, so it is reported rather than assumed.
    SoC is whole percent, so a session's ratio is only as sharp as its SWING:
    a 40-point charge resolves the pack to about +/-1%, a 5-point charge to
    +/-10% and says nothing. That is the same quantisation lesson the parked
    rate had to learn the hard way — a fit over samples too small to measure
    returns a confident number built from rounding.

    ``min_swing_pct`` sets the floor for the headline figure. Every session is
    listed regardless, with its own precision, so the excluded ones can be
    seen rather than silently dropped.

    Read-only, and deliberately not wired into the capacity actually used:
    this is evidence for a decision, not the decision.
    """
    vehicle = _first_vehicle(session)
    in_use, source = _usable_capacity(session, vehicle, get_settings())
    charges = session.scalars(
        select(Charge).where(Charge.vehicle_id == vehicle.id)
        .order_by(Charge.start_time.desc())
    ).all()

    rows: list[dict[str, Any]] = []
    for c in charges:
        swing = (c.end_soc or 0) - (c.start_soc or 0)
        if swing <= 0 or not c.energy_added_kwh:
            continue
        implied = c.energy_added_kwh / (swing / 100.0)
        # A charger reports what went IN; the efficiency correction is what
        # reached the pack. sync.implied_capacity_kwh applies this, and
        # reporting the uncorrected figure here made the evidence disagree
        # with the estimator it is evidence for. Applied to every charge type
        # since the split between them turned out not to exist — see
        # sync.CHARGE_EFFICIENCY.
        implied *= sync_mod.CHARGE_EFFICIENCY
        # One SoC point at each end when the ends are whole percent (polled);
        # the stream reports Soc to a fraction, and there it is the 0.1 a
        # displayed reading resolves to, not a whole point.
        whole = (float(c.start_soc or 0).is_integer()
                 and float(c.end_soc or 0).is_integer())
        precision = (1.0 if whole else 0.1) / swing * 100.0
        rows.append({
            "charge_id": c.id, "at": c.start_time.isoformat(timespec="minutes"),
            # Which correction was applied, and the only way to read the
            # result: DC rows are already pack-side, AC rows carry the
            # efficiency factor, and mixing them without knowing which is which
            # makes the number uninterpretable.
            "charge_type": c.charge_type or "AC",
            "soc": [c.start_soc, c.end_soc], "swing_pct": round(swing, 1),
            "energy_added_kwh": round(c.energy_added_kwh, 3),
            "implied_capacity_kwh": round(implied, 2),
            "precision_pct": round(precision, 1),
            "counts": swing >= min_swing_pct,
        })

    good = sorted(r["implied_capacity_kwh"] for r in rows if r["counts"])
    headline = round(percentile(good, 0.5), 2) if good else None
    # The widest sessions on their own. Measured on this car's history the
    # precision column predicts the scatter almost exactly — sessions of 50
    # points and up agreed to 1.3%, 15-49 points to 3.0%, and under 15 points
    # spanned 22.3% — so the tightest subset is worth reporting separately
    # rather than being averaged in with samples an order of magnitude vaguer.
    widest = sorted(r["implied_capacity_kwh"] for r in rows if r["swing_pct"] >= 50)
    return {
        "in_use": {"kwh": in_use, "source": source},
        "min_swing_pct": min_swing_pct,
        "charges_seen": len(rows),
        "charges_counted": len(good),
        "median_implied_kwh": headline,
        "range_kwh": [good[0], good[-1]] if good else None,
        "widest_sessions": {
            "count": len(widest),
            "median_kwh": round(percentile(widest, 0.5), 2) if widest else None,
            "range_kwh": [widest[0], widest[-1]] if widest else None,
        },
        # The energy a charger reports is what went IN. Any of it lost to heat
        # never reached the pack, so this reads HIGH by exactly that much —
        # which matters, because the constant it is being compared against is
        # already suspected of reading high.
        "caveat": (f"Every session carries the {sync_mod.CHARGE_EFFICIENCY} "
                   f"efficiency correction, same as sync.implied_capacity_kwh, "
                   f"so these are pack-side figures rather than charger-side. "
                   f"Check them against screen_side, which is the only "
                   f"reading here that does not pass through it."),
        "screen_side": _screen_capacity(session),
        "stream_side": _stream_capacity(session),
        "energy_basis_agreement": _energy_basis_agreement(session, vehicle),
        # The charge-side figures split by how the car was plugged in. They
        # should not: charge_energy_added is the same quantity either way. That
        # they DO is the evidence about the correction above, so it is reported
        # rather than left to be reconstructed from the rows by hand.
        "by_charge_type": {
            kind: {
                "count": len(v),
                "median_kwh": round(percentile(sorted(v), 0.5), 2) if v else None,
            }
            for kind, v in (
                ("AC", [r["implied_capacity_kwh"] for r in rows
                        if r["counts"] and r["charge_type"] != "DC"]),
                ("DC", [r["implied_capacity_kwh"] for r in rows
                        if r["counts"] and r["charge_type"] == "DC"]),
            )
        },
        "charges": rows[:40],
        "note": ("No charge has a swing wide enough to measure with — raise the "
                 "sample by charging in bigger sessions, or lower min_swing_pct "
                 "and read the precision column."
                 if not good else None),
    }


# The widest a streamed session must swing on the car's displayed % to count.
# Same reasoning as the charge-side floor: the % is the divisor, and its
# resolution over a narrow swing is the whole error.
STREAM_CAPACITY_MIN_SWING = 20.0


def _stream_capacity(session: Session) -> dict[str, Any]:
    """The usable pack as the car's own two gauges divide it.

    A streamed charge records how far EnergyRemaining rose and how far the
    displayed % (BatteryLevel) rose. Their ratio is kWh per displayed
    percent — exactly the conversion the car's Energy screen makes, which is
    what the screenshot readings measure by hand — with no charger
    efficiency in it, because both are read off the pack itself.

    Used by _usable_capacity, after the screen readings and before the
    charge-meter median, once a session has both ends paired. Seen agreeing
    with screen_side first: 67.74 against 68.33 on 11 October.
    """
    import json as _json

    try:
        charges = _json.loads(state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
    except ValueError:
        charges = []
    rows = []
    for c in charges:
        e, a, b = c.get("kwh_pack_level"), c.get("level_start"), c.get("level_end")
        paired = False
        p0, p1 = c.get("level_pair_start"), c.get("level_pair_end")
        if p0 and p1 and len(p0) == 2 and len(p1) == 2:
            # Both ends read at one instant each — the measure to trust.
            # The session's own first/last values can be a minute apart.
            a, b, e = p0[0], p1[0], round(float(p1[1]) - float(p0[1]), 3)
            paired = True
        if e is None or a is None or b is None:
            continue
        swing = float(b) - float(a)
        if swing <= 0 or e <= 0:
            continue
        # Whole-percent readings resolve to a point at each end; finer ones to
        # a tenth. EnergyRemaining's own 0.02 kWh step is added on top.
        step = 1.0 if float(a).is_integer() and float(b).is_integer() else 0.1
        rows.append({
            "at": c.get("start_time"),
            "level": [a, b], "swing_pct": round(swing, 1),
            "kwh_pack_level": round(float(e), 3),
            "implied_capacity_kwh": round(float(e) / swing * 100.0, 2),
            "precision_pct": round((step / swing + 0.02 / float(e)) * 100.0, 2),
            "paired": paired,
            "counts": swing >= STREAM_CAPACITY_MIN_SWING,
        })
    good = sorted(r["implied_capacity_kwh"] for r in rows if r["counts"])
    return {
        "sessions": len(rows),
        "counted": len(good),
        "min_swing_pct": STREAM_CAPACITY_MIN_SWING,
        "median_kwh": round(percentile(good, 0.5), 2) if good else None,
        "range_kwh": [good[0], good[-1]] if good else None,
        "rows": rows[-20:],
        "note": (None if good else
                 "No streamed charge with the displayed % at both ends yet — "
                 "the next charge of 20 points or more will be the first."),
    }


def _car_rated_line(driving: dict, balance: dict | None, battery: dict,
                    capacity_kwh: float) -> None:
    """The car's own "X% more / less than Rated", on each recent trip and on
    the since-charge balance.

    The car's Energy screen states it in battery points, not as a ratio: the %
    consumed minus the % that distance would cost at rated range. Rated is the
    car's 100% range, which the battery-health projection already measures
    from the stream's RatedRange against SoC — 453 km on this car, which
    reproduced every screen checked on 1 October to the 0.1 the car rounds to
    (8.0 km at 2.2%: +0.4; 9.5 km at 1.5%: -0.6). So this needs no
    screenshot; it is the car's own line, recomputed from what it streams.
    """
    full = battery.get("est_full_range_km") if battery.get("available") else None
    if not full or not capacity_kwh:
        return
    full = float(full)
    for t in (driving.get("recent_trips") or []) if driving.get("available") else []:
        km, kwh = t.get("distance_km"), t.get("energy_kwh")
        if not km or kwh is None:
            continue
        rated = float(km) / full * 100.0
        t["rated_pct"] = round(rated, 2)
        # Against the trip's own % used (the car's drop where the trip has
        # it), as the car states it; else energy over capacity.
        used = t.get("soc_used_pct")
        t["vs_rated_pts"] = round((float(used) if used is not None
                                   else float(kwh) / capacity_kwh * 100.0) - rated, 1)
    # The car's Drive tab, since its last charge, counts driving and leaves
    # parked drain to the Park tab — so the trip side, not Battery Used.
    if (balance and balance.get("used_pct") is not None
            and balance.get("trip_kwh") is not None and driving.get("total_distance_km")):
        rated = float(driving["total_distance_km"]) / full * 100.0
        balance["drive_pct"] = round(float(balance["trip_kwh"]) / capacity_kwh * 100.0, 1)
        balance["rated_pct"] = round(rated, 2)
        balance["vs_rated_pts"] = round(balance["drive_pct"] - rated, 1)


@router.get("/self-check")
def self_check(days: int = Query(30, ge=1, le=730),
               session: Session = Depends(get_session)):
    """One verdict on whether anything actually needs a human.

    This exists because the workflow around it had gone wrong. Every audit was
    starting from a photograph of the car\'s own screen, which meant a
    discrepancy of any size looked equally like a defect, and repairs were
    being run daily for differences the app was never going to be able to
    close. The distinction that matters is not big or small — it is whether
    the app can SEE the answer.

    So findings are sorted into two lists and only one of them is work.

    ``actionable`` is where evidence exists inside the app: a parked reading
    past a recorded stop, an odometer hole between two trips, a charge whose
    implied capacity is impossible. Each carries the URL that fixes it.

    ``inherent`` is where it does not, and no amount of checking will change
    that. The clearest case is this car\'s home car park: the signal dies at
    the ramp and does not return until the street next morning, so the drive
    into the bay is never observed by anything. It is estimated from the
    median of what that place has actually measured, which is right on average
    and out by a couple of hundred metres about half the time — and that
    residual lands on the next trip, whose totals then read long by the same
    amount the arrival read short. Nothing is lost and nothing can be
    recovered; repairing it moves a rounding error between two rows.

    A day with an empty ``actionable`` list needs nothing done, whatever the
    car\'s screen says to the third decimal.
    """
    vehicle = _first_vehicle(session)
    settings = get_settings()
    capacity_kwh, _ = _usable_capacity(session, vehicle, settings)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = list(session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time >= since).order_by(Drive.start_time)))
    readings = list(session.scalars(
        select(BatteryReading).where(BatteryReading.vehicle_id == vehicle.id,
                                     BatteryReading.ts >= since)
        .order_by(BatteryReading.ts)))
    charges = list(session.scalars(
        select(Charge).where(Charge.vehicle_id == vehicle.id,
                             Charge.start_time >= since)))

    actionable: list[dict] = []
    inherent: list[dict] = []
    told_tails = {p.name.strip().lower(): (p.arrival_tail_km or 0.0)
                  for p in session.scalars(select(Place)).all()}

    # 1. Ground the car was SEEN resting on that no trip claims. The one
    # finding here backed by a measurement rather than a model.
    cont = driving_analysis.odometer_continuity(drives, readings)
    for g in cont.get("gaps") or []:
        km = g["unrecorded_km"]
        row = {"what": "stop recorded short of where the car was seen",
               "drive_id": g["drive_id"], "km": km, "route": g["route"]}
        if g.get("last_at_recorded"):
            # Seen AT the recorded stop first, and further on only later — a
            # move during the park, not an arrival the poll missed. Real, and
            # nothing here can say what it was.
            row["why"] = (f"the car was parked at the recorded stop as late as "
                          f"{g['last_at_recorded']} and was {km} km further on "
                          f"by {g['observed_at']} — a move during the park")
            inherent.append(row)
        elif g.get("claimed_by_departure"):
            # The next trip already reclaimed this ground as its blind
            # departure head, so nothing is missing — it is merely held by the
            # trip that drove it. Repairing would move it to the arriving trip
            # and make both figures worse.
            row["why"] = (f"the next trip already recovered "
                          f"{g.get('claimed_by_next_km')} km of blind departure "
                          f"over this ground — it is claimed, not lost")
            inherent.append(row)
        elif km <= sync_mod.ARRIVAL_EST_MAX_KM:
            row["fix"] = ("/api/repair-arrivals?apply=1 — the nightly job "
                          "already does this; run it only to see it sooner")
            actionable.append(row)
        else:
            # Past the arrival cap it is likelier a drive nobody logged, and
            # which of the two it was cannot be settled from inside the app.
            row["why"] = (f"{km} km is past ARRIVAL_EST_MAX_KM "
                          f"({sync_mod.ARRIVAL_EST_MAX_KM}) — an unlogged drive "
                          f"and a lost arrival look identical from here")
            inherent.append(row)

    for d in drives:
        dist = d.distance_km or 0.0
        blind = d.start_recovered_km or 0.0
        # 2. Energy the app declined to report rather than invent.
        if dist > 0 and not d.energy_used_kwh:
            inherent.append({
                "what": "energy not reported", "drive_id": d.id,
                "route": f"{d.start_location} → {d.end_location}",
                "why": ("more than half this trip was reclaimed without a "
                        "matching battery reading, so its energy was never "
                        "measured" if blind > dist * sync_mod.BLIND_DISTANCE_MAX_SHARE
                        else "the battery reading implies an impossible Wh/km "
                             "for the distance"),
            })
        # 3. An arrival still standing on an estimate. Only worth a human when
        # a reading exists to check it against, which case (1) already catches.
        elif d.end_est_km and not d.end_est_verified:
            inherent.append({
                "what": "arrival distance still estimated", "drive_id": d.id,
                "km": d.end_est_km,
                # Where the figure came from, because the two provenances
                # warrant different confidence and the row previously claimed
                # the fitted one for both. A told value came from the car's own
                # trip meter and is the better number; a fitted one is a median
                # over the tails a poll happened to catch, which is blind to
                # the long ones by construction (see set-arrival-tail).
                "why": ("no poll ever saw the car parked here, so the drive "
                        "into the bay is unobserved — "
                        + ("this place was TOLD its tail, so the figure is "
                           "measured against the car's own trip meter"
                           if (told_tails.get((d.end_location or "").strip().lower()) or 0) > 0
                           else "the estimate is the median of what this place "
                                "has measured")),
            })

    # 4. A charge whose implied pack size cannot be right invalidates every
    # kWh derived from it, unlike anything above.
    for c in charges:
        implied = getattr(c, "implied_capacity_kwh", None)
        if implied and not 45.0 <= implied <= 95.0:
            actionable.append({
                "what": "charge implies an impossible pack size",
                "charge_id": c.id, "implied_capacity_kwh": round(implied, 1),
                "fix": "/api/capacity-evidence — check before it moves the fit",
            })

    return {
        "days": days,
        "trips_checked": len(drives),
        "readings_checked": len(readings),
        "capacity_kwh": round(capacity_kwh, 1),
        "verdict": ("Nothing to do." if not actionable else
                    f"{len(actionable)} item(s) the app has evidence to fix."),
        "actionable": actionable,
        "inherent": inherent,
        "note": ("`inherent` is not a to-do list. Those are quantities nothing "
                 "in the API can observe; the totals across the trips either "
                 "side of them are already right."),
    }


# The thresholds the matrix can be tuned on. Defined once and read by both the
# writer and the reader, because two copies of a key list is how a saved value
# disappears.
MODE_CUT_KEYS = ("constant_ratio_min", "slow_ratio_min", "heavy_idle_share_max",
                 "highway_max_kmh", "highway_avg_kmh",
                 "fast_max_kmh", "fast_avg_kmh",
                 "efficiency_weight", "heat_pct_per_c",
                 "sh_min_stops", "sh_crawl_share", "sh_idle_min")


def _mode_cuts(session: Session) -> dict[str, float]:
    """Where the driving conditions are cut from one another.

    Read from the settings table rather than compiled in, because these
    describe a person's roads and traffic rather than a property of the car.
    The boundary between a slow city drive and a heavy one is a local fact,
    and it should be tunable without a deploy — the model is only useful if
    its owner can make it match what they actually see out of the window.
    """
    import json as _json

    try:
        raw = _json.loads(state.get(session, state.MODE_THRESHOLDS_KEY) or "{}")
    except ValueError:
        return {}
    out = {}
    # One list, named once. Keeping a second copy of these names in the reader
    # is what let a threshold save and then vanish: the writer accepted the new
    # keys while this still filtered for the old ones, so the value was stored
    # and silently dropped on the way back out.
    for k in MODE_CUT_KEYS:
        try:
            if raw.get(k) is not None:
                out[k] = float(raw[k])
        except (TypeError, ValueError):
            continue
    return out


def _classify_cuts(session: Session, vehicle_id: int | None = None) -> dict[str, float]:
    """The saved cut-points plus this car's measured reference Wh/km per road
    type — what every CLASSIFYING caller passes to drive_mode.

    Kept apart from _mode_cuts because set_mode_thresholds starts from that
    one and saves what it returns: measured references would be frozen into
    the settings there and never move again as the car's history grows.
    Measured from the cached streamed history (_efficiency_peers), so this
    costs no query of its own on a warm cache.
    """
    cuts = dict(_mode_cuts(session))
    if vehicle_id is None:
        vehicle = session.scalars(select(Vehicle)).first()
        vehicle_id = vehicle.id if vehicle else None
    if vehicle_id is not None:
        cuts.update(driving_analysis.mode_references(
            _efficiency_peers(_full_history(session, vehicle_id)[0]), cuts))
    return cuts


@router.post("/driving-matrix/thresholds")
def set_mode_thresholds(payload: dict = Body(...),
                        session: Session = Depends(get_session)):
    """Move where the conditions are cut, and re-read the matrix underneath.

    Returns the matrix as it now stands rather than an acknowledgement, so a
    change can be judged against the trips it re-sorts instead of being
    applied blind.
    """
    import json as _json

    cuts = _mode_cuts(session)
    for k in MODE_CUT_KEYS:
        if payload.get(k) is None:
            continue
        try:
            v = float(payload[k])
        except (TypeError, ValueError):
            raise HTTPException(422, f"{k} must be a number")
        if (k.endswith("_ratio_min") or k.endswith("_share_max")) and not 0.0 < v <= 1.0:
            raise HTTPException(
                422, f"{k} is a share, so it must be between 0 and 1")
        if k.endswith("_kmh") and not 0.0 < v <= 300.0:
            raise HTTPException(422, f"{k} must be a plausible speed")
        if k == "efficiency_weight" and not 0.0 <= v <= 2.0:
            raise HTTPException(422, "efficiency_weight must be between 0 (off) and 2")
        if k == "heat_pct_per_c" and not 0.0 <= v <= 10.0:
            raise HTTPException(422, "heat_pct_per_c must be between 0 and 10")
        if k == "sh_min_stops" and not 1.0 <= v <= 50.0:
            raise HTTPException(422, "sh_min_stops must be between 1 and 50")
        if k == "sh_crawl_share" and not 0.0 < v <= 1.0:
            raise HTTPException(422, "sh_crawl_share is a share, between 0 and 1")
        if k == "sh_idle_min" and not 0.0 < v <= 120.0:
            raise HTTPException(422, "sh_idle_min must be between 0 and 120 minutes")
        cuts[k] = v
    con = cuts.get("constant_ratio_min", driving_analysis.MODE_CONSTANT_RATIO)
    slo = cuts.get("slow_ratio_min", driving_analysis.MODE_SLOW_RATIO)
    if con <= slo:
        raise HTTPException(
            422, "constant_ratio_min must be above slow_ratio_min — a trip "
                 "holding MORE of its peak speed is the more constant one, so "
                 "the constant cut is the higher number")
    # The speed bands are ordered too, and for the same reason: FH is tried
    # before CH and falls through to it, so a fast floor at or below the
    # highway floor would make CH unreachable rather than merely odd.
    # Spelled out rather than derived from the key names. The first version
    # built the constant names by string surgery and produced
    # MODE_FAST_MAXKMH — which would have raised AttributeError on the first
    # request that set a speed band, for no reason except cleverness.
    for fast_key, hw_key, fast_default, hw_default in (
            ("fast_max_kmh", "highway_max_kmh",
             driving_analysis.MODE_FAST_MAX_KMH,
             driving_analysis.MODE_HIGHWAY_MAX_KMH),
            ("fast_avg_kmh", "highway_avg_kmh",
             driving_analysis.MODE_FAST_AVG_KMH,
             driving_analysis.MODE_HIGHWAY_AVG_KMH)):
        fast = cuts.get(fast_key, fast_default)
        hw = cuts.get(hw_key, hw_default)
        if fast <= hw:
            raise HTTPException(
                422, f"{fast_key} must be above {hw_key} — Fast Highway sits "
                     f"above Constant Highway, and a floor at or below it would "
                     f"leave CH unreachable")
    state.put(session, state.MODE_THRESHOLDS_KEY, _json.dumps(cuts))
    session.commit()
    return driving_matrix(days=30, since_charge=False, session=session)


def _matrix_boundary(session: Session, vehicle_id: int):
    """An explicit "start the report here", set by hand. (datetime, kind) or None.

    Exists because the rows do not record WHICH CODE VERSION produced them.
    The telemetry cutover separates streamed trips from polled ones, and that
    is a real boundary the rows can answer; "trips written since the last round
    of fixes" is not — every telemetry-era row looks alike, and the fields the
    newest logic adds (out_temp_end_c, ended_on) are also absent from a perfectly
    current trip whose stream never reported them. So the boundary is one a
    person draws, and it is stored rather than compiled in.

    Drawn here and not by deleting the older trips, which is what was asked
    for. Deleting is irreversible against a history no API can re-serve, it
    takes the parked-drain fits down with it — purge_pre_telemetry measured 74
    gaps becoming 3 — and it would throw away the totals, costs and odometer
    continuity that every other page is built on, to change what ONE report
    averages. A boundary gets the same report and keeps all of that.

    ``last_trips`` resolves against telemetry-sourced trips only, so "the last
    9" cannot silently reach back into the polled era, and it resolves to the
    EARLIEST of those trips' start times — asking for more trips than exist
    gives the whole telemetry history rather than an error.
    """
    import json as _json

    try:
        raw = _json.loads(state.get(session, state.MATRIX_SINCE_KEY) or "{}")
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    n = raw.get("last_trips")
    if n:
        starts = session.scalars(
            select(Drive.start_time)
            .where(Drive.vehicle_id == vehicle_id, Drive.source == "telemetry")
            .order_by(Drive.start_time.desc()).limit(int(n))
        ).all()
        return (starts[-1], "last_trips") if starts else None
    since = raw.get("from")
    if since:
        try:
            return datetime.fromisoformat(str(since)), "from"
        except ValueError:
            return None
    return None


@router.post("/driving-matrix/window")
def set_matrix_window(payload: dict = Body(...),
                      session: Session = Depends(get_session)):
    """Confine the matrix to recent trips, and re-read it underneath.

    ``{"last_trips": 9}`` starts the report at the 9th-most-recent streamed
    trip; ``{"from": "2026-09-12"}`` starts it at a date; ``{}`` clears the
    boundary and goes back to the telemetry cutover. Reversible in every
    direction, which is the whole reason it exists rather than a delete.

    Answers with the matrix rather than an acknowledgement, for the same reason
    the threshold endpoint does: the cost of a narrow window is visible only in
    the report it produces. Watch ``parked_evidence`` in particular — the
    parked rows need 24 hours of 6-hour-plus parks per class, and nine trips is
    very unlikely to carry that, so narrowing the window is what takes PK, ID
    and SE blank.
    """
    import json as _json

    if payload.get("last_trips") is not None and payload.get("from") is not None:
        raise HTTPException(422, "give last_trips or from, not both — they are "
                                 "two ways of naming one boundary")
    keep: dict[str, Any] = {}
    if payload.get("last_trips") is not None:
        try:
            n = int(payload["last_trips"])
        except (TypeError, ValueError):
            raise HTTPException(422, "last_trips must be a whole number of trips")
        if not 1 <= n <= 2000:
            raise HTTPException(422, "last_trips must be between 1 and 2000")
        keep["last_trips"] = n
    elif payload.get("from") is not None:
        try:
            when = datetime.fromisoformat(str(payload["from"]))
        except ValueError:
            raise HTTPException(
                422, "from must be an ISO date or datetime, e.g. 2026-09-12 "
                     "or 2026-09-12T08:30")
        # Naive MYT wall-clock, like every stored timestamp — see sync.now_local.
        # A boundary in the future would empty the report rather than narrow it.
        if when.tzinfo is not None:
            when = when.replace(tzinfo=None)
        if when > sync_mod.now_local():
            raise HTTPException(422, "from is in the future — that empties the "
                                     "report rather than narrowing it")
        keep["from"] = when.isoformat(timespec="minutes")
    state.put(session, state.MATRIX_SINCE_KEY, _json.dumps(keep))
    session.commit()
    return driving_matrix(days=730, since_charge=False, session=session)


def _matrix_since(session: Session, vehicle_id: int, now: datetime, days: int,
                  since_charge: bool):
    """Where the driving matrix starts: (since, limited_by, cutover, drawn,
    last_charge). Shared by the matrix and its per-trip list so the two
    always cover the same trips."""
    asked_since = now - timedelta(days=days)
    cutover = session.scalar(
        select(func.min(Drive.start_time)).where(
            Drive.vehicle_id == vehicle_id, Drive.source == "telemetry"))
    # Three boundaries, and the LATEST wins: the days asked for, where streamed
    # history begins, and an explicit "start here" if one is set. Taking the
    # latest is what makes them compose — a boundary cannot drag the report back
    # into the polled era, and the cutover cannot widen one a person narrowed.
    bounds = [(asked_since, "days")]
    if cutover:
        bounds.append((cutover, "telemetry"))
    drawn = _matrix_boundary(session, vehicle_id)
    if drawn:
        bounds.append((drawn[0], "boundary"))
    # The dashboard's own window, so the matrix can answer for the same stretch
    # the cards above it are answering for.
    #
    # Worth the parameter because the two disagreeing is not a small confusion:
    # both report a parked figure, in percent of the same pack, and a reader
    # has no way to see that one of them reaches back past a charge and the
    # other does not. Measured on this car, an armed-Sentry park sitting in
    # that difference put 10.7% against 3.2% for what looked like the same
    # eleven trips.
    #
    # It composes like the rest rather than overriding them: a charge more
    # recent than the streamed history narrows the report to it, and one older
    # loses to the cutover, because there is no matrix to draw from trips that
    # do not exist.
    # The full row, not just its end_time — parked_share()'s anchor below
    # needs end_soc too, to measure the gap before the window's first drive
    # rather than leave it invisible.
    last_charge = None
    if since_charge:
        last_charge = session.scalar(
            select(Charge).where(Charge.vehicle_id == vehicle_id)
            .order_by(Charge.end_time.desc()).limit(1))
        if last_charge:
            bounds.append((last_charge.end_time, "charge"))
    since, limited_by = max(bounds, key=lambda pair: pair[0])
    return since, limited_by, cutover, drawn, last_charge


@router.get("/parked-gaps")
def parked_gaps(days: int = Query(90, ge=1, le=730),
                since_charge: bool = True,
                session: Session = Depends(get_session)):
    """Every park the matrix's PK row (and the since-charge card) is built
    from: its times, the trips either side, the SoC or energy readings, how it
    was measured, and — where it was left out — why. For tracing a parked
    total that disagrees with the car's own Park tab to the park responsible.
    """
    m = driving_matrix(days=days, since_charge=since_charge, parks=True, session=session)
    share = m.get("parked_share") or {}
    return {
        "window": m.get("window"),
        "capacity_kwh": m.get("capacity_kwh"),
        "total": {k: (share.get("total") or {}).get(k)
                  for k in ("pct", "kwh", "hours", "gaps")},
        "parks": share.get("parks") or [],
    }


@router.get("/driving-matrix/trips")
def driving_matrix_trips(days: int = Query(30, ge=1, le=730),
                         since_charge: bool = False,
                         session: Session = Depends(get_session)):
    """Every trip in the window, the mode it landed in, and what decided it.

    The matrix reports per-mode aggregates, which is the wrong end for the
    question people actually ask about a tunable classifier: "I drove fast on
    Saturday — why is that not Fast Highway?" That needs one trip, its three
    numbers, and the test that settled it.

    Same window as the matrix, so the two cannot disagree about which trips are
    in play, and the same cut-points, read from the same place.
    """
    vehicle = _first_vehicle(session)
    now = sync_mod.now_local()
    since = _matrix_since(session, vehicle.id, now, days, since_charge)[0]
    drives, _ = _window(session, vehicle.id, days, since=since)
    cuts = _classify_cuts(session, vehicle.id)
    rows = []
    home = _home_country(session, vehicle.id)
    for d in drives:
        row = driving_analysis.drive_mode_explained(d, cuts)
        # The matrix's own code for this trip, country first (MYSC), as the
        # rows of the matrix carry it.
        cc = driving_analysis.country_of(d, home)
        row["country"] = cc or None
        if row["mode"]:
            row["mode"] = cc + row["mode"]
        row["route"] = f"{d.start_location or '?'} → {d.end_location or '?'}"
        row["wh_per_km"] = (round(d.energy_used_kwh * 1000.0 / d.distance_km, 1)
                            if d.distance_km else None)
        row["stops"] = getattr(d, "stop_count", None)
        # How this trip divides across the modes, where the stream recorded
        # where its kilometres happened. One entry means it was one thing —
        # either genuinely, or because it predates the speed profile.
        split = driving_analysis.mode_split(d, cuts)
        row["split"] = {cc + k: {"km": round(v["km"], 2),
                            "min": round(v["min"], 1),
                            "wh_per_km": (round(v["kwh"] / v["km"] * 1000.0, 1)
                                          if v["km"] else None)}
                        for k, v in split.items()}
        row["profiled"] = driving_analysis.speed_profile_of(d) is not None
        # Named apart from the mode, because a trip can be perfectly sortable
        # and still be kept out of the averages for its energy.
        row["counted"] = bool(has_valid_energy(d)) and row["mode"] is not None
        rows.append(row)
    rows.reverse()  # newest first: the trip being asked about is the recent one
    return {
        "days": days,
        "from": since.isoformat(timespec="minutes"),
        "trips": len(rows),
        "thresholds": driving_analysis.resolved_cuts(cuts),
        "rows": rows,
    }


@router.get("/driving-matrix")
def driving_matrix(days: int = Query(30, ge=1, le=730),
                   # A plain default, not Query(False), because this function is
                   # also CALLED from Python — and a direct call gets the Query
                   # object itself, which is truthy. That turned every internal
                   # caller's report into a since-charge one the moment this
                   # parameter was added, and the only reason it was caught is
                   # that a test asserted which boundary bit.
                   since_charge: bool = False,
                   parks: bool = False,
                   session: Session = Depends(get_session)):
    """Efficiency by driving condition, plus what the car costs standing still.

    Six driving conditions — three highway, three city — and the parked ones,
    each answered as a RANGE
    rather than a rate, because that is the form the question gets asked in:
    what is a full battery worth driven like this, and what does one percent
    buy.

    The classifier keys on idling before speed, and that ordering is the whole
    point. The reference figures this was built against run CC 553 km > CH 494
    > SC 460 > HC 345 — a 60-80 km/h cruise beating a 110 km/h one, because
    drag costs more than the extra speed saves. Sorting on average speed
    collapses those two and cannot reproduce it; sorting on how much of the
    trip was spent stopped separates constant driving from intermittent first,
    which is what the conditions actually describe.

    Parked draw is not modelled here — it is read from the fits the app
    already keeps, and reported in the %/day and %/hour the owner's own table
    uses. The two parked rows are not two alternative cars: PK is every parked
    hour in the window whatever Sentry was doing, and SE is the share of PK
    that arming Sentry accounts for. So PK is the bill and SE says how much of
    it is a habit, which is the only one of the two an owner can change.
    """
    vehicle = _first_vehicle(session)
    settings = get_settings()
    capacity_kwh, _ = _usable_capacity(session, vehicle, settings)
    # ``days`` is a CAP, not the window. The report starts where streamed
    # history does, because a matrix is only as good as the trips in it and the
    # polled era's trips are the ones whose boundaries the telemetry work spent
    # months correcting — mixing them in dilutes every row with figures that
    # were already known to be wrong. Same boundary purge_pre_telemetry uses,
    # and for the same reason: only the rows know where telemetry began, so it
    # is read off them rather than typed in as a date.
    now = sync_mod.now_local()
    since, limited_by, cutover, drawn, last_charge = _matrix_since(
        session, vehicle.id, now, days, since_charge)
    drives, charges = _window(session, vehicle.id, days, since=since)
    # The yardstick every row is measured against: what this pack is worth at
    # the car's own rated consumption. Derived rather than configured, so it
    # cannot drift away from the rated figure the eco score already uses.
    baseline = (capacity_kwh * 1000.0 / settings.rated_wh_per_km
                if settings.rated_wh_per_km else None)
    cuts = _classify_cuts(session, vehicle.id)
    split = driving_analysis.split_matrices(
        list(drives), capacity_kwh, baseline_range_km=baseline, cuts=cuts,
        home_country=_home_country(session, vehicle.id))
    # The overall figures stay at the top level, where they were, and the two
    # splits sit beside them. A reader who wants the whole picture should not
    # have to know the word "overall" to find it.
    out = dict(split["overall"])
    out["weekday"] = split["weekday"]
    out["weekend"] = split["weekend"]
    # Range as road × traffic × environment × driving style, fitted on the
    # car's whole streamed history rather than this window: a multiplier is a
    # property of the car, and a week's trips cannot separate four factors.
    model = driving_analysis.range_model(
        _efficiency_peers(_full_history(session, vehicle.id)[0]), capacity_kwh, cuts)
    model.pop("_coef", None)
    out["range_model"] = model

    readings = _parked_readings(session, vehicle.id)

    # Where the window's hours actually went. The parked rows are priced from
    # this rather than from the gaps their rate was fitted on, because those two
    # are different populations and using the fit's population is what stopped
    # the table summing to anything — see driving.window_accounting.
    parked_anchor = (
        (last_charge.end_time, last_charge.end_soc)
        if limited_by == "charge" and last_charge is not None else None
    )
    park_tail = (_park_since_last_drive(
        session, vehicle, list(drives), _current_soc(session, vehicle))
        if parked_anchor is not None else None)
    acc = driving_analysis.window_accounting(
        list(drives), list(charges), readings, since, now,
        anchor=parked_anchor, tail=park_tail[:3] if park_tail else None)
    out["accounting"] = acc
    parked_hours = acc["parked"]["hours"]
    drive_kwh = acc["driving"]["kwh"]

    def parked(kw: float | None, basis: str, measured: dict | None = None) -> dict[str, Any]:
        """One parked row's figures, from a rate in kW.

        ``basis`` says what the rate IS, and the caller must not have to infer
        it from the sign or the name: "total" is what the car draws, "increment"
        is what one habit adds on top of another row. It decides which of these
        fields mean anything — a time-to-5% is a property of a total draw, and
        an increment has none, so it is omitted rather than computed from a
        difference and read as a lifetime.
        """
        row: dict[str, Any] = {
            "kw": None, "pct_per_hour": None, "pct_per_day": None,
            "days_to_5pct": None, "basis": basis,
            # Set before the rate is even looked at. The parked hours are known
            # whether or not a rate could be fitted from them, and they are
            # precisely what makes a blank row readable — "9.9 h over 1 park"
            # says the window is too thin, where a bare dash says nothing.
            "hours": parked_hours, "kwh": None, "kwh_basis": None,
        }
        if measured is not None:
            # The measurement comes first and does not depend on the fit. These
            # are what the gauge lost in this state over the window, the hours
            # it lost them across, and how much of the figure is 1% steps.
            row.update({
                "pct": measured["pct"], "pct_noise": measured["pct_noise"],
                "hours": measured["hours"], "gaps": measured["gaps"],
                "kwh": measured["kwh"], "kwh_basis": "measured",
                "measured_kw": measured["kw"], "kw_noise": measured["kw_noise"],
            })
        if kw is None or not capacity_kwh:
            return row
        per_hour = kw / capacity_kwh * 100.0
        row["kw"] = round(kw, 3)
        row["pct_per_hour"] = round(per_hour, 3)
        row["pct_per_day"] = round(per_hour * 24.0, 2)
        # The form the owner's table states it in: how long 5% lasts. Only for
        # a total, and only for a positive one — 5% divided by an increment is
        # not a duration, and divided by a negative it is a date in the past.
        if basis == "total" and per_hour > 0:
            row["days_to_5pct"] = round(5.0 / (per_hour * 24.0), 1)
        # Priced over EVERY parked hour in the window, which is what puts this
        # row on the same footing as a driving row: a condition's kWh is what it
        # cost, not what a subset of it cost. All three parked rows use the same
        # hours, so PK = ID + SE survives into the energy column.
        #
        # MEASURED, not projected. The rate is now pooled from the same gaps
        # window_accounting calls parked — every one of them, errand stops
        # included — so the hours it was fitted from are the hours it is applied
        # to. It used to be the six-hour deep-sleep rate stretched over parked
        # time it had never seen, which understated by the awake premium.
        if measured is None:
            row["kwh"] = round(kw * parked_hours, 2)
            row["kwh_basis"] = "measured"
        return row

    # PK = ID + SE, exactly, because all three come off one gap set: PK is
    # every qualifying parked hour in the window whatever Sentry did, ID is the
    # hours Sentry was measurably off, and SE is the arithmetic remainder.
    # Previously PK was the Sentry-OFF fit and SE the Sentry-ON one — two
    # alternative worlds, neither of them this car's actual month, and the
    # smaller was not a part of the larger.
    park = driving_analysis.parked_decomposition(
        list(drives), list(charges), capacity_kwh, readings)
    # The measured answer, which is the one that was actually wanted: what
    # share of the battery this window's parking ate, and how much of that was
    # Sentry. A sum, not a fit — so it is always there, where the rate can
    # refuse — and the split is attributed gap by gap rather than by
    # subtracting one rate from another, which is what let unclassified parks
    # inflate SE. share["unknown"] is now a row of its own instead.
    #
    # Anchored at the charge's own end when the window genuinely starts there
    # (limited_by == "charge") — otherwise the parked stretch before this
    # window's first drive, often the single longest gap of all, is invisible
    # to this sum. The Vampire Drain card's own figure already gets this
    # anchor (see vampire_anchor in /api/summary), so leaving it out here was
    # the last place these two still disagreed after their windows were
    # aligned. Guarded on limited_by rather than since_charge alone: a
    # cutover or drawn boundary newer than the charge means the window does
    # not actually start at the charge, and anchoring to it anyway would
    # invent a gap this window was never in.
    share_of = driving_analysis.parked_share(
        list(drives), list(charges), capacity_kwh, readings, anchor=parked_anchor,
        tail=park_tail[:3] if park_tail else None)
    # PK = ID + SE. Two rows, because Sentry is on or off and there is no third
    # state — a park nothing recorded is a gap in what THIS APP SAW, not a
    # category of park, and giving it a row of its own said the opposite.
    #
    # So the unattributed hours appear as a BOUND on the two real rows instead.
    # ID is at least its measured share and at most that plus the unread parks;
    # SE likewise. The truth is one point on that interval and the app cannot
    # say where, which is exactly what a range means and a fourth row did not.
    unattributed = share_of["unknown"]["pct"]
    out["parked"] = [
        {"code": "PK", "name": "Park Overall",
         "noise_kw": park["pk_noise_kw"],
         "deep_sleep_kw": park["deep_sleep_kw"],
         "why": park["pk_why"],
         # The unread parks belong to PK — they are parked hours, measured —
         # so their detail hangs here rather than on a row of its own.
         "unread": share_of["unread_parks"],
         "unattributed_pct": unattributed,
         **parked(park["pk_kw"], "total", share_of["total"])},
        {"code": "ID", "name": "Idling, Sentry off",
         "noise_kw": park["id_noise_kw"],
         "why": park["id_why"],
         "unattributed_pct": unattributed,
         "pct_max": round(share_of["sentry_off"]["pct"] + unattributed, 2),
         **parked(park["id_kw"], "total", share_of["sentry_off"])},
        {"code": "SE", "name": "Sentry impact",
         "armed_kw": park["armed_kw"],
         "unattributed_pct": unattributed,
         "pct_max": round(share_of["sentry_on"]["pct"] + unattributed, 2),
         **parked(park["armed_kw"], "total", share_of["sentry_on"])},
    ]
    # The per-park list only on request (see /api/parked-gaps): it grows with
    # the window, and the dashboard never shows it.
    out["parked_share"] = (share_of if parks else
                           {k: v for k, v in share_of.items() if k != "parks"})
    # The car's own Park tab, where one has been typed in. It attributes parked
    # drain BY CAUSE and to 0.1%, so it outranks anything fitted here — and it
    # defines SE differently and better: what Sentry itself drew, rather than
    # everything that happened during an armed park. Carried beside the rows
    # rather than replacing them, because it covers "since last charge" and the
    # matrix covers a window the reader chose.
    try:
        park_rows = _json_mod.loads(
            state.get(session, state.PARK_READINGS_KEY) or "[]")
    except ValueError:
        park_rows = []
    if park_rows:
        latest = park_rows[-1]
        out["car_park_screen"] = {
            **latest,
            "pk_pct": latest["total_pct"],
            "se_pct": latest["sentry_pct"],
            "id_pct": round(latest["total_pct"] - latest["sentry_pct"], 2),
            "readings": len(park_rows),
            "note": ("the car's own Park tab, since its last charge — measured "
                     "by cause at 0.1%, where the rows above infer it from a 1% "
                     "gauge across whole gaps"),
        }
    # Every row's share of the window, driving and parked on one denominator.
    # PK is the parked total and ID and SE are its parts, so only PK counts
    # toward it — adding all three would bill the parked hours twice.
    pk_kwh = out["parked"][0].get("kwh") or 0.0
    # Spent standing in P at trips' ends — no row's, but the battery's.
    pw_kwh = float(acc["driving"].get("p_wait_kwh") or 0.0)
    pw_pct = round(pw_kwh / capacity_kwh * 100.0, 2) if capacity_kwh else 0.0
    total_kwh = drive_kwh + pk_kwh + pw_kwh
    total_hours = acc["driving"]["hours"] + parked_hours
    def share(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            hrs, kwh = row.get("hours"), row.get("kwh")
            row["share_hours_pct"] = (round(hrs / total_hours * 100.0, 1)
                                      if hrs and total_hours else None)
            row["share_kwh_pct"] = (round(kwh / total_kwh * 100.0, 1)
                                    if kwh and total_kwh else None)
    share(out["parked"])
    for key in ("modes", "weekday", "weekend"):
        rows = out[key] if key == "modes" else (out[key] or {}).get("modes") or []
        share(rows)
    # The books, stated so they can be checked rather than trusted. Two sums
    # have to hold, and both used to be implied:
    #
    #   modes_kwh + unclassified_kwh + no_energy_kwh = driving_kwh
    #   driving_kwh + parked_kwh                     = kwh
    #
    # and the second is NOT the car's total consumption for the period. It
    # leaves out the energy of gaps the odometer says the car moved through
    # (a journey nobody recorded), the parked drain at the window's two
    # unmeasured edges, and everything charging did. Those are reported in
    # ``accounting`` in hours; none of them can be priced from this data, and
    # inventing a figure for them would be the one thing worse than a gap.
    reconciles = round(
        out["modes_kwh"] + out["unclassified_kwh"] + out["no_energy_kwh"], 2)
    # The sum the report exists to show, in the one unit every row now carries:
    #     CC + CH + SC + HC  (the driving modes)
    #   + PK                 (everything parked)
    #   + what could not be sorted
    #   = the window's consumption as a share of the pack
    #
    # Percent rather than kWh because that is the unit the car's own screens
    # use and the one an owner reasons in, and because the parked rows were
    # only ever measurable in it — SoC points ARE percent.
    pk_pct = out["parked"][0].get("pct") or 0.0
    total_pct = round(
        out["modes_pct"] + out["unclassified_pct"] + out["no_energy_pct"] + pk_pct
        + pw_pct, 2)
    # The gap against Battery Used's own figure — reported rather than
    # hidden or forced to match. This total is a bottom-up sum of individual
    # trips and parked gaps; Battery Used is anchored to the pack's actual
    # current SoC reading (see /api/summary's ground_truth_used_kwh). The two
    # normally agree closely, but forcing them to match exactly would mean
    # either this table's own rows stop summing to its stated total, or
    # their genuinely-measured Wh/km figures get silently rescaled to absorb
    # a correction that has nothing to do with them — the same trade that
    # broke Avg Efficiency's own arithmetic the one time it was tried there
    # (see the reverted bal.trip_kwh substitution in app.js). Only
    # computable for the same window Battery Used itself reports a % for —
    # since-charge, and only when the window genuinely starts at the charge
    # (limited_by == "charge", the same guard parked_anchor uses above).
    battery_used_pct = None
    if limited_by == "charge" and last_charge is not None and capacity_kwh:
        current_soc = _current_soc(session, vehicle)
        if drives and all((getattr(d, "source", "") or "") == "telemetry" for d in drives):
            # The card sums the same measured parts this table does (see
            # summary()), so it is quoted from them rather than re-derived.
            battery_used_pct = round(max(total_kwh, 0.0) / capacity_kwh * 100.0, 1)
        elif current_soc is not None:
            battery_used_pct = round(max(last_charge.end_soc - current_soc, 0.0), 2)
    out["totals"] = {
        "hours": round(total_hours, 1),
        "kwh": round(total_kwh, 2),
        "pct": total_pct,
        "modes_pct": out["modes_pct"],
        "parked_pct": pk_pct,
        "unclassified_pct": out["unclassified_pct"],
        "no_energy_pct": out["no_energy_pct"],
        # Spelled out, so the identity can be read off rather than trusted.
        "adds_up": " + ".join(
            [f"{m['code']} {m['pct']:.2f}%" for m in out["modes"] if m.get("pct")]
            + ([f"PK {pk_pct:.2f}%"] if pk_pct else [])
            + ([f"P-wait {pw_pct:.2f}%"] if pw_pct else [])
            + ([f"unsorted {out['unclassified_pct']:.2f}%"]
               if out["unclassified_pct"] else [])
            + ([f"implausible {out['no_energy_pct']:.2f}%"]
               if out["no_energy_pct"] else [])
        ) + f" = {total_pct:.2f}%",
        "driving_kwh": drive_kwh,
        "parked_kwh": round(pk_kwh, 2),
        "p_wait_kwh": round(pw_kwh, 2),
        "parked_share_kwh_pct": (round(pk_kwh / total_kwh * 100.0, 1)
                                 if total_kwh else None),
        "modes_kwh": out["modes_kwh"],
        "unclassified_kwh": out["unclassified_kwh"],
        "no_energy_kwh": out["no_energy_kwh"],
        # The check itself, computed rather than asserted. A non-zero residual
        # means a trip's energy went somewhere none of the three buckets looked,
        # and it should be visible in the payload instead of waiting to be
        # noticed as a discrepancy between two numbers on screen.
        "driving_kwh_residual": round(drive_kwh - reconciles, 2),
        # Battery Used's own %, and this total's gap against it — None
        # outside a since-charge window with a real current SoC reading.
        # See battery_used_pct above for why this is reported, not closed.
        "battery_used_pct": battery_used_pct,
        "battery_used_gap_pct": (
            round(total_pct - battery_used_pct, 2)
            if battery_used_pct is not None else None
        ),
        "unpriced": {
            "moved_through_gaps_hours": acc["excluded"]["hours"],
            "window_edges_hours": acc["unbounded"]["hours"],
            "charging_hours": acc["charging"]["hours"],
        },
    }
    # What the split could not see. Parks with no Sentry reading either way sit
    # in PK and in neither ID nor the armed fit, so their excess over ID lands
    # in SE — which makes SE an upper bound whenever this is a large share.
    out["parked_evidence"] = park
    # The context every row shares, stated once rather than prefixed onto each
    # code. Air conditioning is not a variable in this climate — it is on. The
    # variable is what it is working against, which is why out_temp_c is a
    # measured column on each mode above and not part of this.
    out["context"] = {
        "climate": "AC on, auto, set point 21.5-22 C",
        "region": "Malaysia",
    }
    out["days"] = days
    # The window actually used, because it is no longer the one that was asked
    # for. A reader comparing two reports needs to know which of the two
    # boundaries bit — a 90-day request answered with 24 days of telemetry is
    # not a 90-day answer.
    out["window"] = {
        "from": since.isoformat(timespec="minutes"),
        "to": now.isoformat(timespec="minutes"),
        "days": round((now - since).total_seconds() / 86400.0, 1),
        "days_asked": days,
        "asked_since_charge": since_charge,
        "telemetry_from": cutover.isoformat(timespec="minutes") if cutover else None,
        "limited_by": limited_by,
        # What was asked for, so a narrow report can be widened again without
        # guessing what it was narrowed by. Deleting the trips would have left
        # nothing to read here.
        "boundary": ({"kind": drawn[1],
                      "at": drawn[0].isoformat(timespec="minutes")}
                     if drawn else None),
    }
    out["capacity_kwh"] = capacity_kwh
    # Carried with the numbers rather than left in someone's head: a matrix
    # whose labels are undefined stops being readable the first time it is
    # shared, or reread months later.
    out["definitions"] = driving_analysis.MATRIX_DEFINITIONS
    out["note"] = ("Every condition is priced two ways. wh_per_km answers how "
                   "far a charge goes; kw answers what an hour costs, and is "
                   "the unit the parked rows are also in, so the whole table "
                   "sits on one axis. PK = ID + SE: the parked rows are one "
                   "bill and its two parts, so they are never added together. "
                   "The two orderings are not the same — "
                   "see rank_per_km against rank_per_hour. Wh/km is weighted "
                   "by distance, not averaged across trips, and a trip whose "
                   "idle was never tracked is left out entirely rather than "
                   "placed in a mode on a guess.")
    return out


@router.get("/continuity")
def continuity(
    days: int = Query(30, ge=1, le=730),
    session: Session = Depends(get_session),
):
    """Each trip's recorded stop against where the car was actually seen resting.

    The check trip-gaps cannot perform. Boundary continuity asks whether one
    trip's end equals the next one's start, and a trip that closes short passes
    that test perfectly whenever the following departure recovery reaches back
    over the same ground: every metre is claimed exactly once, just by the
    wrong trip. Distance stays continuous, totals stay right, and the energy
    lands on the wrong side of a boundary.

    Only the readings taken while the car sat parked can expose it, because
    they are the one measurement here that no derived figure feeds. The car
    came to rest where the odometer says it did, whatever the trip recorded.

    This has been computed on every dashboard load since it was written and
    never displayed, so nothing has ever looked at the result — which is why
    it is an endpoint now. Measured live and pointing straight at it: trip 391
    logged 0.56 km short at its arrival, and across 134 km the app accounted
    for 1.9% less driving energy than the car did, while every odometer
    boundary agreed.
    """
    vehicle = _first_vehicle(session)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time >= since)
        .order_by(Drive.start_time)
    ).all()
    readings = session.scalars(
        select(BatteryReading).where(BatteryReading.vehicle_id == vehicle.id,
                                     BatteryReading.ts >= since)
        .order_by(BatteryReading.ts)
    ).all()
    out = driving_analysis.odometer_continuity(list(drives), list(readings))
    out["days"] = days
    out["readings_checked"] = len(readings)
    unchecked = out.get("unchecked") or []
    # Same discipline as trip-gaps: a verdict has to say what it could see.
    # With no parked readings this check is blind, and blind is not clean —
    # and that applies per trip, not just to the window as a whole: a trip
    # with no reading before the next one started was never compared, which
    # is a different fact from one that was compared and matched.
    overcredit = out.get("overcredit") or []
    if not readings:
        out["note"] = "No parked readings in this window — nothing could be checked."
    elif out.get("gaps"):
        out["note"] = (
            f"{len(out['gaps'])} trip(s) recorded a stop short of where the car was "
            f"actually seen. The distance is not missing — the next trip most "
            f"likely claimed it — so this is misattribution, not a hole.")
    elif overcredit:
        out["note"] = (
            f"{len(overcredit)} trip(s) were credited blind by recover_sleep_gap and a "
            f"later reading disagrees with the credit — see overcredit, and "
            f"/api/repair-overcredit to give the ground back.")
    elif unchecked:
        checked = out.get("trips_checked", 0) - len(unchecked)
        out["note"] = (
            f"No gap found in the {checked} trip(s) with a parked reading to check "
            f"against. {len(unchecked)} more had none before the next trip started, "
            f"so nothing could be said about them either way — see unchecked.")
    else:
        out["note"] = "Every trip stopped where the car was seen resting."
    return out


@router.get("/departure-continuity")
def departure_continuity(
    days: int = Query(30, ge=1, le=730),
    session: Session = Depends(get_session),
):
    """Each trip's recorded start against where the car was last seen resting
    beforehand — the check /api/continuity runs at the other end.

    Built to test a specific hypothesis: several short, stream_lost trips
    read short against the car's screen on distance but not on energy, which
    does not look like a missed arrival tail (already ruled out for them by
    /api/continuity — real driving costs energy roughly in proportion to
    distance, and theirs mostly didn't). A slow, low-power roll out of a
    dead-signal garage before the stream reconnects would look exactly like
    this: a few metres of real ground, at almost no energy cost, missing from
    the other end of the trip instead. Nothing previously checked for that —
    the polling-era departure recovery that used to (start_lost_km,
    start_recovered_km) was deleted with polling and never rebuilt for the
    stream.
    """
    vehicle = _first_vehicle(session)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time >= since)
        .order_by(Drive.start_time)
    ).all()
    readings = session.scalars(
        select(BatteryReading).where(BatteryReading.vehicle_id == vehicle.id,
                                     BatteryReading.ts >= since)
        .order_by(BatteryReading.ts)
    ).all()
    out = driving_analysis.departure_continuity(list(drives), list(readings))
    out["days"] = days
    out["readings_checked"] = len(readings)
    unchecked = out.get("unchecked") or []
    if not readings:
        out["note"] = "No parked readings in this window — nothing could be checked."
    elif out.get("gaps"):
        out["note"] = (
            f"{len(out['gaps'])} trip(s) started already short of where the car was "
            f"last seen resting — real ground the stream picked up too late to "
            f"count, not a hole in the odometer.")
    elif unchecked:
        checked = out.get("trips_checked", 0) - len(unchecked)
        out["note"] = (
            f"No gap found in the {checked} trip(s) with a parked reading to check "
            f"against. {len(unchecked)} more had none before they started, so "
            f"nothing could be said about them either way — see unchecked.")
    else:
        out["note"] = "Every trip started from where the car was last seen resting."
    return out


@router.get("/energy-reconcile")
def energy_reconcile(session: Session = Depends(get_session)):
    """Where the battery went since the last charge, and how much is unexplained.

    The car reports this two ways and they do not agree. Its battery meter is a
    raw SoC delta — 38% on the reading that prompted this. Its energy screen
    sums attributed categories instead, driving on one tab and parked draw on
    another, and those came to 36.7%. Both are correct; they answer different
    questions, and the 1.3 points between them is energy the car measured
    leaving the pack without filing it anywhere, plus the BMS quietly revising
    its estimate of what was there.

    This app has the same two quantities and has never compared them. Trips
    plus vampire drain is the attributed side; the SoC the last charge ended
    on, minus the SoC now, is the raw side. Their difference is the residual,
    and it is the one number that can catch a whole class of fault at once —
    a drive nobody logged, a parked gap mis-measured, an energy figure
    modelled too high — without knowing in advance which happened.

    A residual of a point or two is ordinary and is what the car itself shows.
    Several points is a missing trip or a broken figure, and worth chasing.
    Signed, because the direction says which way: positive means the battery
    fell further than anything here accounts for, negative means this app has
    claimed more energy than actually left the pack.
    """
    vehicle = _first_vehicle(session)
    capacity_kwh = _usable_capacity(session, vehicle, get_settings())[0]
    last_charge = session.scalar(
        select(Charge).where(Charge.vehicle_id == vehicle.id)
        .order_by(Charge.end_time.desc())
        .limit(1)
    )
    if last_charge is None or not capacity_kwh:
        raise HTTPException(
            409, "No charge on record to measure from, so there is no window.")
    import json as _json
    live = _json.loads(
        state.get(session, state.scoped(state.LAST_STATUS_KEY, vehicle.vin)) or "{}")
    now_soc = live.get("soc")
    if now_soc is None:
        raise HTTPException(
            409, "No current SoC reading, so the raw side cannot be measured.")

    drives_since = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time >= last_charge.end_time)
        .order_by(Drive.start_time)
    ).all()
    # No charges list: by definition nothing has charged since the most recent
    # charge, so every gap in this window is a pure-drain measurement.
    vampire = driving_analysis.vampire_drain(
        drives_since, [], capacity_kwh,
        anchor=(last_charge.end_time, last_charge.end_soc),
        rate_history=_full_history(session, vehicle.id),
        place_rates=_place_parked_rates(session),
        readings=_parked_readings(session, vehicle.id),
        frozen=_frozen_rates(session))
    trips_kwh = round(sum(d.energy_used_kwh or 0.0 for d in drives_since), 3)
    parked_kwh = round(vampire["kwh"], 3)
    attributed_kwh = round(trips_kwh + parked_kwh, 3)

    raw_pct = round(last_charge.end_soc - float(now_soc), 2)
    attributed_pct = round(attributed_kwh / capacity_kwh * 100.0, 2)
    residual_pct = round(raw_pct - attributed_pct, 2)
    return {
        "since_charge_id": last_charge.id,
        "since": last_charge.end_time.isoformat(timespec="minutes"),
        "capacity_kwh": capacity_kwh,
        "raw": {"start_soc": last_charge.end_soc, "now_soc": now_soc,
                "pct": raw_pct, "kwh": round(raw_pct / 100.0 * capacity_kwh, 3)},
        "attributed": {"trips": trips_kwh, "trips_count": len(drives_since),
                       "parked": parked_kwh, "kwh": attributed_kwh,
                       "pct": attributed_pct},
        "residual": {"pct": residual_pct,
                     "kwh": round(residual_pct / 100.0 * capacity_kwh, 3),
                     "reading": ("battery fell further than anything here "
                                 "accounts for" if residual_pct > 0 else
                                 "this app claims more energy than left the pack"
                                 if residual_pct < 0 else "exact")},
        "distance_km": round(sum(d.distance_km or 0.0 for d in drives_since), 1),
        # The car's own gap between its two figures was 1.3 points over a
        # comparable window, so that is the bar, not zero.
        "note": ("Within the car's own attribution gap." if abs(residual_pct) <= 2.0
                 else "Larger than the car's own gap — worth checking "
                      "/api/trip-gaps for a drive nobody logged."),
    }


@router.api_route("/repair-all", methods=["GET", "POST"])
def repair_all(
    days: int = Query(730, ge=1, le=3650),
    min_km: float = Query(0.02, ge=0.001, allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Reclaim every lost departure the trips themselves already measured.

    The single-trip repairs each need a number off the car's screen, because
    a hole in the odometer has two possible owners: the next trip's missing
    head, or a whole journey nobody logged. Two odometer readings cannot tell
    those apart, so a human has been reading the answer off the dash one trip
    at a time.

    For one class of hole that is unnecessary, and it is the class that keeps
    recurring. ``start_lost_km`` is the sync's OWN record of distance it
    watched this trip cover before its anchor and then declined to claim. When
    that figure matches the hole in front of the trip, nothing is being
    inferred: the loss was measured at the time, attributed to this trip at
    the time, and merely not acted on. Reclaiming it applies a decision the
    data already contains.

    A drive nobody logged looks different and is left alone — measured, the
    4.15 km Home->Bayan Mutiara leg left no trip AND no start_lost_km on its
    successor, so the hole sits there with nothing claiming it. Overlaps are
    left alone too: two trips claiming one stretch is a question about which
    owns it, and guessing would bury the evidence.

    ENERGY for the reclaimed stretch is priced at the trip's own flat average,
    with no departure premium. That differs from the single-trip repair, and
    deliberately. The premium prices a crawl (see DEPARTURE_BLIND_LOAD), the
    single repair keeps it because a human is watching and can correct it
    against the car, and this sweep has neither a pace to test nor anyone
    reading the result. The measured heads long enough to reach this sweep
    have come back at the flat average anyway — 378 at 1.10, 366 at 0.92, 359
    at 1.10, 382 at ~1.0 — while the 1.55 the premium encodes was fitted on
    two heads of about a kilometre. Flat is the better expectation unwatched.

    Dry run by default. Everything it declines is returned with the exact
    single-trip repair to run by hand.
    """
    vehicle = _first_vehicle(session)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.start_time >= since)
        .order_by(Drive.start_time)
    ).all()

    repaired: list[dict[str, Any]] = []
    manual: list[dict[str, Any]] = []
    # Pairs with a missing odometer at either end are not checked, and saying
    # "every boundary agrees" without saying how many were LOOKED at is the
    # same false reassurance that cost this project a week elsewhere — a sync
    # log that read silent while it was really erroring, a data_quality that
    # said "measured" over a trip half inferred. An unchecked pair is not a
    # clean one.
    skipped = 0
    for prev_d, nxt in zip(drives, drives[1:]):
        if prev_d.end_odo_km is None or nxt.start_odo_km is None:
            skipped += 1
            continue
        gap = round(nxt.start_odo_km - prev_d.end_odo_km, 3)
        if abs(gap) < min_km:
            continue
        parked_min = round(
            max((nxt.start_time - prev_d.end_time).total_seconds(), 0.0) / 60.0, 1)
        lost = nxt.start_lost_km or 0.0
        base = {"drive_id": nxt.id, "gap_km": gap, "parked_min": parked_min,
                "at": nxt.start_time.isoformat(timespec="minutes")}
        if gap < 0:
            manual.append({**base, "why": "overlap — two trips claim this ground",
                           "run": f"/api/repair-trip-overlap?drive_id={nxt.id}"})
            continue
        # The sweep's whole warrant: the trip measured this exact loss itself.
        # Tolerance is the odometer's own rounding, not a margin for argument.
        if abs(gap - lost) > 0.05:
            manual.append({
                **base, "start_lost_km": nxt.start_lost_km,
                "why": ("no trip claims this ground — likely a drive that was "
                        "never logged" if lost <= 0 else
                        f"the hole ({gap} km) and the trip's own recorded loss "
                        f"({lost} km) disagree"),
                "run": (f"/api/repair-missing-trip?start_time="
                        f"{prev_d.end_time.isoformat(timespec='minutes')}"
                        f"&end_time={nxt.start_time.isoformat(timespec='minutes')}"
                        if lost <= 0 else
                        f"/api/repair-lost-departure?drive_id={nxt.id}"
                        f"&true_distance_km=<car's figure>"),
            })
            continue

        new_span = round(nxt.end_odo_km - prev_d.end_odo_km, 3)
        new_distance = round(new_span, 1)
        new_energy = (round(sync_mod.energy_for_blind_distance(
            nxt.energy_used_kwh, new_span, gap), 2)
            if nxt.energy_used_kwh else nxt.energy_used_kwh)
        repaired.append({
            **base,
            "from_trip": {"id": prev_d.id, "end_location": prev_d.end_location},
            "start_odo_km": [nxt.start_odo_km, round(prev_d.end_odo_km, 3)],
            "distance_km": [nxt.distance_km, new_distance],
            "energy_kwh": [nxt.energy_used_kwh, new_energy],
            "start_location": [nxt.start_location, prev_d.end_location],
        })
        if apply:
            nxt.start_odo_km = round(prev_d.end_odo_km, 3)
            nxt.distance_km = new_distance
            nxt.energy_used_kwh = new_energy      # wh_per_km derives from this
            nxt.start_recovered_km = round((nxt.start_recovered_km or 0.0) + gap, 3)
            nxt.start_lost_km = 0.0
            if prev_d.end_coords:
                nxt.start_coords = prev_d.end_coords
                nxt.start_location = prev_d.end_location
                nxt.start_area = prev_d.end_area
            if nxt.duration_min:
                nxt.avg_speed_kmh = round(new_distance / (nxt.duration_min / 60.0), 1)
    if apply and repaired:
        session.commit()

    # The CLOCK is deliberately not touched. A start time is only wrong by the
    # minutes the reclaimed stretch took, that duration was never observed, and
    # the pace constant that would estimate it is itself under review (11 to 41
    # km/h across four measured heads). Moving every start in the history on
    # that basis would be the one change here that cannot be checked afterwards.
    pairs = max(len(drives) - 1, 0)
    return {
        "trips_checked": len(drives),
        "boundaries_checked": pairs - skipped,
        # Not a footnote: a boundary with no odometer at one end was never
        # examined, so it can be neither clean nor broken here.
        "boundaries_unchecked": skipped,
        "days": days,
        "applied": apply,
        "repaired": len(repaired),
        "reclaimed_km": round(sum(r["gap_km"] for r in repaired), 3),
        "needs_a_human": len(manual),
        "repairs": sorted(repaired, key=lambda r: -r["gap_km"]),
        "manual": sorted(manual, key=lambda m: -abs(m["gap_km"])),
        "note": (("Nothing to reclaim — every boundary the trips measured agrees."
                  + (f" {skipped} boundary(s) had no odometer to check."
                     if skipped else ""))
                 if not repaired and not manual else
                 ("Dry run. Add &apply=true to write these." if not apply else None)),
    }


def _gaps_note(skipped: int, bad_blocks: int, unreachable: int = 0) -> str:
    """The verdict, qualified by how much of the history it actually covers.

    "Every trip boundary agrees" over a table half of which has no odometer is
    true and useless. Where anchors are missing, the reconciliation between the
    readings either side is what the sentence has to rest on instead — and
    where there is no reading on one side, nothing rests on anything and the
    sentence has to say so. A run of unanchored trips at the start of the
    history is the ordinary case for that, and silently reporting no failing
    blocks across it would be the reassuring reading of an ambiguity again.
    """
    if not skipped:
        return "Every trip boundary agrees."
    parts = ["Every anchored boundary agrees"]
    reconciled = skipped - unreachable
    if bad_blocks:
        parts.append(f"but {bad_blocks} of the spans without anchors do NOT "
                     f"reconcile against the readings either side")
    elif reconciled > 0:
        parts.append(f"and {reconciled} boundary(s) without anchors sit in "
                     f"spans that reconcile against the readings either side")
    if unreachable:
        parts.append(f"but {unreachable} boundary(s) have no anchor and no "
                     f"reading on one side to reconcile against — nothing has "
                     f"checked those")
    return ", ".join(parts) + "."


@router.get("/trip-gaps")
def trip_gaps(
    days: int = Query(30, ge=1, le=730),
    min_km: float = Query(0.01, ge=0.001, allow_inf_nan=False),
    from_odo_km: float | None = Query(None, allow_inf_nan=False),
    from_time: str | None = Query(None),
    session: Session = Depends(get_session),
):
    """Where consecutive trips disagree about the odometer.

    The odometer only counts forward, so one trip's end and the next one's
    start must be the same reading. Every fault this project has spent weeks
    on shows up here as a number: a departure recovered short (42 m, 90 m), a
    departure never recovered at all (4.16 km), a drive that was never logged
    (4.15 km), a trip that swallowed two journeys (an overlap). All of them
    were found by scrolling the trip list days later, because nothing checked.

    A HOLE is distance the car really covered that belongs to no trip. An
    OVERLAP is the opposite and worse: two trips claiming the same ground, so
    every window total counts it twice.

    ``parked_min`` is the discriminator the numbers can't supply on their own.
    A hole with minutes between the trips is almost always a departure the
    poll missed; a hole with hours between them is more likely a whole drive
    nobody logged. It is a hint, not a verdict — only the owner knows.
    """
    vehicle = _first_vehicle(session)
    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.start_time >= since)
        .order_by(Drive.start_time)
    ).all()

    findings: list[dict[str, Any]] = []
    # See repair-all: a pair with no odometer at one end is never examined, and
    # folding it into "every trip boundary agrees" makes an absence of evidence
    # read as evidence of absence.
    skipped = 0
    for prev_d, nxt in zip(drives, drives[1:]):
        if prev_d.end_odo_km is None or nxt.start_odo_km is None:
            skipped += 1
            continue
        gap = round(nxt.start_odo_km - prev_d.end_odo_km, 3)
        if abs(gap) < min_km:
            continue
        parked_min = round(
            max((nxt.start_time - prev_d.end_time).total_seconds(), 0.0) / 60.0, 1)
        if gap < 0:
            fix = ("overlap — two trips claim the same ground; "
                   "repair-trip-overlap")
        elif (nxt.start_lost_km or 0) > 0:
            fix = ("the later trip measured this loss and didn't reclaim it; "
                   "repair-lost-departure")
        elif gap < sync_mod.TRIP_MIN_KM:
            # Too short to have been a journey of its own — below the floor a
            # trip must clear to be recorded at all — so "a drive that was
            # never logged" would only ever produce a phantom. Measured on
            # 30 September: 0.13 km holes after hours parked at the Office,
            # metres at an arrival or a departure the stream did not carry.
            fix = ("too short to be a missed drive — metres at the arrival or "
                   "departure that were not streamed; no repair needed")
        elif parked_min >= 45:
            fix = ("hours parked between them — likely a drive that was never "
                   "logged; repair-missing-trip")
        else:
            fix = ("minutes between them — likely a departure the poll missed; "
                   "repair-lost-departure, or repair-missing-trip if it was a "
                   "separate journey")
        findings.append({
            "gap_km": gap,
            "parked_min": parked_min,
            "after": {"id": prev_d.id, "at": prev_d.end_time.isoformat(timespec="minutes"),
                      "place": prev_d.end_location, "odo_km": prev_d.end_odo_km},
            "before": {"id": nxt.id, "at": nxt.start_time.isoformat(timespec="minutes"),
                       "place": nxt.start_location, "odo_km": nxt.start_odo_km},
            # What the later trip itself recorded about its own start, which is
            # evidence about whether the loss was even noticed at the time.
            "start_lost_km": nxt.start_lost_km,
            "start_recovered_km": nxt.start_recovered_km,
            "suggested": fix,
        })

    # The boundary check above can only speak for trips that carry odometer
    # anchors, and start_odo_km/end_odo_km were added to an existing table
    # (database.py) — so every trip written before that migration has none.
    # Measured live: 61 of 131 boundaries, 47% of the history, unexaminable.
    #
    # Chaining odometers backwards through those from their distances would
    # make the gap check pass by construction, since it would be ASSUMING the
    # continuity the check exists to test. Worthless, and worse than worthless
    # because it reads as a clean result.
    #
    # This is the check that does work on them. Between any two trips that do
    # carry real readings, the odometer moved a known amount, and the trips in
    # between claim a known total. Those must agree whatever the trips in the
    # middle recorded about themselves — a shortfall is ground no trip claims,
    # an excess is ground claimed twice. Nothing is assumed about the block;
    # it is measured from outside.
    #
    # It reconciles a block only when anchors exist on BOTH sides of it. A run
    # of unanchored trips at the very start of the history — which is exactly
    # what a migration that added the columns leaves behind — has no earlier
    # reading to measure from, so no pair of anchors brackets it and it is
    # never examined. Counted, never folded into the verdict: reporting zero
    # failing blocks over trips nothing could look at is the same false
    # all-clear as before, one level further in.
    # ``from_odo_km`` supplies the reading history does not have: the odometer
    # when the oldest trip in this window began. One number off a delivery
    # record or a dated photo of the dash, and the whole leading run becomes
    # measurable — it is an anchor on the missing side, so reconciling against
    # it assumes nothing the trips themselves recorded.
    #
    # This is the one legitimate version of "supply the missing odometer". The
    # illegitimate one is deriving it from the trips' own distances, which
    # would make every check downstream pass by construction.
    blocks: list[dict[str, Any]] = []
    anchored = [i for i, d in enumerate(drives)
                if d.start_odo_km is not None and d.end_odo_km is not None]
    unbracketed = 0
    if anchored:
        for i in range(len(drives) - 1):
            if (drives[i].start_odo_km is not None
                    and drives[i].end_odo_km is not None
                    and drives[i + 1].start_odo_km is not None
                    and drives[i + 1].end_odo_km is not None):
                continue
            if i < anchored[0] or i > anchored[-1] - 1:
                unbracketed += 1
    else:
        unbracketed = max(len(drives) - 1, 0)
    implied = None
    if anchored and anchored[0] > 0:
        implied = round(drives[anchored[0]].start_odo_km
                        - sum(d.distance_km or 0.0 for d in drives[:anchored[0]]), 1)
    if from_odo_km is not None and anchored and anchored[0] > 0:
        # ``from_time`` places the reading in history. Without it the reading is
        # taken to be at the oldest trip's start; with it, only the trips after
        # that moment are counted against the span.
        #
        # It matters because the readings people actually have are dated photos
        # of the dash, and one from BEFORE the first recorded trip cannot
        # anchor anything: the ground between it and the app's first trip was
        # driven before the app existed, so it would surface as a hole that is
        # not a fault. Measured: a photo reading 27,716 against an oldest trip
        # starting at 28,291.4 — 575 km of pre-history that no record covers.
        lead = drives[:anchored[0]]
        if from_time:
            try:
                cutoff = datetime.fromisoformat(from_time)
            except ValueError:
                raise HTTPException(
                    400, "from_time must be ISO 8601, e.g. 2026-07-05T15:12")
            lead = [d for d in lead if d.start_time >= cutoff]
        claimed = round(sum(d.distance_km or 0.0 for d in lead), 3)
        span = round(drives[anchored[0]].start_odo_km - from_odo_km, 3)
        diff = round(span - claimed, 3)
        unbracketed = max(unbracketed - len(lead), 0)
        if abs(diff) >= min_km:
            blocks.append({
                "trips": len(lead),
                "from": {"id": None,
                         "at": from_time or "start of history (from_odo_km)",
                         "odo_km": from_odo_km},
                "to": {"id": drives[anchored[0]].id,
                       "at": drives[anchored[0]].start_time.isoformat(timespec="minutes"),
                       "odo_km": drives[anchored[0]].start_odo_km},
                "odometer_moved_km": span,
                "trips_claim_km": claimed,
                "difference_km": diff,
                "reading": ("distance no trip claims" if diff > 0
                            else "distance claimed twice"),
            })
    for a, b in zip(anchored, anchored[1:]):
        if b == a + 1:
            continue                       # adjacent: the boundary check has it
        between = drives[a + 1:b]
        claimed = round(sum(d.distance_km or 0.0 for d in between), 3)
        span = round(drives[b].start_odo_km - drives[a].end_odo_km, 3)
        diff = round(span - claimed, 3)
        if abs(diff) < min_km:
            continue
        blocks.append({
            "trips": len(between),
            "from": {"id": drives[a].id, "at": drives[a].end_time.isoformat(timespec="minutes"),
                     "odo_km": drives[a].end_odo_km},
            "to": {"id": drives[b].id, "at": drives[b].start_time.isoformat(timespec="minutes"),
                   "odo_km": drives[b].start_odo_km},
            "odometer_moved_km": span,
            "trips_claim_km": claimed,
            "difference_km": diff,
            "reading": ("distance no trip claims" if diff > 0
                        else "distance claimed twice"),
        })

    holes = [f for f in findings if f["gap_km"] > 0]
    overlaps = [f for f in findings if f["gap_km"] < 0]
    return {
        "trips_checked": len(drives),
        "boundaries_checked": max(len(drives) - 1, 0) - skipped,
        "boundaries_unchecked": skipped,
        "days": days,
        "holes": len(holes),
        "overlaps": len(overlaps),
        "unaccounted_km": round(sum(f["gap_km"] for f in holes), 3),
        "double_counted_km": round(-sum(f["gap_km"] for f in overlaps), 3),
        # Biggest first — the one worth fixing is rarely the most recent.
        "findings": sorted(findings, key=lambda f: -abs(f["gap_km"]))[:50],
        # Reconciliation of the spans the boundary check cannot see into.
        "unanchored_blocks": len(blocks),
        "unanchored_difference_km": round(sum(b["difference_km"] for b in blocks), 3),
        "blocks": sorted(blocks, key=lambda b: -abs(b["difference_km"]))[:50],
        # Boundaries with no anchor AND no anchored trip on one side to
        # reconcile against. Neither check reaches these; nothing here has
        # ever looked at them.
        "boundaries_unreachable": unbracketed,
        # How to make the unreachable ones reachable, when there are any.
        "hint": (None if not unbracketed else
                 f"Pass &from_odo_km=NUMBER (the odometer when the oldest trip "
                 f"here began) to reconcile the leading run. Its own trips "
                 f"imply {implied}; if a real record says otherwise, the "
                 f"difference is the discrepancy. A reading from BEFORE the "
                 f"oldest trip anchors nothing — pass &from_time=ISO with it "
                 f"if it sits mid-history."),
        # Which reading would be usable, in the terms a person can go and look
        # for one: a dated photo of the dash reading MORE than this, from AFTER
        # this moment. Anything earlier is pre-history and anchors nothing.
        "oldest_trip_at": (drives[0].start_time.isoformat(timespec="minutes")
                           if drives else None),
        # ...and the upper bound. Trips from here on carry their own anchors,
        # so a reading after this proves nothing that is not already proven.
        # The pair turns "find an old photo" into a dated window to search.
        "anchors_begin_at": (drives[anchored[0]].start_time.isoformat(timespec="minutes")
                             if anchored and anchored[0] > 0 else None),
        # What the leading run's own distances imply the opening reading was.
        # NOT a verification — it is derived from the very trips in question,
        # so feeding it back would reconcile by construction. It is a figure to
        # COMPARE a delivery record or a dated photo of the dash against, which
        # is the one thing the data cannot supply for itself.
        "implied_start_odo_km": implied,
        "note": (_gaps_note(skipped, len(blocks), unbracketed)
                 if not findings else None),
    }


@router.api_route("/repair-missing-trip", methods=["GET", "POST"])
def repair_missing_trip(
    start_time: str = Query(...),
    end_time: str = Query(...),
    distance_km: float | None = Query(None, allow_inf_nan=False),
    energy_kwh: float | None = Query(None, allow_inf_nan=False),
    start_location: str | None = Query(None),
    end_location: str | None = Query(None),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Record a drive that happened but was never seen.

    Every other repair edits a trip that exists. This one fills a hole: a
    stretch where the odometer moved between two logged trips and nothing was
    written for it. Measured — a 4.15 km Home->Bayan Mutiara leg that left no
    trip, and not even a start_lost_km on its successor.

    Only the TIMES are required, because everything else is already implied by
    the hole. The trip before it ended somewhere, at some odometer; the trip
    after it began somewhere, at some odometer; and this drive is exactly what
    joined them. So the odometer span, the distance and both place names all
    default to the neighbours' own boundary, which is also the only way the
    result can leave the odometer continuous — the property every trip-boundary
    check downstream depends on.

    ENERGY is unknown unless given. Nothing measured this drive, and a plausible
    number here would be indistinguishable from a reading. Given one, the end
    SoC follows from it; omitted, the SoC pair is flattened so the trip cannot
    report a drop it can't account for, and the drain stays with the parked gap
    after it — the same treatment repair_split_trip gives an unwatched leg.

    Dry run by default.
    """
    def _when(raw: str) -> datetime:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            raise HTTPException(409, f"'{raw}' is not an ISO datetime.")

    begin, finish = _when(start_time), _when(end_time)
    if finish <= begin:
        raise HTTPException(409, "'end_time' must be after 'start_time'.")

    vehicle = _first_vehicle(session)
    # Checked FIRST, ahead of everything else. An overlap is the one thing no
    # later repair can undo — two trips claiming the same minutes make every
    # window total wrong — and it also produces the clearest message: times
    # landing inside an existing trip would otherwise fail further down as
    # "no trip on both sides", which describes the symptom, not the mistake.
    clash = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id,
                            Drive.start_time < finish, Drive.end_time > begin)
        .limit(1)
    ).first()
    if clash is not None:
        raise HTTPException(
            409, f"Those times overlap trip {clash.id} "
                 f"({clash.start_time:%Y-%m-%d %H:%M} - {clash.end_time:%H:%M}).")
    prev_d = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.end_time <= begin)
        .order_by(Drive.end_time.desc()).limit(1)
    ).first()
    next_d = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.start_time >= finish)
        .order_by(Drive.start_time).limit(1)
    ).first()
    if prev_d is None or next_d is None:
        raise HTTPException(
            409, "Need a logged trip on both sides to place this one between — "
                 "the hole is defined by its edges.")

    gap_km = (round(next_d.start_odo_km - prev_d.end_odo_km, 3)
              if prev_d.end_odo_km is not None and next_d.start_odo_km is not None
              else None)
    if gap_km is None:
        raise HTTPException(
            409, "The neighbouring trips have no odometer anchors, so there is "
                 "no hole to measure.")
    if gap_km <= 0:
        raise HTTPException(
            409, f"Trip {prev_d.id} ends where trip {next_d.id} begins "
                 f"(gap {gap_km} km). There is no missing distance between them.")
    span = round(distance_km if distance_km is not None else gap_km, 3)
    if span <= 0 or span > gap_km + 0.05:
        raise HTTPException(
            409, f"{span} km doesn't fit the {gap_km} km hole between trips "
                 f"{prev_d.id} and {next_d.id}.")

    mins = round((finish - begin).total_seconds() / 60.0, 1)
    start_odo = round(prev_d.end_odo_km, 3)
    end_odo = round(start_odo + span, 3)
    energy = round(energy_kwh, 2) if energy_kwh else 0.0
    capacity_kwh = _usable_capacity(session, vehicle, get_settings())[0]
    end_soc = (round(prev_d.end_soc - energy / capacity_kwh * 100.0, 1)
               if energy and capacity_kwh else prev_d.end_soc)
    start_place = start_location if start_location is not None else prev_d.end_location
    end_place = end_location if end_location is not None else next_d.start_location

    plan = {
        "between": {"after": prev_d.id, "before": next_d.id},
        "hole_km": gap_km,
        "route": [start_place, end_place],
        "odo": [start_odo, end_odo],
        "distance_km": round(span, 1),
        "duration_min": mins,
        "energy_kwh": energy or None,
        "start_time": begin.isoformat(timespec="minutes"),
        "end_time": finish.isoformat(timespec="minutes"),
        "leaves_gap_km": round(gap_km - span, 3),
        "applied": apply,
    }
    if apply:
        drive = Drive(
            vehicle_id=vehicle.id, start_time=begin, end_time=finish,
            distance_km=round(span, 1), duration_min=mins,
            start_soc=prev_d.end_soc, end_soc=end_soc, energy_used_kwh=energy,
            avg_speed_kmh=round(span / max(mins / 60.0, 1e-9), 1),
            # No speed was ever observed, so the average is the honest floor:
            # a speed the car demonstrably reached.
            max_speed_kmh=round(span / max(mins / 60.0, 1e-9), 1),
            outside_temp_c=prev_d.outside_temp_c,
            start_location=start_place, start_area=prev_d.end_area,
            start_coords=prev_d.end_coords,
            end_location=end_place, end_area=next_d.start_area,
            end_coords=next_d.start_coords,
            start_odo_km=start_odo, end_odo_km=end_odo,
            # Nothing about this trip was polled, so every field that records
            # how well a boundary was seen stays empty rather than claiming a
            # window that never existed.
            start_lost_km=0.0, start_recovered_km=0.0, end_lost_km=0.0,
            idle_tracked=False, tag=prev_d.tag,
        )
        session.add(drive)
        session.commit()
        plan["drive_id"] = drive.id
    return plan


@router.api_route("/set-drive-times", methods=["GET", "POST"])
def set_drive_times(
    drive_id: int = Query(...),
    start_time: str | None = Query(None),
    end_time: str | None = Query(None),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Correct when a trip started or ended, leaving everything else alone.

    Every other repair here moves a boundary and recomputes the clock from
    it. None of them can move the clock ALONE, and a repair that writes the
    wrong times leaves nothing able to fix them — measured, trip 505: a split
    applied without ``first_end`` interpolated the boundary by distance across
    the whole span and produced a 3.9 km leg lasting 10.25 hours. Distance,
    energy and odometer were all right; only the clock was wrong, and no
    endpoint could say so.

    Distance, energy and the odometer are never touched: this is for a clock
    that is wrong about a drive that is otherwise correct. Duration and
    average speed follow from the new times, because they are derived from
    them and would otherwise contradict what is on screen.

    Overlap is checked first and refused, for the reason repair-missing-trip
    gives: two trips claiming the same minutes make every window total wrong,
    and no later repair can undo it.

    Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, f"No trip {drive_id}.")
    if not start_time and not end_time:
        raise HTTPException(422, "Give start_time, end_time, or both.")

    def _when(raw: str | None, fallback: datetime) -> datetime:
        if not raw:
            return fallback
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            raise HTTPException(409, f"'{raw}' is not an ISO datetime.") from None

    begin = _when(start_time, drive.start_time)
    finish = _when(end_time, drive.end_time)
    if finish <= begin:
        raise HTTPException(409, "end_time must be after start_time.")
    clash = session.scalars(
        select(Drive).where(Drive.vehicle_id == drive.vehicle_id,
                            Drive.id != drive.id,
                            Drive.start_time < finish, Drive.end_time > begin)
        .limit(1)).first()
    if clash is not None:
        raise HTTPException(
            409, f"Those times overlap trip {clash.id} "
                 f"({clash.start_time:%Y-%m-%d %H:%M} - {clash.end_time:%H:%M}).")

    minutes = (finish - begin).total_seconds() / 60.0
    speed = round((drive.distance_km or 0.0) / max(minutes / 60.0, 1e-9), 1)
    plan = {
        "drive_id": drive.id,
        "route": f"{drive.start_location} → {drive.end_location}",
        "start_time": [drive.start_time.isoformat(timespec="minutes"),
                       begin.isoformat(timespec="minutes")],
        "end_time": [drive.end_time.isoformat(timespec="minutes"),
                     finish.isoformat(timespec="minutes")],
        "duration_min": [round(drive.duration_min or 0.0, 1), round(minutes, 1)],
        "avg_speed_kmh": [drive.avg_speed_kmh, speed],
        "distance_km": drive.distance_km,
        "energy_kwh": drive.energy_used_kwh,
        "applied": apply,
        "note": None if apply else "Dry run. Add &apply=1 to write this.",
    }
    if apply:
        drive.start_time, drive.end_time = begin, finish
        drive.duration_min = round(minutes, 1)
        drive.avg_speed_kmh = speed
        session.commit()
    return plan

@router.api_route("/set-drive-place", methods=["GET", "POST"])
def set_drive_place(
    drive_id: int = Query(...),
    which: str = Query(..., pattern="^(start|end)$"),
    coords: str = Query(...),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Give one end of a trip the coordinates it should have had.

    A boundary this app invented has no position of its own. repair-split-trip
    takes ``boundary_coords`` for that reason, and a split run without it
    leaves both new ends blank — measured, trips 505 and 506, whose shared
    boundary is Home and which showed nothing at all.

    "Reset locations" cannot fix that: it re-geocodes from stored
    coordinates, and there are none to re-geocode. Nothing else set them
    either, which is the same gap the clock had until set-drive-times.

    A blank end is not only cosmetic. The trip then matches no Place, so it
    misses that place's told arrival tail and departure pace, and it groups
    under no route.

    Distance, energy, the odometer and the clock are never touched. Give
    ``coords`` as "lat, lon"; the name is looked up the same way every other
    trip's is, so a user-defined Place wins over whatever the geocoder would
    have called it.

    Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, f"No trip {drive_id}.")
    raw = coords.strip()
    if haversine_km(raw, raw) is None:
        raise HTTPException(422, f"'{coords}' is not a 'lat, lon' pair.")
    place, area = _place_and_area(raw, session)
    was = ((drive.start_location, drive.start_coords) if which == "start"
           else (drive.end_location, drive.end_coords))
    plan = {
        "drive_id": drive.id,
        "which": which,
        "location": [was[0], place],
        "coords": [was[1], raw],
        "area": area,
        "route": (f"{place} → {drive.end_location}" if which == "start"
                  else f"{drive.start_location} → {place}"),
        "applied": apply,
        "note": None if apply else "Dry run. Add &apply=1 to write this.",
    }
    if apply:
        if which == "start":
            drive.start_coords, drive.start_location, drive.start_area = raw, place, area
        else:
            drive.end_coords, drive.end_location, drive.end_area = raw, place, area
        session.commit()
    return plan

@router.api_route("/repair-split-trip", methods=["GET", "POST"])
def repair_split_trip(
    drive_id: int = Query(...),
    boundary_odo_km: float = Query(..., allow_inf_nan=False),
    first_start: str | None = Query(None),
    first_end: str | None = Query(None),
    second_start: str | None = Query(None),
    boundary_coords: str | None = Query(None),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Cut one logged trip into the two journeys it actually was.

    A departure recovery that reached across a long blind gap can swallow a
    whole separate drive, the stop after it, and the start of the next one —
    measured, trip 368: Office->Home, a stop, and half of Home->Penang
    Retirement Resort logged as a single 15.665 km trip. Sync no longer does
    that, but a row already written keeps it, and no other repair can help:
    the boundary tools trade distance BETWEEN two trips, and here there is
    only one where two belong.

    ``boundary_odo_km`` is the odometer at the intermediate stop — the one
    quantity that is a measured fact rather than a guess, since it is where
    the two legs actually meet.

    TIMES cannot be derived. The gap is blind precisely because nothing was
    recorded in it, so the first leg's clock exists only in your memory: give
    ``first_start``/``first_end``/``second_start`` (ISO, e.g.
    2026-08-10T16:40). Omitted, the trip's own span is divided by distance and
    the result is an estimate wearing a measurement's clothes — fine for
    ordering, not for auditing.

    ENERGY follows what was actually watched. The leg with no measurement
    behind it gets none: energy unknown, shown as a dash, rather than a share
    invented by splitting a number that never covered it. The other keeps the
    measured energy, re-priced over its own blind head the way sync would.

    Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    if drive.start_odo_km is None or drive.end_odo_km is None:
        raise HTTPException(
            409, f"Trip {drive_id} has no odometer anchors, so there is nothing "
                 f"to cut against.")
    if not (drive.start_odo_km < boundary_odo_km < drive.end_odo_km):
        raise HTTPException(
            409, f"The boundary must fall inside the trip: "
                 f"{drive.start_odo_km} < {boundary_odo_km} < {drive.end_odo_km}.")

    def _when(raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            raise HTTPException(409, f"'{raw}' is not an ISO datetime.")

    a_start = _when(first_start) or drive.start_time
    b_end = drive.end_time
    a_km = round(boundary_odo_km - drive.start_odo_km, 3)
    b_km = round(drive.end_odo_km - boundary_odo_km, 3)
    # Only used when the real times aren't given: divide the trip's own span
    # in proportion to distance, which at least orders the legs correctly.
    span_sec = max((b_end - a_start).total_seconds(), 0.0)
    a_end = _when(first_end) or (a_start + timedelta(
        seconds=span_sec * a_km / max(a_km + b_km, 1e-9)))
    b_start = _when(second_start) or a_end
    if not (a_start < a_end <= b_start < b_end):
        raise HTTPException(
            409, "Times must run in order: first_start < first_end <= "
                 "second_start < the trip's own end.")

    # Blind distance splits by where it sat: it is all at the trip's start, so
    # the first leg absorbs it until it runs out, and whatever is left belongs
    # to the second leg's own departure.
    blind = drive.start_recovered_km or 0.0
    a_blind = round(min(blind, a_km), 3)
    b_blind = round(max(blind - a_km, 0.0), 3)
    a_measured, b_measured = a_km - a_blind, b_km - b_blind
    # The trip's measured energy was carried entirely by whatever was watched,
    # and with the blind stretch at the front that is the tail of the second
    # leg. A leg with nothing measured gets no energy rather than a share of a
    # figure that never covered it.
    total_energy = drive.energy_used_kwh or 0.0
    if getattr(drive, "energy_estimated", False):
        # An ESTIMATED figure is not a measurement of anything, least of all
        # of the sliver this leg happened to watch. Re-pricing it treats a
        # rate that already covered the whole trip as if it had covered only
        # part, and scales it up by the ratio — measured, trip 505: 1.37 kWh
        # priced from the fleet rate came back out of the split as 3.77 on one
        # leg alone, which is energy the trip never used and the split cannot
        # have discovered. Split by distance and leave it estimated.
        a_energy = round(total_energy * a_km / max(a_km + b_km, 1e-9), 2)
        b_energy = round(total_energy - a_energy, 2)
    else:
        # The trip's measured energy was carried entirely by whatever was
        # watched, and with the blind stretch at the front that is the tail of
        # the second leg. A leg with nothing measured gets no energy rather
        # than a share of a figure that never covered it.
        a_energy = 0.0 if a_measured <= 0 else round(
            total_energy * a_measured / max(a_measured + b_measured, 1e-9), 2)
        b_energy = round(sync_mod.energy_for_blind_distance(
            total_energy - a_energy, b_km, b_blind,
            departure_blind_km=b_blind,
            # Past half blind the leg's own sliver is not a sample of it, and
            # this leg is a sliver by construction — the split just took most
            # of its distance away. See sync.BLIND_RATE_FALLBACK_SHARE.
            fleet_wh_per_km=_fleet_wh_per_km(session, drive.vehicle_id)), 2
        ) if total_energy else 0.0

    mid_coords = (boundary_coords or "").strip()
    mid_place, mid_area = (_place_and_area(mid_coords, session) if mid_coords
                           else ("", ""))

    def _mins(a: datetime, b: datetime) -> float:
        return round(max((b - a).total_seconds(), 0.0) / 60.0, 1)

    plan = {
        "drive_id": drive.id,
        "boundary_odo_km": round(boundary_odo_km, 3),
        "legs": [
            {"leg": 1, "route": [drive.start_location, mid_place or "(unknown)"],
             "odo": [drive.start_odo_km, round(boundary_odo_km, 3)],
             "distance_km": round(a_km, 1), "energy_kwh": a_energy or None,
             "blind_km": a_blind,
             "start_time": a_start.isoformat(timespec="minutes"),
             "end_time": a_end.isoformat(timespec="minutes"),
             "times_given": bool(first_start or first_end)},
            {"leg": 2, "route": [mid_place or "(unknown)", drive.end_location],
             "odo": [round(boundary_odo_km, 3), drive.end_odo_km],
             "distance_km": round(b_km, 1), "energy_kwh": b_energy or None,
             "blind_km": b_blind,
             "start_time": b_start.isoformat(timespec="minutes"),
             "end_time": b_end.isoformat(timespec="minutes"),
             "times_given": bool(second_start)},
        ],
        "was": {"distance_km": drive.distance_km,
                "energy_kwh": drive.energy_used_kwh,
                "route": [drive.start_location, drive.end_location]},
        "applied": apply,
    }
    if apply:
        second = Drive(
            vehicle_id=drive.vehicle_id,
            start_time=b_start, end_time=b_end,
            distance_km=round(b_km, 1), duration_min=_mins(b_start, b_end),
            # The measured SoC pair belongs to the watched stretch, which is in
            # this leg; energy_used_kwh above is the figure that actually gets
            # read, and it is set explicitly.
            start_soc=drive.start_soc, end_soc=drive.end_soc,
            energy_used_kwh=b_energy,
            avg_speed_kmh=round(b_km / max(_mins(b_start, b_end) / 60.0, 1e-9), 1),
            max_speed_kmh=drive.max_speed_kmh,
            outside_temp_c=drive.outside_temp_c,
            start_location=mid_place, start_area=mid_area, start_coords=mid_coords,
            end_location=drive.end_location, end_area=drive.end_area,
            end_coords=drive.end_coords,
            start_odo_km=round(boundary_odo_km, 3), end_odo_km=drive.end_odo_km,
            start_lost_km=0.0, start_recovered_km=b_blind,
            end_lost_km=drive.end_lost_km, end_est_km=drive.end_est_km,
            tail_trim_sec=drive.tail_trim_sec, end_gap_sec=drive.end_gap_sec,
            idle_tracked=False, tag=drive.tag,
            # A split of an estimated figure is still estimated, on both legs.
            # Losing the flag here would let a number this app invented pass
            # for a measurement on the strength of having been divided.
            energy_estimated=getattr(drive, "energy_estimated", False),
            source=drive.source, hand_repaired=True,
        )
        session.add(second)
        drive.hand_repaired = True
        # The original becomes the FIRST leg: it already carries the correct
        # start, so rewriting its end is the smaller change — and keeping its
        # id means anything referring to this trip still points at a real one.
        drive.end_time = a_end
        drive.start_time = a_start
        drive.distance_km = round(a_km, 1)
        drive.duration_min = _mins(a_start, a_end)
        drive.energy_used_kwh = a_energy
        drive.avg_speed_kmh = round(a_km / max(_mins(a_start, a_end) / 60.0, 1e-9), 1)
        drive.end_odo_km = round(boundary_odo_km, 3)
        drive.end_location, drive.end_area = mid_place, mid_area
        drive.end_coords = mid_coords
        # Its own SoC pair no longer describes anything measured — this leg was
        # never watched — so flatten it rather than leave a drop that would be
        # read as this drive's consumption. A streamed trip with nothing blind
        # was watched end to end: the drop is shared by distance instead.
        # (A few tens of metres unseen at the start, the usual gap before the
        # first reading, still leaves the trip watched: #3300 had 0.051 km.)
        if (drive.source or "") == "telemetry" and blind <= 0.5 and drive.start_soc is not None \
                and drive.end_soc is not None:
            mid_soc = round(drive.start_soc - (drive.start_soc - drive.end_soc) * a_km / max(a_km + b_km, 1e-9), 2)
            second.start_soc = mid_soc
            drive.end_soc = mid_soc
        else:
            drive.end_soc = drive.start_soc
        drive.start_recovered_km, drive.start_lost_km = a_blind, 0.0
        drive.end_lost_km, drive.end_est_km, drive.tail_trim_sec = 0.0, None, None
        # Its arrival instrumentation belonged to the trip's OLD end, which is
        # now the second leg's — this leg ends at a repair boundary no poll
        # ever saw, so there is no polling window to report.
        drive.end_gap_sec = None
        # And a peak speed nothing on this leg measured. When the whole leg was
        # blind the observed maximum came from the other one, so fall back to
        # the same honest floor used wherever no mid-drive reading exists:
        # the average, which the car demonstrably reached.
        if a_measured <= 0:
            drive.max_speed_kmh = drive.avg_speed_kmh
        drive.top_speed_kmh = None      # Live's was for the two legs together
        session.commit()
        plan["new_drive_id"] = second.id
    return plan


@router.get("/sync-log")
def sync_log(session: Session = Depends(get_session)):
    """What the polling loop has actually been doing, newest last.

    Exists because a gap in the record has several causes that look identical
    afterwards, and picking the wrong one wastes a day. Measured, trip 368:
    12.4 hours with no reading, two real drives inside it, and no way to tell
    whether the loop was skipping on the sleep back-off, finding the car
    unreadable, or simply not being called.

    Each run is an unbroken stretch of ticks that did the same thing:

      read     a snapshot was taken (vehicle_data)
      idle     the car was online but the read throttle declined it
      asleep   the car reported asleep/offline — nothing to read
      backoff  the sleep back-off skipped the tick before spending anything

    And ``no-tick``, which is not an outcome but a HOLE — a stretch longer
    than SYNC_SILENCE_MIN with nothing recorded at all. No tick can write
    that, which is exactly what makes it diagnostic: it means the request
    never arrived, so the fault is the cron or the host, not this app.
    """
    import json as _json

    runs = _json.loads(state.get(session, state.SYNC_LOG_KEY) or "[]")
    out: list[dict[str, Any]] = []
    prev_end = None

    def _clock(ts: float) -> str:
        # MYT, like every other timestamp this app stores or shows — see
        # sync._dt. Rendered with the server's own timezone instead, this read
        # eight hours off on the deployed host, and a night of back-off looked
        # like an afternoon of it while a drive that WAS being polled looked
        # like a gap. Exactly the confusion sync.now_local's docstring warns
        # about, in the one place built to end confusion.
        return datetime.fromtimestamp(ts, sync_mod.MYT).isoformat(timespec="minutes")

    def _silence(a: float, b: float) -> dict[str, Any]:
        return {
            "outcome": "no-tick", "minutes": round((b - a) / 60.0, 1),
            "from": _clock(a), "to": _clock(b),
            "note": "nothing ran — /api/sync was not called at all",
        }

    for r in runs:
        start, end = float(r.get("a") or 0), float(r.get("b") or 0)
        if prev_end is not None and start - prev_end > SYNC_SILENCE_MIN * 60:
            out.append(_silence(prev_end, start))
        row = {
            "outcome": r.get("o"),
            "ticks": r.get("n"),
            "minutes": round((end - start) / 60.0, 1),
            "from": _clock(start),
            "to": _clock(end),
        }
        if r.get("e"):
            row["error"] = r["e"]
        out.append(row)
        prev_end = end
    # A silence running up to NOW is the one that matters most — it is the
    # fault still happening — and it was the only one this couldn't see,
    # because a gap was only ever measured BETWEEN two runs. The log simply
    # stopped, and stopping is what it was built to report.
    if prev_end is not None and time.time() - prev_end > SYNC_SILENCE_MIN * 60:
        out.append({**_silence(prev_end, time.time()), "ongoing": True})
    silent = [r for r in out if r["outcome"] == "no-tick"]
    failed = [r for r in out if r["outcome"] == "error"]
    return {
        "runs": out,
        "silences": len(silent),
        "longest_silence_min": max((r["minutes"] for r in silent), default=0.0),
        # Surfaced separately because a run of these looks exactly like a dead
        # cron from the outside — the requests arrive and get a 500 — and the
        # two want opposite fixes.
        "errors": len(failed),
        "last_error": failed[-1]["error"] if failed else None,
        "note": ("No history yet — the log starts filling on the next tick."
                 if not runs else None),
    }


# What one tick of each outcome costs at the Tesla Fleet API, in billed
# requests. Read off the sync route itself, not assumed:
#   backoff  returns before list_vehicles — spends nothing
#   asleep   list_vehicles ran and found no car online
#   idle     list_vehicles ran; the read throttle declined vehicle_data
#   read     list_vehicles + vehicle_data
# "error" is the one that can't be pinned down after the fact — a tick can
# fail on either side of the list — so it's counted as one, an under-estimate
# only when the failure came after a successful read.
TICK_REQUESTS = {"backoff": 0, "asleep": 1, "idle": 1, "read": 2, "error": 1}

# What Tesla bills per request, and the monthly discount every account gets.
# Both are the published figures, kept here so the endpoint below can answer
# the only question anyone actually asks of the log — "am I going to be
# charged" — instead of handing back a number of ticks to convert by hand.
RM_PER_REQUEST = 0.00894
RM_FREE_ALLOWANCE = 45.0


@router.get("/sync-log/summary")
def sync_log_summary(session: Session = Depends(get_session)):
    """The sync log added up per day, as billed Tesla requests.

    Exists because /api/sync-log is unreadable at the size that matters. A
    day of active polling is hundreds of runs, and the question it gets
    opened for is not "what happened at 14:32" but "where is the bill going"
    — which needs the whole window summed, not listed. Measured: 7,864
    requests over 25 days against a RM 45 allowance, with no way to tell from
    the log itself which outcome was spending it.

    Each outcome's cost is TICK_REQUESTS above. The split is the lever map:
    ``asleep`` requests are the sleep recheck (settings.sleep_recheck_min),
    ``idle`` requests are the cron firing faster than the read throttle will
    use (the cron interval), and ``read`` requests are the only ones that
    bring data back. Cutting spend means cutting the first two.

    Ticks are attributed to days proportionally across a run's span rather
    than dumped on its first day — a single ``asleep`` run routinely covers a
    whole night and would otherwise charge the entire overnight recheck to
    yesterday.
    """
    import json as _json

    try:
        runs = _json.loads(state.get(session, state.SYNC_LOG_KEY) or "[]")
    except ValueError:
        runs = []
    if not runs:
        return {"days": [], "note": "No history yet — the log starts filling on the next tick."}

    outcomes = ("read", "idle", "asleep", "backoff", "error")
    days: dict[str, dict[str, float]] = {}

    def _day(ts: float) -> str:
        return datetime.fromtimestamp(ts, sync_mod.MYT).date().isoformat()

    def _add(date: str, outcome: str, ticks: float) -> None:
        row = days.setdefault(date, {o: 0.0 for o in outcomes})
        row[outcome] = row.get(outcome, 0.0) + ticks

    for r in runs:
        start, end = float(r.get("a") or 0), float(r.get("b") or 0)
        outcome, n = r.get("o") or "error", float(r.get("n") or 0)
        if n <= 0:
            continue
        span = max(end - start, 0.0)
        if span <= 0 or _day(start) == _day(end):
            _add(_day(start), outcome, n)
            continue
        # Split across the midnights the run crosses, in proportion to how
        # much of its span fell either side of each.
        cursor = start
        while cursor < end:
            midnight = datetime.fromtimestamp(cursor, sync_mod.MYT).replace(
                hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            slice_end = min(end, midnight.timestamp())
            _add(_day(cursor), outcome, n * (slice_end - cursor) / span)
            cursor = slice_end

    rows = []
    for date in sorted(days):
        counts = days[date]
        requests = sum(TICK_REQUESTS.get(o, 1) * counts.get(o, 0.0) for o in outcomes)
        rows.append({
            "date": date,
            **{o: round(counts.get(o, 0.0)) for o in outcomes},
            "ticks": round(sum(counts.values())),
            "requests": round(requests),
            "rm": round(requests * RM_PER_REQUEST, 2),
        })

    # The first and last days in the window are partial — the log's oldest
    # runs have been trimmed to fit SYNC_LOG_MAX_CHARS, and today isn't over —
    # so neither can carry a daily rate. With fewer than three days there is
    # no whole day to average and the projection is withheld rather than
    # guessed from a half one.
    whole = rows[1:-1]
    by_outcome = {
        o: round(sum(TICK_REQUESTS.get(o, 1) * days[r["date"]].get(o, 0.0) for r in whole))
        for o in outcomes
    }
    per_day = round(sum(r["requests"] for r in whole) / len(whole), 1) if whole else None
    projection = None
    if per_day:
        month = per_day * 30.0
        # What per-day rate keeps the month inside the allowance — the number
        # the cron interval has to be chosen to hit.
        budget_per_day = RM_FREE_ALLOWANCE / RM_PER_REQUEST / 30.0
        projection = {
            "requests_per_month": round(month),
            "rm_gross": round(month * RM_PER_REQUEST, 2),
            "rm_due": round(max(month * RM_PER_REQUEST - RM_FREE_ALLOWANCE, 0.0), 2),
            "free_per_day": round(budget_per_day),
            "cut_needed_pct": round(max(1.0 - budget_per_day / per_day, 0.0) * 100.0, 1),
        }

    # WHY A THREE-DAY LOG CAN DISAGREE WITH THE MONTH'S BILL.
    #
    # An open trip or an open charge bypasses the read throttle outright —
    # see the sync route, where trip_in_progress and charge_in_progress both
    # skip the "due" check that sync_poll_interval_min otherwise imposes. So
    # for as long as either is open, EVERY cron tick spends a full read
    # (list_vehicles + vehicle_data), once a minute, however long it lasts.
    #
    # Driving earns that: distance, peak speed and both trip boundaries are
    # only as good as the polling behind them. A charge does not — its logged
    # quantities are its two SoC ends, its energy and its duration, none of
    # which need minute resolution — and it is the one that runs for hours.
    #
    # This is measured from the sessions themselves, not from the log: the log
    # is trimmed to a few days (SYNC_LOG_MAX_CHARS) and a window that happens
    # to contain no charge reads far cheaper than the month it sits in.
    live = None
    if per_day:
        ticks_per_min = sum(r["ticks"] for r in whole) / len(whole) / 1440.0
        since = sync_mod.now_local() - timedelta(days=30)
        drive_min = session.scalar(select(func.coalesce(func.sum(Drive.duration_min), 0.0))
                                   .where(Drive.start_time >= since)) or 0.0
        charge_min = session.scalar(select(func.coalesce(func.sum(Charge.duration_min), 0.0))
                                    .where(Charge.start_time >= since)) or 0.0
        session_min = drive_min + charge_min
        # What those sessions WOULD have cost if every minute of them had been
        # polled at the rate the cron runs at today.
        expected = session_min / 30.0 * ticks_per_min * TICK_REQUESTS["read"]
        # What reads actually cost, from the log. This is the ground truth and
        # the estimate above must never be reported over it: the first version
        # of this said 462 a day on a day that measurably spent 255.
        measured = by_outcome["read"] / len(whole)
        # THE RATIO IS THE WARNING. It is 1.0 only if every logged session
        # minute was watched by this loop at today's tick rate, and there are
        # several reasons it isn't: drives imported from elsewhere, or
        # reconstructed after a blackout, carry a duration nothing ever polled,
        # and so does any stretch the loop was down for. Well under 1 means the
        # session history is not a billing model, so the split below takes only
        # the MIX from those durations and the LEVEL from the log.
        share = (charge_min / session_min) if session_min else 0.0
        live = {
            "ticks_per_min": round(ticks_per_min, 2),
            "drive_min_per_day": round(drive_min / 30.0, 1),
            "charge_min_per_day": round(charge_min / 30.0, 1),
            "read_requests_per_day": round(measured),
            "charge_requests_per_day": round(measured * share),
            "drive_requests_per_day": round(measured * (1 - share)),
            # What throttling a charge to one read every five minutes would
            # give back. Nothing a charge records needs finer than that; the
            # only thing it costs is how quickly the end of one is noticed.
            "charge_saving_at_5min": round(measured * share * (1 - 1 / 5.0)),
            "polled_share": round(measured / expected, 2) if expected else None,
            "note": (None if not expected or measured / expected >= 0.8 else
                     "Logged sessions cover far more time than this loop has "
                     "polled — imported or reconstructed history, or a stretch "
                     "the loop was down. Only the drive/charge MIX is taken "
                     "from them; the level comes from the log."),
        }

    return {
        "from": rows[0]["date"],
        "to": rows[-1]["date"],
        "partial_days": [rows[0]["date"], rows[-1]["date"]],
        "days": rows,
        # Whole days only, so this is the split the projection is built on.
        "requests_by_outcome": by_outcome,
        "requests_per_day": per_day,
        # What the log window cannot show: see the comment above.
        "live_polling": live,
        "projection": projection,
        "per_request_rm": RM_PER_REQUEST,
        "free_allowance_rm": RM_FREE_ALLOWANCE,
        "note": None if whole else "Fewer than three days logged — no whole day to average.",
    }

@router.get("/recheck-plan")
def recheck_plan(
    days: int = Query(RECHECK_FIT_DAYS, ge=7, le=365),
    wide_min: float = Query(40.0, gt=0, allow_inf_nan=False),
    max_departures: int = Query(0, ge=0),
    session: Session = Depends(get_session),
):
    """Which hours of the day the sleep recheck could be widened in, and what
    that would save — measured, before any polling behaviour is changed.

    The recheck is the single biggest line on the Fleet API bill: 137 of one
    logged day's 255 requests went on confirming a parked car was still
    parked. Widening it flat costs accuracy exactly where this app is already
    weakest — a departure goes unseen for up to one recheck interval, and that
    unseen stretch is the blind head every trip audit keeps running into.

    But the cost is not spread evenly across the day. A recheck at 03:00 is
    protecting against a departure that has never once happened, while one at
    06:40 is protecting the commute. So this pairs two measurements:

      * when departures actually happen, from the drive rows
      * where the recheck spend actually falls, from the sync log

    An hour is QUIET when neither it nor the following hour has more than
    ``max_departures`` in the window. The look-ahead is the point: widening
    06:00 to forty minutes puts a 07:05 departure at risk just as surely as a
    06:05 one, so an hour that merely leads into a busy one is not safe.

    NEVER (max_departures=0) is the strict reading and on real data it is too
    strict to be worth anything. Measured: 199 departures over 90 days left
    exactly two quiet hours and a saving of 7 requests a day, because single
    one-off departures at 00:00, 04:00 and 23:00 each protected a whole block
    of the night in perpetuity. One departure in three months is not a
    pattern; it is a number to weigh.

    So ``departures_at_risk`` weighs it: how many departures in the window
    fell in an hour this plan would widen. That is the honest price of the
    saving, in the only unit that matters — trips that would have started
    inside a longer blind window. It is an upper bound, counting each quiet
    hour and the one after it.

    Read-only. Nothing here changes what the loop does.
    """
    import json as _json

    settings = get_settings()
    since = sync_mod.now_local() - timedelta(days=days)
    starts = session.scalars(
        select(Drive.start_time).where(Drive.start_time >= since)).all()
    by_hour = [0] * 24
    for ts in starts:
        if ts is not None:
            by_hour[ts.hour] += 1
    # The same fit the loop runs, not a second copy of the rule — this
    # endpoint's whole job is to explain what the loop is doing, which it can
    # only do while the two cannot drift apart.
    quiet, busy, at_risk = _fit_recheck_hours(session, days, max_departures)

    # Where the recheck spend falls, bucketed by hour of day. Same
    # proportional spreading the daily summary uses: an asleep run covers a
    # whole night in one row, and charging it to the hour it started would
    # invent a spike at bedtime and show nothing for the rest of the night.
    try:
        runs = _json.loads(state.get(session, state.SYNC_LOG_KEY) or "[]")
    except ValueError:
        runs = []
    asleep_hour = [0.0] * 24
    span_start = span_end = None
    for r in runs:
        a, b = float(r.get("a") or 0), float(r.get("b") or 0)
        span_start = a if span_start is None else min(span_start, a)
        span_end = b if span_end is None else max(span_end, b)
        if r.get("o") != "asleep":
            continue
        n, span = float(r.get("n") or 0), max(b - a, 0.0)
        if n <= 0:
            continue
        if span <= 0:
            asleep_hour[datetime.fromtimestamp(a, sync_mod.MYT).hour] += n
            continue
        cursor = a
        while cursor < b:
            here = datetime.fromtimestamp(cursor, sync_mod.MYT)
            nxt = (here.replace(minute=0, second=0, microsecond=0)
                   + timedelta(hours=1)).timestamp()
            slice_end = min(b, nxt)
            asleep_hour[here.hour] += n * (slice_end - cursor) / span
            cursor = slice_end
    logged_days = ((span_end - span_start) / 86400.0
                   if span_start is not None and span_end and span_end > span_start else 0.0)

    # Widening from the current interval to wide_min removes this share of the
    # rechecks in an hour. One list_vehicles per recheck, so ticks are requests.
    factor = max(1.0 - settings.sleep_recheck_min / wide_min, 0.0)
    quiet_ticks = sum(asleep_hour[h] for h in quiet)
    saving = quiet_ticks / logged_days * factor if logged_days else None
    # And what tightening the busy hours costs. Going from the base interval
    # to the busy one multiplies the rechecks in those hours; the extra is
    # what that multiple adds. This is the price of the blind heads, and it
    # belongs beside the saving rather than in a separate reading — the two
    # are one decision.
    busy_ticks = sum(asleep_hour[h] for h in busy)
    busy_factor = max(settings.sleep_recheck_min / settings.sleep_recheck_busy_min - 1.0, 0.0)
    cost = busy_ticks / logged_days * busy_factor if logged_days else None

    return {
        "days": days,
        "departures": len(starts),
        "sleep_recheck_min": settings.sleep_recheck_min,
        "wide_min": wide_min,
        "hours": [
            {"hour": h, "departures": by_hour[h],
             "recheck_per_day": round(asleep_hour[h] / logged_days, 1) if logged_days else None,
             # What that observed rate implies the hour is ACTUALLY being
             # polled at, which is the only way to tell a change that shipped
             # from one that shipped and did nothing. A quiet hour reading 1.5
             # rechecks an hour is running at forty minutes; one still reading
             # 6 is running at ten, whatever the settings say.
             "implied_interval_min": (round(60.0 / (asleep_hour[h] / logged_days), 1)
                                      if logged_days and asleep_hour[h] else None),
             "quiet": h in quiet, "busy": h in busy}
            for h in range(24)
        ],
        "quiet_hours": quiet,
        "busy_hours": busy,
        "busy_min": settings.sleep_recheck_busy_min,
        # How many of the window's departures fall in an hour that is now
        # polled tightly — the share of trips whose blind head this halves.
        "departures_covered": sum(by_hour[h] for h in busy),
        "cost_per_day": round(cost) if cost is not None else None,
        "net_per_day": (round(cost - saving)
                        if cost is not None and saving is not None else None),
        "max_departures": max_departures,
        # The price of the saving, in trips rather than requests.
        "departures_at_risk": at_risk,
        "logged_days": round(logged_days, 1),
        "saving_per_day": round(saving) if saving is not None else None,
        "rm_saved_per_month": round(saving * 30 * RM_PER_REQUEST, 2) if saving is not None else None,
        # A quiet hour is only as trustworthy as the history behind it. Too
        # few departures and "never happened here" just means "not yet".
        "in_effect": settings.sleep_recheck_quiet_min,
        # saving_per_day and cost_per_day are measured against the rates the
        # log OBSERVED, so once a change is live they stop describing it and
        # start describing whatever is left. A quiet hour already running at
        # forty minutes has almost nothing further to give, and its shrinking
        # saving is the change working rather than failing — read
        # implied_interval_min for that, not these two.
        "measured_from": "observed rates in the log window, so these are what "
                         "a FURTHER change would be worth, not what an "
                         "already-live one has banked",
        "note": ("Too few departures logged to call any hour quiet — widen "
                 "``days`` or wait for more history."
                 if len(starts) < QUIET_HOURS_MIN_DEPARTURES else None),
    }

@router.get("/polling-coverage")
def polling_coverage(session: Session = Depends(get_session)):
    """How much of each trip was actually watched, minute by minute.

    Every blind head, every "estimated" trip and most of the manual repairs
    trace back to the same thing: a stretch of driving nobody polled. What has
    never been measured is how big that stretch usually is, or where the
    unwatched minutes go — and the difference matters, because the causes want
    opposite fixes. A car reporting itself offline mid-drive cannot be polled
    harder. A cron that isn't firing can.

    The measurement is an intersection. The sync log timestamps every run of
    ticks and what each run did; a drive knows when it started and stopped. So
    for each trip, how many of its minutes fell inside a run that READ the car,
    how many fell inside one that found it unreachable, and how many fell in no
    run at all — the last being the loop not running, which no tick can record.

    Counting BatteryReading rows cannot answer this: one is written only when
    the whole-percent SoC moves or a state flag flips, so a densely polled
    drive and a sparsely polled one leave nearly the same number.

    Bounded by the sync log's own window, which is a few days (see
    SYNC_LOG_MAX_CHARS) — this is a diagnosis of the loop, not a history.
    """
    import json as _json

    try:
        runs = [r for r in _json.loads(state.get(session, state.SYNC_LOG_KEY) or "[]")
                if r.get("a") and r.get("b")]
    except ValueError:
        runs = []
    if not runs:
        return {"trips": [], "note": "No sync log yet — nothing to intersect."}

    span_a = min(float(r["a"]) for r in runs)
    span_b = max(float(r["b"]) for r in runs)
    # How far apart ticks actually are, from the runs that contain more than
    # one. Measured rather than assumed, because it is the width of the
    # phantom above and a wrong value would either restore the phantom or
    # paper over a real hole.
    spacings = sorted((float(r["b"]) - float(r["a"])) / (float(r["n"]) - 1)
                      for r in runs if (r.get("n") or 0) > 1
                      and float(r["b"]) > float(r["a"]))
    tick_sec = min(percentile(spacings, 0.5), 180.0) if spacings else 60.0
    # Each run's coverage, ending one tick after its last — but never past
    # where the next run starts, or two runs would both claim the same minute
    # and the total would exceed the trip.
    ordered = sorted(runs, key=lambda r: float(r["a"]))
    covers = [
        (r, float(r["a"]),
         min(float(r["b"]) + tick_sec,
             float(ordered[i + 1]["a"]) if i + 1 < len(ordered) else float("inf")))
        for i, r in enumerate(ordered)
    ]

    def _epoch(dt: datetime) -> float:
        return dt.replace(tzinfo=sync_mod.MYT).timestamp()

    drives = session.scalars(
        select(Drive)
        .where(Drive.start_time >= datetime.fromtimestamp(span_a, sync_mod.MYT).replace(tzinfo=None))
        .order_by(Drive.start_time)).all()

    outcomes = ("read", "idle", "asleep", "backoff", "error")
    rows, totals = [], dict.fromkeys(outcomes + ("duration", "unlogged"), 0.0)
    for d in drives:
        if not d.end_time:
            continue
        a, b = _epoch(d.start_time), _epoch(d.end_time)
        if b <= a or a < span_a or b > span_b:
            continue  # only trips the log fully covers can be judged
        split = dict.fromkeys(outcomes, 0.0)
        for r, r_from, r_to in covers:
            # A run records its FIRST and LAST tick, so the minute after its
            # last tick belongs to it too — the next tick simply hadn't
            # happened yet. Without that, every change of outcome manufactures
            # a phantom gap, and during a drive the outcome alternates
            # constantly (read, idle, read). Measured: this reported 19% of
            # drive minutes as "no tick ran" against a sync log showing an
            # unbroken 1.0 ticks a minute, and that phantom was used to
            # accuse a cron that was working perfectly.
            overlap = min(r_to, b) - max(r_from, a)
            if overlap > 0:
                split[r.get("o") or "error"] = split.get(r.get("o") or "error", 0.0) + overlap / 60.0
        minutes = (b - a) / 60.0
        # Minutes inside no run at all, and no tick's shadow either. Not an
        # outcome — a hole. No tick can write one, which is what makes it
        # diagnostic: the request never came.
        unlogged = max(minutes - sum(split.values()), 0.0)
        totals["duration"] += minutes
        totals["unlogged"] += unlogged
        for o in outcomes:
            totals[o] += split[o]
        rows.append({
            "drive_id": d.id,
            "route": f"{d.start_location} → {d.end_location}",
            "start": d.start_time.isoformat(timespec="minutes"),
            "minutes": round(minutes, 1),
            **{o: round(split[o], 1) for o in outcomes},
            "unlogged": round(unlogged, 1),
            "watched_pct": round(split["read"] / minutes * 100.0, 1) if minutes else None,
            # What the trip itself says it could not see, for comparison: the
            # two should agree, and a trip reporting no blind head while this
            # says it was barely watched is a contradiction worth knowing.
            "blind_km": round(d.start_recovered_km or 0.0, 2),
        })

    dur = totals["duration"]
    blind_km = sum(r["blind_km"] for r in rows)
    backoff_min = totals["backoff"]
    verdict = None
    if dur:
        # Rank the three ways a driving minute goes unread, because they have
        # nothing in common but the symptom. The first version of this
        # compared only asleep against unlogged and never looked at backoff at
        # all — which on the first real data pointed at the cron while the
        # app's own sleep window was the largest cause by a wide margin.
        worst = max(("backoff", backoff_min), ("unlogged", totals["unlogged"]),
                    ("asleep", totals["asleep"]), key=lambda x: x[1])[0]
        if totals["read"] / dur >= 0.9:
            verdict = ("Drives are being watched nearly minute by minute. The "
                       "blind stretches are at the EDGES — before a departure "
                       "is noticed and after an arrival — not inside the drive.")
        elif worst == "backoff":
            verdict = ("The sleep back-off suppressed polling while the car "
                       "was already driving. It arms when every car is quiet "
                       "and then runs to completion, so a departure inside "
                       "that window is unseen until it expires — this app's "
                       "own doing, and the direct cause of the blind heads. "
                       "The interval is settings.sleep_recheck_min.")
        elif worst == "asleep":
            verdict = ("Much of the driving happens while the car reports "
                       "itself unreachable. Polling harder cannot fix that — "
                       "the reads would fail — and it is the ceiling on how "
                       "well any trip here can be measured.")
        else:
            verdict = ("Much of the driving falls in no tick at all, which "
                       "means the loop was not running. That is the cron or "
                       "the host, not this app, and it IS fixable.")
    return {
        "from": datetime.fromtimestamp(span_a, sync_mod.MYT).isoformat(timespec="minutes"),
        "to": datetime.fromtimestamp(span_b, sync_mod.MYT).isoformat(timespec="minutes"),
        "trips": rows,
        "drive_minutes": round(dur, 1),
        "minutes_by_outcome": {o: round(totals[o], 1) for o in outcomes},
        "minutes_unlogged": round(totals["unlogged"], 1),
        "watched_pct": round(totals["read"] / dur * 100.0, 1) if dur else None,
        "blind_km": round(blind_km, 2),
        # The test of whether the back-off is merely correlated with the blind
        # heads or is actually driving them. Every blind kilometre divided by
        # every suppressed minute: land near a road speed and the two are the
        # same event seen from either end, since a suppressed minute can only
        # produce blind distance at whatever speed the car was doing.
        "blind_kmh_implied": (round(blind_km / (backoff_min / 60.0), 1)
                              if backoff_min else None),
        "verdict": verdict,
        "note": None if rows else
                "No trip falls entirely inside the log's window yet — the log "
                "holds only a few days, and a trip is judged only if both its "
                "ends are covered.",
    }

@router.api_route("/repair-trip-energy", methods=["GET", "POST"])
def repair_trip_energy(
    drive_id: int = Query(...),
    true_wh_per_km: float | None = Query(None, allow_inf_nan=False),
    true_consumed_pct: float | None = Query(None, allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Replace an ESTIMATED trip energy with the car's own measurement.

    A departure recovered from a blackout brings its distance back but not
    always its energy: when the gap is longer than STALE_ANCHOR_MAX_MIN the
    SoC at the far end carries the park's standby drain, so taking it would
    move hours of idling into the drive. The blind stretch is priced instead —
    the trip's own measured rate, plus the departure premium over the opening
    kilometres (see energy_for_blind_distance).

    That is an extrapolation, and it is only as good as the assumption that the
    unseen stretch drove like the rest. Measured, both ways: trip 359's blind
    head cost 1.10x the rest of its drive, trip 366's 0.91x, against a premium
    that assumes 1.55x over the opening kilometres. Where the car has measured
    the whole drive, its figure beats any rate we can project.

    Give ``true_wh_per_km`` (the car's Current Drive readout) or
    ``true_consumed_pct`` (its energy-app percentage). Prefer the percentage
    where the two disagree — Tesla's trip meter has read ~2% below its own
    percentage on several trips here — though it is worth knowing that the
    percentage route multiplies by the capacity constant while Wh/km does not.

    Refuses a trip whose energy was measured end to end: there the reading is
    not an estimate, and a disagreement is a different fault that this must not
    bury. Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    if not (drive.start_recovered_km and drive.start_recovered_km > 0):
        raise HTTPException(
            409, f"Trip {drive_id} has no recovered distance, so its energy is "
                 f"a direct measurement rather than a projection. A "
                 f"disagreement there is a different fault.")
    if (true_wh_per_km is None) == (true_consumed_pct is None):
        raise HTTPException(
            409, "Give exactly one of 'true_wh_per_km' or 'true_consumed_pct'.")

    if true_wh_per_km is not None:
        new_energy = round(true_wh_per_km * drive.distance_km / 1000.0, 2)
    else:
        vehicle = session.get(Vehicle, drive.vehicle_id)
        capacity_kwh = _usable_capacity(session, vehicle, get_settings())[0]
        new_energy = round(true_consumed_pct / 100.0 * capacity_kwh, 2)

    rate = new_energy * 1000.0 / drive.distance_km if drive.distance_km else 0.0
    if not (sync_mod.MIN_PLAUSIBLE_WH_PER_KM <= rate <= sync_mod.MAX_PLAUSIBLE_WH_PER_KM):
        raise HTTPException(
            409, f"That works out to {rate:.0f} Wh/km over {drive.distance_km} km, "
                 f"outside the plausible {sync_mod.MIN_PLAUSIBLE_WH_PER_KM:.0f}-"
                 f"{sync_mod.MAX_PLAUSIBLE_WH_PER_KM:.0f} range. Check the figure.")

    plan = {
        "drive_id": drive.id,
        "recovered_km": drive.start_recovered_km,
        "energy_kwh": [drive.energy_used_kwh, new_energy],
        "wh_per_km": [drive.wh_per_km, round(rate, 1)],
        "applied": apply,
    }
    if apply:
        drive.energy_used_kwh = new_energy   # wh_per_km and cost derive from this
        session.commit()
    return plan


@router.api_route("/repair-lost-departure", methods=["GET", "POST"])
def repair_lost_departure(
    drive_id: int = Query(...),
    true_distance_km: float = Query(..., allow_inf_nan=False),
    true_duration_min: float | None = Query(None, allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Give a trip back the departure a blackout took, from the previous trip's
    own end.

    ``start_lost_km`` records distance the car really covered before this trip's
    anchor. Sync recovers it where it can, but a row already written keeps
    whatever it was given — and the case that most needs this is exactly the one
    sync used to decline: a long blackout that hid the previous arrival AND the
    departure after it.

    Neither odometer repair fits. repair_trip_boundary trades distance between
    two trips that share a boundary; here the ground belongs to nobody, sitting
    in the hole between one trip's end and the next one's start.
    repair_departure_start moves a start the other way, forward off a park it
    swallowed.

    ``true_distance_km`` is the car's own trip meter and is required, not
    advisory: the repair is only allowed when moving the start back to the
    previous trip's end reproduces the figure the car itself reports. That makes
    it self-validating — the hole is proven to be this trip's missing head
    rather than a journey nobody logged, which is the one thing two odometer
    readings cannot tell apart.

    Energy comes with the distance, priced by the same model sync would have
    used (see energy_for_blind_distance), with the opening kilometres carrying
    their departure premium. The clock moves only when the car's own duration
    says so — a row written before this repair existed already had its start
    back-estimated, and moving it twice would be worse than leaving it.

    Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    if drive.start_odo_km is None or drive.end_odo_km is None:
        raise HTTPException(
            409, f"Trip {drive_id} has no odometer anchors, so there is nothing "
                 f"to measure the hole against.")
    prev_d = session.scalars(
        select(Drive).where(Drive.vehicle_id == drive.vehicle_id,
                            Drive.start_time < drive.start_time)
        .order_by(Drive.start_time.desc()).limit(1)
    ).first()
    if prev_d is None or prev_d.end_odo_km is None:
        raise HTTPException(
            409, "No previous trip with an odometer reading, so there is no "
                 "origin to move this one back to.")
    recovered = round(drive.start_odo_km - prev_d.end_odo_km, 3)
    if recovered <= 0:
        raise HTTPException(
            409, f"Trip {drive_id} already starts where trip {prev_d.id} ended "
                 f"(gap {recovered} km). Nothing was lost between them.")
    new_span = round(drive.end_odo_km - prev_d.end_odo_km, 3)
    # The car reads to 0.1 km and so does the span it is compared against, so
    # allow both roundings — but no more. Past that the hole is not this trip's
    # missing head and must not be handed to it.
    if abs(new_span - true_distance_km) > 0.2:
        raise HTTPException(
            409, f"Moving the start back to trip {prev_d.id}'s end would make "
                 f"trip {drive_id} {new_span} km, but the car reports "
                 f"{true_distance_km} km. The hole between them is not this "
                 f"trip's missing departure.")

    new_energy = (round(sync_mod.energy_for_blind_distance(
        drive.energy_used_kwh, new_span, recovered, departure_blind_km=recovered), 2)
        if drive.energy_used_kwh else drive.energy_used_kwh)
    new_duration = drive.duration_min if true_duration_min is None else true_duration_min
    new_start_time = (drive.start_time if true_duration_min is None
                      else drive.end_time - timedelta(minutes=true_duration_min))
    new_distance = round(new_span, 1)
    plan = {
        "drive_id": drive.id,
        "from_trip": {"id": prev_d.id, "end_location": prev_d.end_location,
                      "end_odo_km": prev_d.end_odo_km},
        "recovered_km": recovered,
        "start_odo_km": [drive.start_odo_km, round(prev_d.end_odo_km, 3)],
        "distance_km": [drive.distance_km, new_distance],
        "energy_kwh": [drive.energy_used_kwh, new_energy],
        "start_location": [drive.start_location, prev_d.end_location],
        "start_time": [drive.start_time.isoformat(timespec="minutes"),
                       new_start_time.isoformat(timespec="minutes")],
        "duration_min": [drive.duration_min, new_duration],
        "applied": apply,
    }
    if apply:
        drive.start_odo_km = round(prev_d.end_odo_km, 3)
        drive.distance_km = new_distance
        drive.energy_used_kwh = new_energy   # wh_per_km derives from this
        # The ground was real but no poll ever saw it, which is precisely what
        # start_recovered_km means — and it is no longer lost.
        drive.start_recovered_km = round((drive.start_recovered_km or 0.0) + recovered, 3)
        drive.start_lost_km = 0.0
        if prev_d.end_coords:
            drive.start_coords = prev_d.end_coords
            drive.start_location = prev_d.end_location
            drive.start_area = prev_d.end_area
        drive.start_time = new_start_time
        drive.duration_min = new_duration
        if new_duration:
            drive.avg_speed_kmh = round(new_distance / (new_duration / 60.0), 1)
        drive.hand_repaired = True
        session.commit()
    return plan


@router.api_route("/set-trip-stop", methods=["GET", "POST"])
def set_trip_stop(
    drive_id: int = Query(...),
    name: str | None = Query(None, max_length=120),
    coords: str | None = Query(None, max_length=60),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Name the stop between a trip and the one after it.

    A split (repair-split-trip) leaves that stop unnamed when nothing recorded
    where the car stood, which is exactly when a split is needed: 1 November,
    #3300 and #3303 met at a stop in poor coverage. Give ``coords`` ("lat,
    lon", looked up like any other place) or a ``name``, or both (the name
    wins as the label, the coordinates are kept). Sets this trip's end and,
    when the next trip starts on the same odometer reading, that trip's start.
    Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    label, area, raw = (name or "").strip(), "", (coords or "").strip()
    if raw:
        if not pricing_prefs._is_coords(raw):
            raise HTTPException(422, "coords must look like '5.3697, 100.3153'.")
        found, area = _place_and_area(raw, session)
        label = label or found
    if not label:
        raise HTTPException(422, "Give a name, coordinates, or both.")
    nxt = session.scalars(
        select(Drive).where(Drive.vehicle_id == drive.vehicle_id,
                            Drive.start_time > drive.start_time)
        .order_by(Drive.start_time).limit(1)).first()
    joins = (nxt is not None and drive.end_odo_km is not None and nxt.start_odo_km is not None
             and abs(nxt.start_odo_km - drive.end_odo_km) <= 0.002)
    plan = {"drive_id": drive.id, "end_location": [drive.end_location, label],
            "next_drive_id": nxt.id if joins else None,
            "next_start_location": [nxt.start_location, label] if joins else None,
            "coords": raw or None, "applied": apply}
    if apply:
        drive.end_location, drive.end_area = label, area or drive.end_area
        if raw:
            drive.end_coords = raw
        if joins:
            nxt.start_location, nxt.start_area = label, area or nxt.start_area
            if raw:
                nxt.start_coords = raw
        session.commit()
    return plan


@router.get("/negative-energy-trips")
def negative_energy_trips(session: Session = Depends(get_session)):
    """List the trips saved with an energy below zero, each with the link that
    repairs it.

    A trip that ran through a charge measured the charge as negative driving
    (#3292 saved -3.015 kWh) and took that much off every total. Read only.
    """
    rows = session.scalars(
        select(Drive).where(Drive.energy_used_kwh < 0).order_by(Drive.start_time)).all()
    out = []
    for d in rows:
        charge = session.scalars(
            select(Charge).where(Charge.vehicle_id == d.vehicle_id,
                                 Charge.end_time >= d.start_time,
                                 Charge.end_time < d.end_time)
            .order_by(Charge.end_time.desc()).limit(1)).first()
        out.append({
            "drive_id": d.id,
            "start_time": d.start_time.isoformat(timespec="minutes"),
            "end_time": d.end_time.isoformat(timespec="minutes"),
            "distance_km": d.distance_km,
            "energy_kwh": d.energy_used_kwh,
            "charge_id": charge.id if charge else None,
            "repair": (f"/api/repair-trip-after-charge?drive_id={d.id}" if charge
                       else None),
            "note": ("ran through charge #%d" % charge.id if charge else
                     "no saved charge inside it; ask before repairing"),
        })
    return {"count": len(out),
            "kwh_missing_from_totals": round(-sum(d.energy_used_kwh for d in rows), 2),
            "trips": out}


@router.api_route("/repair-trip-after-charge", methods=["GET", "POST"])
def repair_trip_after_charge(
    drive_id: int = Query(...),
    true_wh_per_km: float | None = Query(None, allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Start a trip after the charge it was wrongly opened across.

    A trip that opened as the car rolled into a charging bay, before the
    stored path knew the cable was in, ran on through the whole session: 2
    November, #3292 began at 12:01 though the car charged until 12:09 (charge
    #102) and only then drove out. Sync now ends such a trip on the battery's
    own rising energy (sync.CHARGE_PROVES_KWH); this puts a row already saved
    right. The start moves to the charge's end and takes its SoC and place.

    A trip like that often has no energy at all (the meter it starts from was
    taken mid-charge). ``true_wh_per_km`` (the car's Current Drive or Since
    Charge readout) fills it; without one the median rate of this car's recent
    measured trips is used. Either way the trip is flagged energy_estimated,
    which keeps it out of the accuracy figures. Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    charge = session.scalars(
        select(Charge).where(Charge.vehicle_id == drive.vehicle_id,
                             Charge.end_time > drive.start_time,
                             Charge.end_time < drive.end_time)
        .order_by(Charge.end_time.desc()).limit(1)).first()
    if charge is None:
        done = session.scalars(
            select(Charge).where(Charge.vehicle_id == drive.vehicle_id,
                                 Charge.end_time == drive.start_time).limit(1)).first()
        if done is not None and not (drive.energy_used_kwh and drive.energy_used_kwh > 0):
            charge = done       # start already moved; the energy still needs filling
        elif done is not None and getattr(drive, "hand_repaired", False):
            raise HTTPException(
                409, f"Trip {drive_id} already starts at "
                     f"{drive.start_time.isoformat(timespec='minutes')}, when "
                     f"charge {done.id} ended: it has been repaired. Energy "
                     f"{drive.energy_used_kwh} kWh.")
    if charge is None:
        near = session.scalars(
            select(Charge).where(Charge.end_time >= drive.start_time - timedelta(hours=3),
                                 Charge.start_time <= drive.end_time + timedelta(hours=3))
            .order_by(Charge.end_time)).all()
        seen = "; ".join(
            f"#{c.id} {c.start_time.isoformat(timespec='minutes')}-"
            f"{c.end_time.isoformat(timespec='minutes')} (vehicle {c.vehicle_id})"
            for c in near) or "none within 3 hours"
        raise HTTPException(
            409, f"No charge ended inside trip {drive_id} "
                 f"({drive.start_time.isoformat(timespec='minutes')}-"
                 f"{drive.end_time.isoformat(timespec='minutes')}, vehicle "
                 f"{drive.vehicle_id}). Charges nearby: {seen}.")
    energy = drive.energy_used_kwh
    estimated = bool(getattr(drive, "energy_estimated", False))
    source = "kept"
    # Measured across a charge the meter runs backwards: #3292 saved -3.015
    # kWh, the 8 minutes of charging counted as negative driving.
    if not (energy and energy > 0):
        if true_wh_per_km is not None:
            rate, source = true_wh_per_km, "car"
        else:
            recent = session.scalars(
                select(Drive).where(Drive.vehicle_id == drive.vehicle_id,
                                    Drive.id != drive.id,
                                    Drive.distance_km >= 2.0,
                                    Drive.energy_used_kwh > 0)
                .order_by(Drive.start_time.desc()).limit(40)).all()
            rates = sorted(d.energy_used_kwh * 1000.0 / d.distance_km for d in recent
                           if not getattr(d, "energy_estimated", False))
            if not rates:
                raise HTTPException(
                    409, "No measured trips to take a rate from. Give "
                         "'true_wh_per_km'.")
            rate, source = rates[len(rates) // 2], "median of recent trips"
        if not (sync_mod.MIN_PLAUSIBLE_WH_PER_KM <= rate <= sync_mod.MAX_PLAUSIBLE_WH_PER_KM):
            raise HTTPException(
                409, f"{rate:.0f} Wh/km is outside the plausible "
                     f"{sync_mod.MIN_PLAUSIBLE_WH_PER_KM:.0f}-"
                     f"{sync_mod.MAX_PLAUSIBLE_WH_PER_KM:.0f} range.")
        energy, estimated = round(rate * (drive.distance_km or 0.0) / 1000.0, 2), True
    new_start = charge.end_time
    new_duration = round((drive.end_time - new_start).total_seconds() / 60.0, 1)
    plan = {
        "drive_id": drive.id,
        "charge_id": charge.id,
        "start_time": [drive.start_time.isoformat(timespec="minutes"),
                       new_start.isoformat(timespec="minutes")],
        "duration_min": [drive.duration_min, new_duration],
        "start_soc": [drive.start_soc, charge.end_soc],
        "start_location": [drive.start_location, charge.location or drive.start_location],
        "energy_kwh": [drive.energy_used_kwh, energy],
        "energy_source": source,
        "energy_estimated": estimated,
        "applied": apply,
    }
    if apply:
        drive.start_time = new_start
        drive.duration_min = new_duration
        if new_duration > 0:
            drive.avg_speed_kmh = round((drive.distance_km or 0.0) / (new_duration / 60.0), 1)
        if charge.end_soc:
            drive.start_soc = charge.end_soc
        if charge.location and not drive.start_location:
            drive.start_location = charge.location
        drive.energy_used_kwh = energy
        drive.energy_estimated = estimated
        drive.hand_repaired = True
        session.commit()
    return plan


@router.api_route("/repair-arrival-short", methods=["GET", "POST"])
def repair_arrival_short(
    drive_id: int = Query(...),
    true_distance_km: float = Query(..., allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Give a trip the last stretch the car drove after its final odometer
    report, from the car's own trip meter.

    2 November, #3305: the car's Current Drive read 7.0 km, the trip 6.68,
    because the signal went on the way into the car park: the shift to P
    arrived, the last odometer did not. Sync now marks such an end as
    unconfirmed and pays it back from the next trip's first reading; this
    does it from the car's figure, which is exact, and at once. The end
    odometer moves to start + ``true_distance_km``, and the energy grows at
    the trip's own rate (at least ARRIVAL_CRAWL_WH_PER_KM, the gate and the
    ramps). The staged copy moves too, so the next trip's departure is
    measured from the new end. Dry run by default.
    """
    drive = session.get(Drive, drive_id)
    if drive is None:
        raise HTTPException(404, "No such trip.")
    if drive.start_odo_km is None or drive.end_odo_km is None:
        raise HTTPException(409, f"Trip {drive_id} has no odometer readings.")
    new_end = round(drive.start_odo_km + true_distance_km, 3)
    ext = round(new_end - drive.end_odo_km, 3)
    if ext <= 0.05:
        raise HTTPException(
            409, f"Trip {drive_id} already reads {drive.distance_km} km against "
                 f"the car's {true_distance_km}: nothing to add.")
    if ext > sync_mod.SHADOW_TAIL_MAX_KM:
        raise HTTPException(
            409, f"That adds {ext} km, more than an arrival "
                 f"({sync_mod.SHADOW_TAIL_MAX_KM} km). Check the figure.")
    nxt = session.scalars(
        select(Drive).where(Drive.vehicle_id == drive.vehicle_id,
                            Drive.start_time > drive.start_time)
        .order_by(Drive.start_time).limit(1)).first()
    if nxt is not None and nxt.start_odo_km is not None and nxt.start_odo_km < new_end - 0.002:
        raise HTTPException(
            409, f"Trip {nxt.id} starts at {nxt.start_odo_km}, before the new "
                 f"end {new_end}. Use /api/repair-trip-boundary for the two.")
    rate = max(float(drive.wh_per_km or 0.0), sync_mod.ARRIVAL_CRAWL_WH_PER_KM)
    gained = round(ext * rate / 1000.0, 3)
    new_energy = (round(drive.energy_used_kwh + gained, 3)
                  if drive.energy_used_kwh and drive.energy_used_kwh > 0 else drive.energy_used_kwh)
    plan = {"drive_id": drive.id,
            "end_odo_km": [drive.end_odo_km, new_end],
            "distance_km": [drive.distance_km, round(true_distance_km, 1)],
            "energy_kwh": [drive.energy_used_kwh, new_energy],
            "added_km": ext, "added_kwh": gained, "applied": apply}
    if apply:
        drive.end_odo_km = new_end
        drive.distance_km = round(true_distance_km, 1)
        drive.energy_used_kwh = new_energy
        drive.recovered_km = round(float(drive.recovered_km or 0.0) + ext, 3)
        drive.recovered_kwh = round(float(drive.recovered_kwh or 0.0) + gained, 3)
        drive.recovered_via = "car"
        drive.recovered_at = sync_mod.now_local().isoformat(timespec="seconds")
        if drive.duration_min:
            drive.avg_speed_kmh = round(drive.distance_km / (drive.duration_min / 60.0), 1)
        drive.hand_repaired = True
        try:
            trips = _json_mod.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
        except ValueError:
            trips = []
        start_ts = float(drive.shadow_start_ts or 0.0)
        for t in trips:
            if start_ts and abs(float(t.get("start_ts") or 0.0) - start_ts) <= 2.0:
                t["end_odo_km"] = new_end
                t["distance_km"] = round(new_end - float(t.get("start_odo_km") or drive.start_odo_km), 3)
                if t.get("energy_kwh") is not None and float(t["energy_kwh"]) > 0:
                    t["energy_kwh"] = round(float(t["energy_kwh"]) + gained, 3)
                t["recovered_km"] = round(float(t.get("recovered_km") or 0.0) + ext, 3)
                t["recovered_via"] = "car"
                t.pop("end_odo_unconfirmed", None)
                plan["staged"] = True
        if plan.get("staged"):
            _put_trips(session, trips)
        session.commit()
    return plan


@router.api_route("/set-charger-network", methods=["GET", "POST"])
def set_charger_network(
    charge_id: int = Query(...),
    network: str = Query(..., max_length=16),
    remember: bool = Query(True),
    reprice_public: bool = Query(False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Say which network a charge's charger belongs to, and remember it for
    the place.

    The car reports only the plug type, and a CCS2 car at a Tesla
    Supercharger reports CCS like any other CCS charger (2 November, charge
    103 at QBM). ``network`` is Tesla, CCS, CHAdeMO, GB, or empty to clear.
    With ``remember`` (the default), later DC sessions at the same place that
    the car reports as CCS take this label. On AC, ``TDC`` marks a Tesla
    Destination Charger, remembered for the place's AC sessions the same way.
    ``reprice_public`` prices the
    session at the Public rate for its type, for one priced as Home or Office
    because it was within their radius. Dry run by default.
    """
    c = session.get(Charge, charge_id)
    if c is None:
        raise HTTPException(404, "No such charge.")
    kind = "DC" if c.charge_type == "DC" else "AC"
    allowed = ({"tesla": "Tesla", "ccs": "CCS", "chademo": "CHAdeMO", "gb": "GB", "": ""}
               if kind == "DC" else {"tdc": "TDC", "": ""})
    label = allowed.get(network.strip().lower())
    if label is None:
        raise HTTPException(
            422, "network must be Tesla, CCS, CHAdeMO, GB, or empty for a DC charge."
            if kind == "DC" else "network must be TDC or empty for an AC charge.")
    settings = get_settings()
    plan = {"charge_id": c.id, "location": c.location,
            "charger_network": [c.charger_network or "", label],
            "remembered_for": c.location if remember and c.location else None,
            "applied": apply}
    new_cost = None
    if reprice_public:
        rate = pricing_prefs.rate_for_source(session, settings, "public",
                                             c.charge_type == "DC", c.start_time)
        payable = pricing_prefs.payable_kwh(c.energy_added_kwh or 0.0, c.charge_type,
                                            settings, c.billed_kwh or 0.0,
                                            session=session)
        new_cost = round(payable * rate, 2)
        plan["price_source"] = [c.price_source, "public"]
        plan["cost"] = [c.cost, new_cost]
    if apply:
        c.charger_network = label
        if remember and c.location:
            pricing_prefs.remember_place_network(session, c.location, label, kind)
        if new_cost is not None:
            c.price_source, c.cost = "public", new_cost
        # A destination charger is free of charge.
        if _tdc_is_free(c):
            plan["cost"] = [plan.get("cost", [None])[0], 0.0]
            plan["is_free"] = True
        session.commit()
    return plan


@router.api_route("/reprice-dc-loss", methods=["GET", "POST"])
def reprice_dc_loss(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Price past DC sessions on what the charger delivered, not what reached
    the pack.

    A DC charger bills at the stall, and a few percent never reaches the
    battery (the QBM Supercharger, 2 November: 26.94 kWh billed, 24.56 into
    the pack). Sessions without a receipt were priced on the pack figure.
    This re-prices each paid DC session without a receipt at its own rate
    (cost over the kWh it was priced on, so a hand-set rate stays) on the
    pack figure plus the loss measured from DC receipts. Dry run by default.
    """
    loss = pricing_prefs.dc_loss_pct(session)
    if loss <= 0:
        raise HTTPException(
            409, "No DC loss measured yet. Enter the billed kWh from one DC "
                 "receipt (✎ on the charge) first.")
    settings = get_settings()
    rows = session.scalars(
        select(Charge).where(Charge.charge_type == "DC").order_by(Charge.start_time)).all()
    plan, total = [], 0.0
    for c in rows:
        if c.is_free or (c.billed_kwh or 0) > 0 or not c.cost or not c.energy_added_kwh:
            continue
        old_payable = float(c.payable_kwh or 0.0) or float(c.energy_added_kwh)
        new_payable = pricing_prefs.payable_kwh(c.energy_added_kwh, "DC", settings,
                                                session=session)
        if abs(new_payable - old_payable) < 0.005:
            continue
        rate = float(c.cost) / old_payable
        new_cost = round(rate * new_payable, 2)
        total += new_cost - float(c.cost)
        plan.append({"charge_id": c.id, "start": c.start_time.isoformat(timespec="minutes"),
                     "location": c.location, "rate": round(rate, 3),
                     "kwh_priced": [round(old_payable, 3), round(new_payable, 3)],
                     "cost": [c.cost, new_cost]})
        if apply:
            c.payable_kwh = round(new_payable, 3)
            c.cost = new_cost
    if apply:
        session.commit()
    return {"dc_loss_pct": loss, "sessions": len(plan), "added_cost": round(total, 2),
            "applied": apply, "charges": plan}


@router.api_route("/repair-charge-types", methods=["GET", "POST"])
def repair_charge_types(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Re-file as DC the sessions saved as AC that this car cannot have
    charged on AC.

    The streamed charge state never says AC or DC (it reads Charging,
    Starting, Complete), and the code that looked for DC in it never matched,
    so every streamed session was filed AC: a 34.4 kWh stop that averaged
    32 kW showed as AC, was priced at the AC rate and had the AC charger loss
    added on top. New sessions are now told apart by their power (see
    sync.AC_MAX_KW); this puts the sessions already saved right.

    A session qualifies when it averaged more than AC_MAX_KW over at least
    five minutes, or peaked above AC_MAX_PEAK_KW. The type changes; the cost is
    re-priced at the DC rate of the session's own price source and without the
    AC loss, unless the session is free, has a receipt's kWh, or carries a
    hand-set rate (those keep their cost). Dry run by default.
    """
    settings = get_settings()
    rows = session.scalars(
        select(Charge).where(Charge.charge_type != "DC").order_by(Charge.start_time)
    ).all()
    plan = []
    for c in rows:
        minutes = float(c.duration_min or 0.0)
        kwh = float(c.energy_added_kwh or 0.0)
        avg = kwh / (minutes / 60.0) if minutes >= sync_mod.AC_CLASSIFY_MIN_MIN else 0.0
        peak = float(c.max_power_kw or 0.0)
        if not (avg > sync_mod.AC_MAX_KW or peak > sync_mod.AC_MAX_PEAK_KW):
            continue
        keep_cost = bool(c.is_free) or (c.price_source or "") == "custom"
        new_payable = pricing_prefs.payable_kwh(kwh, "DC", settings, c.billed_kwh or 0.0,
                                                session=session)
        new_cost = c.cost
        if not keep_cost:
            source = (c.price_source or "") or pricing_prefs.get_default_source(session)
            rate = pricing_prefs.rate_for_source(session, settings, source, True, c.start_time)
            new_cost = round(new_payable * rate, 2)
        plan.append((c, new_payable, new_cost, keep_cost, {
            "id": c.id, "start": c.start_time.isoformat(timespec="minutes"),
            "location": c.location, "kwh": round(kwh, 2), "minutes": round(minutes),
            "avg_kw": round(avg, 1), "peak_kw": round(peak, 1),
            "type": [c.charge_type, "DC"],
            "cost": [c.cost, new_cost],
            "payable_kwh": [c.payable_kwh, round(new_payable, 3)],
            "cost_kept": keep_cost,
        }))
    if apply:
        for c, new_payable, new_cost, keep_cost, _ in plan:
            c.charge_type = "DC"
            if not keep_cost:
                c.payable_kwh = round(new_payable, 3)
                c.cost = new_cost
        if plan:
            session.commit()
    return {"changed" if apply else "would_change": len(plan),
            "limits": {"avg_kw": sync_mod.AC_MAX_KW, "peak_kw": sync_mod.AC_MAX_PEAK_KW},
            "charges": [p[4] for p in plan],
            **({} if apply else {"how": "Add &apply=true to this URL to apply them."})}


# GET as well as POST: these are hand-run repair tools, and the person
# running them is on a phone where the only way to issue a request is the
# address bar — which sends GET. POST-only made them look like they had
# run while returning 405 and changing nothing. Mutating on GET is
# normally wrong; here nothing writes without an explicit apply=true that
# no prefetcher will ever guess, and the app is passcode-gated.
@router.api_route("/backfill-place-names", methods=["GET", "POST"])
def backfill_place_names(
    limit: int = Query(40, ge=1, le=200),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Name the stops whose geocode failed and left raw coordinates behind.

    _place_and_area falls back to the coordinate string when both geocoders
    miss, which keeps the trip logged and the spot searchable in a maps app —
    the right call at the time. What was wrong was that the fallback got
    CACHED, so a single Nominatim timeout named that spot after its latitude
    forever, including every later visit within GPS drift of it.

    That is fixed at the source, but rows already written keep what they were
    given. They are recognisable without guessing: the label is exactly the
    coordinate string it was derived from, which no successful geocode ever
    returns. A geofence added since (Home, Office) resolves them for free.

    Rate-limited by the geocoder itself, so this works in batches — ``limit``
    caps how many distinct coordinates are looked up per call. Re-run until it
    reports nothing left. Dry run by default.
    """
    vehicle = _first_vehicle(session)
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id)
        .order_by(Drive.start_time.desc())
    ).all()

    # One lookup per distinct coordinate, however many rows share it — the
    # commonest case here is exactly that, one unnamed stop appearing as an
    # arrival and then the next trip's departure.
    wanted: list[str] = []
    for d in drives:
        for label, coords in ((d.start_location, d.start_coords),
                              (d.end_location, d.end_coords)):
            if coords and label and label.strip() == coords.strip():
                if coords not in wanted:
                    wanted.append(coords)
    resolved: dict[str, tuple[str, str]] = {}
    for coords in wanted[:limit]:
        label, area = _place_and_area(coords, session)
        if label.strip() != coords.strip():
            resolved[coords] = (label, area)

    changed: list[dict[str, Any]] = []
    for d in drives:
        for end in ("start", "end"):
            coords = getattr(d, f"{end}_coords")
            label = getattr(d, f"{end}_location")
            if not (coords and label and label.strip() == coords.strip()):
                continue
            got = resolved.get(coords)
            if not got:
                continue
            changed.append({"drive_id": d.id, "end": end, "coords": coords,
                            "location": [label, got[0]]})
            if apply:
                setattr(d, f"{end}_location", got[0])
                setattr(d, f"{end}_area", got[1])
    if apply and changed:
        session.commit()
    return {
        "unnamed_coords": len(wanted),
        "looked_up": len(wanted[:limit]),
        "resolved": len(resolved),
        # A geocoder that misses twice will miss again; these are not errors so
        # much as places OpenStreetMap has nothing for. A geofence names them.
        "still_unnamed": len(wanted[:limit]) - len(resolved),
        "remaining": max(len(wanted) - limit, 0),
        "applied": apply,
        "changes": changed[:100],
        "note": ("Nothing to name — every stop has a place." if not wanted else
                 ("Dry run. Add &apply=true to write these." if not apply else None)),
    }


@router.api_route("/backfill-start-locations", methods=["GET", "POST"])
def backfill_start_locations(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Repair trips whose recorded origin is where the network came back.

    Until 10e8423, a departure recovered after a blackout pulled its odometer
    back to the last parked reading but left its coordinates wherever the
    first poll caught the car — so the row named a place it had already
    driven away from (measured live: 725 m onto a highway).

    Those rows are repairable because the odometer says so. A trip with
    ``start_recovered_km > 0`` whose ``start_odo_km`` equals the previous
    trip's ``end_odo_km`` began exactly where that trip ended, and that
    previous trip's end location is on record. Trips whose coordinates
    already agree are left alone.

    Defaults to a dry run: returns what it would change and changes nothing.
    Pass ``apply=true`` to write.
    """
    vehicle = _first_vehicle(session)
    if vehicle is None:
        return {"available": False, "reason": "no vehicle linked"}
    drives = session.scalars(
        select(Drive).where(Drive.vehicle_id == vehicle.id).order_by(Drive.start_time)
    ).all()

    changes: list[dict[str, Any]] = []
    for prev_d, d in zip(drives, drives[1:]):
        if not (d.start_recovered_km and d.start_recovered_km > 0):
            continue
        if d.start_odo_km is None or prev_d.end_odo_km is None:
            continue
        # Same odometer reading at both ends of the handover is what proves
        # the two trips are contiguous. Tolerance because these are floats
        # written through a round(), not because the values are approximate.
        if abs(d.start_odo_km - prev_d.end_odo_km) > 0.002:
            continue
        if not prev_d.end_coords or prev_d.end_coords == d.start_coords:
            continue
        changes.append({
            "drive_id": d.id,
            "start_time": d.start_time.isoformat(timespec="minutes"),
            "recovered_km": d.start_recovered_km,
            "from": {"coords": d.start_coords, "place": d.start_location},
            "to": {"coords": prev_d.end_coords, "place": prev_d.end_location},
        })
        if apply:
            d.start_coords = prev_d.end_coords
            d.start_location = prev_d.end_location
            d.start_area = prev_d.end_area
    if apply and changes:
        session.commit()
    return {
        "available": True,
        "applied": apply,
        "trips_scanned": len(drives),
        "would_change" if not apply else "changed": len(changes),
        "changes": changes[-50:],
        "note": (
            "The previous trip's own end may itself be short by whatever its "
            "arrival lost to a blackout, so this moves each origin to the best "
            "record there is rather than to a certainty. It is the same "
            "parking spot either way, which is what the route grouping keys on."
        ),
    }


# /api/sentry-check lived here, and telemetry retired it.
#
# The question it existed to answer: does a Sentry TRIGGER show anywhere in
# the Fleet API? vehicle_data publishes no accelerometer, no tilt and no alarm
# state, and its sentry_mode is a bare on/off boolean — so "armed" was
# knowable and "just went off" was not. The endpoint looked for the trigger
# indirectly, correlating transitions in dashcam_state (a clip being written)
# and center_display_state (the screen waking) against confirmed physical
# openings, and deliberately drew no conclusion either way. Both fields have
# since gone the way of the endpoint.
#
# It never had to. SentryMode on the stream is a state machine, not a switch:
# Off, Idle, Armed, Aware, Panic, Quiet. Aware means the car noticed
# something and Panic means the alarm sounded — the exact fact the two proxies
# were being asked to imply, reported outright, at ten seconds. _sentry_alert
# acts on both as they arrive, which is something the correlation could never
# have supported: a proxy good enough to study is not a proxy good enough to
# wake someone at night.
#
# Removed rather than left in place. Its input was BatteryReading.dashcam_state,
# which only the polling path wrote and which no telemetry field can supply —
# there is no dashcam field anywhere in Tesla's 494. As polling winds down it
# would have reported "reported": false and found nothing, which reads as a
# broken feature rather than a finished investigation.
#
# dashcam_state and center_display_state went with it: they existed for this
# and nothing else, and database.py drops both columns. The streamed
# CenterDisplay enum is still carried on the snapshot as display_state_raw —
# see sync.py for why the car's own word is worth keeping where Tesla's polled
# integer code was not.


@router.get("/summary")
def summary(
    days: int = Query(90, ge=1, le=730),
    since_charge: bool = Query(False),
    current_drive: bool = Query(False),
    trips_limit: int | None = Query(None, ge=1, le=500),
    session: Session = Depends(get_session),
):
    """The single endpoint the dashboard consumes: full analysis + recommendations.

    With ``since_charge`` the window starts when the most recent charging
    session ended. With ``current_drive`` it covers the drive in progress
    (plus a live-trip readout) or, if the car is parked, the last drive.
    ``trips_limit`` raises how many trips ``driving.recent_trips`` lists
    (5 by default for any window, including since_charge) — the "Show
    more" button reissues this same request with a bigger number rather
    than a separate paginated endpoint.
    """
    import json as _json

    from .. import sync as sync_mod

    # Where the time goes, reported with the answer. The dashboard got slower
    # on the day telemetry took over the drive history, and nothing added
    # that day runs on this request's path — promotion and settle are only
    # reached from /api/sync and the telemetry endpoints. Rather than reason
    # about it from the code a third time, this says which phase is slow and
    # how much there is to be slow about.
    _t0 = time.monotonic()
    _marks: list[tuple[str, float]] = []

    def _mark(name: str) -> None:
        _marks.append((name, round((time.monotonic() - _t0) * 1000.0, 1)))

    # vampire_drain needs three things that describe the CAR rather than the
    # window on screen: every drive and charge, every battery reading, and the
    # per-place parked draws. This endpoint calls it up to three times — for
    # the since-charge figure, for the displayed window, and for the window
    # before it — and each call was re-running all three queries. That is
    # ~3,000 rows fetched and hydrated two or three times over to produce
    # byte-identical answers, and it was most of the dashboard's load time.
    # Load each once; the mark fires only on the load, so a second reader
    # costs nothing and shows up as nothing.
    _hist_cache: dict[str, object] = {}

    def _hist(key: str, fn, *args):
        if key not in _hist_cache:
            _hist_cache[key] = fn(*args)
            _mark(key)
        return _hist_cache[key]

    # One trivial round trip, timed on its own. Every phase above measured
    # hundreds of milliseconds while returning a handful of rows, and the
    # curve fit over twenty charges took 0.2 ms — so the cost is not in this
    # app's arithmetic, it is in talking to the database. This says what a
    # single exchange with it costs, which is the difference between "the
    # queries are badly written" and "each one is a slow trip over a wire".
    _ping0 = time.monotonic()
    session.execute(sa_text("SELECT 1")).scalar()
    _marks.append(("ping_ms", round((time.monotonic() - _ping0) * 1000.0, 1)))

    # Close and record anything the stream finished but could not announce.
    #
    # The ingest promotes a trip the moment it closes, which covers every
    # journey that ends in coverage. It cannot cover the one that ends with
    # the car going to sleep: the shadow stays open, no further records
    # arrive, and nothing runs. That was the cron's job, and at thirty minutes
    # — let alone four hours — it is why a finished trip can be missing from
    # the page that exists to show it.
    #
    # So the dashboard settles its own. Reading is the moment someone wants
    # the answer, and this needs no network: it reads state this process
    # wrote and writes a row the ingest would have written had the car still
    # been talking.
    #
    # Swallowed entirely. A settle that fails costs one late trip; a summary
    # that raises costs the whole page.
    _GEO_UNTIL.at = time.monotonic() + SUMMARY_GEO_SEC
    try:
        # Settle first, then promote REGARDLESS of whether this call is what
        # closed anything.
        #
        # Promoting only when this call did the settling made whichever
        # request settled a trip the only one allowed to promote it — and
        # /api/telemetry/compare settles without promoting, so running the
        # diagnostic consumed the settle the dashboard needed and left the
        # journey staged and invisible until the next /api/sync tick. Looking
        # for a missing trip could therefore delay it, which is the worst
        # property a diagnostic can have.
        #
        # Full depth (PROMOTE_MAX_DAYS) when it runs: this is one of the two
        # places the full reconciliation belongs, since a dashboard load
        # should be able to trust what it is about to read.
        _settle_shadows(session)
        # Only when due (see _promotion_sweep_due): a trip _settle_shadows
        # just closed moved the trips stamp, so it is promoted on this very
        # load, which is what this block exists to guarantee.
        if _promotion_sweep_due(session) or _LIVE_DONE:
            _repair_after_new_trips(
                session,
                _promote_shadow_trips(session, apply=True,
                                      max_add=PROMOTE_AUTO_MAX_ADD))
            _record_promote_result(session, "summary", None)
            _mark_swept(session)
        # The latest trip's end, from where the car now stands (it has no
        # next trip yet); at most every 10 minutes, on a dashboard load.
        global _TRIP_ENDS_AT
        if time.time() - _TRIP_ENDS_AT > 600:
            _TRIP_ENDS_AT = time.time()
            repair_trip_ends(session)
    except Exception as exc:  # noqa: BLE001
        # Rolled back rather than only swallowed: on Postgres the failed
        # statement aborts the transaction, and every query the rest of this
        # summary makes would fail behind it. The unique constraint on drives
        # can raise here when a dashboard load races the ingest.
        session.rollback()
        _record_promote_result(session, "summary", exc)
    finally:
        _GEO_UNTIL.at = None
    _mark("settle")

    settings = get_settings()
    vehicle = _first_vehicle(session)
    _mark("vehicle")
    # Usable pack capacity (override > measured EMA > variant spec > default),
    # used everywhere below that turns kWh into % or range delta into kWh.
    capacity_kwh, capacity_source = _usable_capacity(session, vehicle, settings)
    _mark("capacity")
    # The cron's own last determination of what the car was doing (including
    # "found it asleep") — written every /api/sync tick, read here purely
    # from the database. This is what lets the dashboard show a near-live
    # status on page load without itself ever pinging Tesla: the background
    # cron already did, and left the answer sitting in the database.
    last_status_raw = state.get(session, state.scoped(state.LAST_STATUS_KEY, vehicle.vin))
    last_status = _json.loads(last_status_raw) if last_status_raw else None
    # Computed fresh on every request from the server's own clock (not the
    # browser's), so a stale/wrong client clock can't mask or fake this.
    if last_status is not None:
        age_min = (datetime.now().timestamp() - (last_status.get("ts") or 0)) / 60.0
        # Judged against how often this source actually speaks, not a constant.
        # CRON_STALE_MIN is the floor, so a fast source cannot make the card
        # twitchy; the multiple is what lets a slow one be quiet in peace.
        source = last_status.get("source") or "polled"
        observed = (last_status.get("cadence") or {}).get(source)
        allow_min = max(CRON_STALE_MIN,
                        float(observed) / 60.0 * CRON_STALE_FACTOR) if observed \
            else CRON_STALE_MIN
        last_status["stale"] = age_min > allow_min
        last_status["stale_after_min"] = round(allow_min, 1)
    since = None
    window_label = None
    live = None
    if current_drive:
        # The stream, and only the stream. It has the journey in flight to
        # the second, where the polled pair that used to stand behind it was
        # only ever as fresh as the last tick — at thirty minutes a live
        # readout half an hour old, and at a watchdog cadence no readout at
        # all. A fallback that can only be reached when the stream is down,
        # and can then only show a stale trip as though it were live, is
        # worse than the panel simply not appearing.
        open_trip, snap = _live_from_stream(session, vehicle.vin)
        if open_trip and snap:
            live = sync_mod.live_trip(open_trip, snap, capacity_kwh, settings.drive_min_km)
            live["eta"] = _live_eta(session, snap, live, capacity_kwh)
            # Shown like Live's (calibrated to the car's card); the ETA above
            # works from the measured figure, which is what the pack spends.
            if _WHKM_CAL.get("factor") and live.get("wh_per_km") is not None:
                live["wh_per_km_measured"] = live["wh_per_km"]
                live["wh_per_km"] = _whkm_calibrated(live["wh_per_km"])
            since = datetime.fromtimestamp(open_trip["ts"], sync_mod.MYT).replace(tzinfo=None)
            window_label = "current drive"
        else:
            last_start = session.scalar(
                select(func.max(Drive.start_time)).where(Drive.vehicle_id == vehicle.id)
            )
            if last_start is not None:
                since = last_start
                window_label = "last drive"
    # Fetched unconditionally (not just for since_charge) so the dashboard can
    # always pin a "last charge" row atop the Recent Charges list — the
    # charge itself is otherwise invisible in the since-charge view (it ended
    # right at the window's start, so it's excluded from every list below by
    # definition), which reads as "my charge went missing" rather than "this
    # window starts after it"; showing it in every window keeps the format
    # (and the at-a-glance context) consistent regardless of which is picked.
    # Same field shape as charging_analysis.recent_charges' rows (id/rate_per_kwh/
    # is_free included) so the frontend can render and dedupe both with one
    # template instead of two.
    last_charge_summary = None
    last_charge = session.scalar(
        select(Charge).where(Charge.vehicle_id == vehicle.id)
        .order_by(Charge.end_time.desc())
        .limit(1)
    )
    if last_charge is not None:
        # kWh used since this charge ended — independent of whatever window
        # is currently selected, matching the rest of last_charge_summary.
        # Includes vampire drain in any parked gap since (see
        # vampire_drain()) — no charges list needed for that call, since by
        # definition nothing has charged since last_charge (it's the most
        # recent one on record).
        drives_since = session.scalars(
            select(Drive).where(Drive.vehicle_id == vehicle.id, Drive.start_time >= last_charge.end_time)
            .order_by(Drive.start_time)
        ).all()
        vampire_since = driving_analysis.vampire_drain(
            drives_since, [], capacity_kwh, anchor=(last_charge.end_time, last_charge.end_soc),
            rate_history=_hist("full_history", _full_history, session, vehicle.id),
            place_rates=_hist("place_rates", _place_parked_rates, session),
            readings=_hist("parked_readings", _parked_readings, session, vehicle.id),
            frozen=_hist("frozen_rates", _frozen_rates, session))
        _mark("since_vampire")
        used_since_last_charge_kwh = (
            sum(d.energy_used_kwh for d in drives_since) + vampire_since["kwh"]
        )
        last_charge_summary = {
            "id": last_charge.id,
            "start_time": last_charge.start_time.isoformat(timespec="minutes"),
            "end_time": last_charge.end_time.isoformat(timespec="minutes"),
            "energy_added_kwh": last_charge.energy_added_kwh,
            "start_soc": last_charge.start_soc,
            "end_soc": last_charge.end_soc,
            "cost": last_charge.cost,
            "charge_type": last_charge.charge_type,
            "location": last_charge.location,
            # Same string here (this summary doesn't infer a name from
            # nearby trips the way recent_charges does), but the pinned row
            # shares chargeRowHtml with that list, so it needs the field.
            "location_raw": last_charge.location,
            "payable_kwh": round(last_charge.payable_kwh or 0.0, 3) or None,
            "rate_per_kwh": (
                round(last_charge.cost / (last_charge.payable_kwh or last_charge.energy_added_kwh), 3)
                if last_charge.energy_added_kwh else None
            ),
            "is_free": bool(last_charge.is_free),
            "used_since_kwh": round(used_since_last_charge_kwh, 2),
            "source": last_charge.price_source or None,
            # Same diagnostic-only fields recent_charges carries (see
            # charging_analysis.analyze) — this row shares chargeRowHtml and
            # its diagnostics button with that list, so it needs them too.
            "duration_min": round(last_charge.duration_min, 1) if last_charge.duration_min else None,
            "max_power_kw": round(last_charge.max_power_kw, 1) if last_charge.max_power_kw else None,
            "outside_temp_c": last_charge.outside_temp_c,
            "billed_kwh": round(last_charge.billed_kwh, 2) if last_charge.billed_kwh else None,
            "energy_source": last_charge.energy_source or None,
            "charger_network": getattr(last_charge, "charger_network", "") or None,
            "charger_profile": getattr(last_charge, "charger_profile", "") or None,
            "ingest_source": last_charge.source or None,
            "polled_kwh": (
                round(last_charge.polled_kwh, 2) if last_charge.polled_kwh is not None else None
            ),
            "implied_capacity_kwh": (
                round(last_charge.implied_capacity_kwh, 1)
                if last_charge.implied_capacity_kwh is not None else None
            ),
            "capacity_samples": last_charge.capacity_samples,
            # What was actually IN the pack when this charge finished (end SoC
            # × usable capacity) — the real "fuel in the tank" figure, unlike
            # energy_added_kwh which is just what this one session topped up
            # and says nothing about what was already there if it didn't
            # start from empty. The since-charge Battery Used % anchors to
            # this instead.
            "battery_kwh_at_end": round((last_charge.end_soc or 0.0) / 100.0 * capacity_kwh, 2),
        }
        if since_charge:
            since = last_charge.end_time
            window_label = "since last charge"
    drives, charges = _window(session, vehicle.id, days, since=since)
    _mark("window")
    _marks.append(("rows_drives", len(drives)))
    _marks.append(("rows_charges", len(charges)))

    # Anchor the vampire-drain gap search at this charge's own end when the
    # window starts there — otherwise the parked stretch before the window's
    # first drive (often the single longest charge-free gap of all) is
    # invisible to vampire_drain() (see its docstring).
    vampire_anchor = (
        (last_charge.end_time, last_charge.end_soc)
        if since_charge and last_charge is not None else None
    )
    # Price every trip against the charge-layer history that actually
    # supplied its energy (see driving_analysis.layered_trip_costs), not a
    # flat "whatever the latest charge cost" assumption — the flat/ToU
    # tariff below only prices vampire drain and any trip the charge-layer
    # stack can't reach.
    price_fn = tariff.price_fn_from_settings(settings)
    energy_left: list = []
    trip_costs = _trip_cost_map(session, vehicle.id, energy_left)
    _mark("trip_costs")
    driving = driving_analysis.analyze(
        drives, settings.rated_wh_per_km, capacity_kwh, price_fn,
        charges=charges, vampire_anchor=vampire_anchor,
        trip_costs=trip_costs,
        # Every window (including since-charge) caps recent_trips at 5 by
        # default — a since-charge cycle can still run past 5 drives, and
        # the "Show more" button (trips_limit) is how a caller sees the
        # rest, same as any other window, rather than an uncapped window
        # dumping the whole cycle into one long list.
        recent_trips_limit=trips_limit or 5,
        vampire_rate_history=_hist("full_history", _full_history, session, vehicle.id),
        vampire_place_rates=_hist("place_rates", _place_parked_rates, session),
        vampire_readings=_hist("parked_readings", _parked_readings, session, vehicle.id),
        vampire_frozen=_hist("frozen_rates", _frozen_rates, session),
        mode_cuts=_classify_cuts(session, vehicle.id),
        efficiency_peers=_efficiency_peers(
            _hist("full_history", _full_history, session, vehicle.id)[0]),
        home_country=_home_country(session, vehicle.id))
    _mark("driving")
    _whkm_calibration_refresh(session)
    if _WHKM_CAL.get("factor"):
        for row in (driving.get("recent_trips") or []) if isinstance(driving, dict) else []:
            if row.get("wh_per_km") is not None and not row.get("wh_per_km_measured"):
                row["wh_per_km_measured"] = row["wh_per_km"]
                row["wh_per_km"] = _whkm_calibrated(row["wh_per_km"])
                row["wh_per_km_calibration"] = _WHKM_CAL["factor"]
    # A since-charge window's own `charges` list is always empty by
    # definition (it starts right where last_charge ends, so no charge can
    # have happened "since" yet) — without this, Energy Charged/AC-DC
    # Energy/Charging Cost (and Driving Cost, nested under the same
    # chg.available gate in the frontend) would all vanish for every
    # since-charge view. Fall back to the one charge that's actually fueling
    # this window's driving, so those KPIs read "what did my last charge
    # cost, and what's it powering" instead of going blank.
    charging = (
        charging_analysis.analyze([last_charge], drives)
        if since_charge and not charges and last_charge is not None
        else charging_analysis.analyze(charges, drives)
    )
    efficiency = efficiency_analysis.analyze(drives, settings.rated_wh_per_km)

    # This week vs last week (rolling 7-day windows anchored at now), regardless
    # of the display window — a steady, comparable pulse of usage.
    now = sync_mod.now_local()   # MYT wall-clock, to match stored start_time
    _mark("analysis_start")
    wk_drives = [d for d in drives if d.start_time >= now - timedelta(days=7)] \
        if since is None and days >= 14 else None
    week_compare = None
    if wk_drives is not None:
        last_wk = [d for d in drives
                   if now - timedelta(days=14) <= d.start_time < now - timedelta(days=7)]
        if wk_drives and last_wk:
            def _wk(ds):
                dist = sum(d.distance_km for d in ds)
                energy = sum(d.energy_used_kwh for d in ds)
                return {
                    "drives": len(ds),
                    "distance_km": round(dist, 1),
                    "energy_kwh": round(energy, 1),
                    "wh_per_km": round(energy * 1000.0 / dist) if dist and energy > 0 else None,
                }
            week_compare = {"this": _wk(wk_drives), "last": _wk(last_wk)}

    # Data-driven narrative: this window vs the equal-length one immediately
    # before it. Same gating as week_compare — only meaningful for a plain
    # days-based window (not "since last charge"/"current drive", which have
    # no natural "period before" to compare against).
    narrative_lines = None
    prev_driving = prev_efficiency = None  # also feeds the assessment trend below
    if since is None and days >= 14:
        cur_since = now - timedelta(days=days)
        prev_since = cur_since - timedelta(days=days)
        prev_drives, prev_charges = _window(session, vehicle.id, days, since=prev_since, until=cur_since)
        prev_driving = driving_analysis.analyze(
            prev_drives, settings.rated_wh_per_km, capacity_kwh, price_fn,
            charges=prev_charges, trip_costs=trip_costs,
            vampire_rate_history=_hist("full_history", _full_history, session, vehicle.id),
            vampire_place_rates=_hist("place_rates", _place_parked_rates, session),
            vampire_readings=_hist("parked_readings", _parked_readings, session, vehicle.id),
            vampire_frozen=_hist("frozen_rates", _frozen_rates, session))
        prev_charging = charging_analysis.analyze(prev_charges, prev_drives)
        prev_efficiency = efficiency_analysis.analyze(prev_drives, settings.rated_wh_per_km)
        narrative_lines = narrative_engine.build(
            {"driving": driving, "charging": charging, "efficiency": efficiency},
            {"driving": prev_driving, "charging": prev_charging, "efficiency": prev_efficiency},
            settings.currency,
        )

    # Battery Balance: how much charge is actually left in the pack right now
    # (the latest logged SoC reading) — the "fuel gauge", not a derived delta.
    current_soc = _current_soc(session, vehicle)
    # Battery Used: % of the full (degradation-adjusted) pack, same basis as
    # every other %-of-battery figure in the app (km/1% Battery's
    # soc_used_pct, each trip's own soc_used_pct) so they're all directly
    # comparable and summable. Still only shown for the since-charge window —
    # any other window (7/30/90 days, ...) can span several charge/discharge
    # cycles with cumulative use exceeding one pack, so only the raw kWh is
    # shown there.
    full_charge_kwh = capacity_kwh
    charged_kwh = charging.get("total_energy_kwh") or 0.0
    # For "since charge" specifically we have real ground truth for the total
    # drop — the charge's own end SoC minus the latest reading — so anchor to
    # that instead of driving_analysis.analyze()'s bottom-up per-trip
    # estimate. Each trip there takes max(measured kWh, integer SoC drop) to
    # rescue a trip with a range-reading gap from being undercounted (see
    # driving.py's _trip_kwh()) — but always taking the larger is a
    # one-directional bias that, summed across several trips, visibly drifts
    # the total past what the pack's own SoC already reports directly (e.g.
    # "89% left, 11.7% used" not summing to 100%). Only applied when there's
    # at least one drive in the window (driving.available) — vampire_kwh
    # below needs a real vampire_drain() result to split against, and with
    # zero drives there isn't one.
    ground_truth_used_kwh = (
        max((last_charge.end_soc - current_soc) / 100.0 * capacity_kwh, 0.0)
        if (since_charge and last_charge is not None and current_soc is not None
            and capacity_kwh > 0 and driving.get("available"))
        else None
    )
    used_kwh = (
        ground_truth_used_kwh if ground_truth_used_kwh is not None
        else ((driving.get("total_energy_used_kwh") or 0.0) if driving.get("available") else 0.0)
    )
    used_pct = None
    if since_charge and capacity_kwh > 0:
        used_pct = round(used_kwh / capacity_kwh * 100.0, 1)
    # Same window's used_kwh split into trip vs. vampire (standby drain
    # between drives — see driving_analysis.vampire_drain()); the two always
    # sum to used_kwh exactly. When used_kwh is the ground-truth SoC delta
    # above (not analyze()'s own bottom-up total), trip is re-derived by
    # subtraction from THAT total instead of taken directly from analyze() —
    # same "round the total once, derive the split by subtraction" principle
    # analyze() itself uses, just anchored to the more accurate total.
    vd = (driving.get("vampire_drain") or {}) if driving.get("available") else {}
    vampire_kwh = vd.get("kwh", 0.0)
    vampire_hours = vd.get("hours", 0.0)
    vampire_gaps = vd.get("gaps", 0)
    # The park since the last drive. vampire_drain only measures gaps that a
    # later drive closes, but the ground-truth total runs to the current SoC,
    # so without this whatever the car drew parked since its last trip (hours
    # of Sentry, say) landed in "trip" by subtraction. Skipped while a drive is
    # in progress: the fall since the last trip is then driving, not standing.
    tail = (_park_since_last_drive(session, vehicle, drives, current_soc)
            if ground_truth_used_kwh is not None and live is None else None)
    if tail is not None:
        last_drive, now_soc = tail[3], tail[1]
        tail_kwh = driving_analysis._gap_energy_kwh(
            last_drive, SimpleNamespace(start_time=tail[0], start_energy_kwh=tail[2]))
        vampire_kwh += (max(tail_kwh, 0.0) if tail_kwh is not None else
                        max(float(last_drive.end_soc) - now_soc, 0.0) / 100.0 * capacity_kwh)
        tail_h = (tail[0] - last_drive.end_time).total_seconds() / 3600.0
        if tail_h >= driving_analysis.VAMPIRE_MIN_GAP_HOURS:
            vampire_hours = round(vampire_hours + tail_h, 1)
            vampire_gaps += 1
    # Every trip streamed: build the total from measured parts instead — each
    # trip's own energy plus each park's own SoC fall, anchored at the charge
    # and closed at now — exactly as the driving matrix sums it. The SoC delta
    # above hangs on a single "now" reading that Soc streams only once a
    # minute and can read high after a rest: measured against the car on 29
    # September, it put Battery Used at 55.1% and idle at 4.8% where the car's
    # own Park tab said 5.4% and the matrix 5.5%. Polled trips keep the SoC
    # delta, because their per-trip energy carries the upward bias that the
    # delta exists to correct (see driving_analysis._trip_kwh).
    if (ground_truth_used_kwh is not None and drives
            and all((getattr(d, "source", "") or "") == "telemetry" for d in drives)):
        share = driving_analysis.parked_share(
            list(drives), list(charges), capacity_kwh,
            _hist("parked_readings", _parked_readings, session, vehicle.id),
            anchor=(last_charge.end_time, last_charge.end_soc),
            tail=tail[:3] if tail else None)
        park_kwh = share["total"]["kwh"] or 0.0
        # Plus what each trip spent standing in P at its end — outside its
        # kWh (which stops at P, as the car's Current Drive does) and outside
        # the park after it, but battery all the same.
        drive_kwh = sum(float(d.energy_used_kwh or 0.0)
                        + float(getattr(d, "p_wait_kwh", None) or 0.0) for d in drives)
        used_kwh = max(drive_kwh + park_kwh, 0.0)
        used_pct = round(used_kwh / capacity_kwh * 100.0, 1)
        vampire_kwh = park_kwh
    if ground_truth_used_kwh is not None:
        # Cap the idle share at the (rounded) total before deriving trip by
        # subtraction: SoC can rebound a little while parked (BMS re-reading
        # a rested pack), letting measured vampire exceed the window's total
        # drop — without the cap, trip clamps to 0 and the displayed
        # "X (trip + idle)" breakdown sums to more than X.
        used_rounded = round(used_kwh, 1)
        vampire_kwh = min(round(vampire_kwh, 2), used_rounded)
        trip_kwh = max(round(used_rounded - vampire_kwh, 1), 0.0)
    else:
        trip_kwh = (
            round(driving.get("trip_energy_used_kwh") or 0.0, 1)
            if driving.get("available") else 0.0
        )
    # Driving Cost (drv.total_cost/cost_per_km) is still driving_analysis.
    # analyze()'s own bottom-up total_energy_used_kwh, which can disagree
    # with the ground-truth Battery Used above by the same one-directional
    # bias described there (e.g. a Driving Cost RM/km that implies more
    # energy was used than the last charge even added). The per-trip figures
    # in Recent Trips already use the true charge-layer rate for each trip
    # (see driving_analysis.layered_trip_costs, cascading to an older charge
    # if this one's kWh was exceeded), but for this since-charge *aggregate*
    # specifically — where every trip in the window is by definition powered
    # from this one charge onward — re-anchor to the ground-truth total at
    # this charge's own rate, so Battery Used, Driving Cost and Charging
    # Cost all reconcile exactly rather than drifting apart by that bias.
    if (ground_truth_used_kwh is not None and driving.get("total_distance_km")
            and last_charge.energy_added_kwh):
        rate = last_charge.cost / last_charge.energy_added_kwh
        driving["total_cost"] = round(used_kwh * rate, 2)
        driving["cost_per_km"] = round(used_kwh * rate / driving["total_distance_km"], 3)
    vd_longest = vd.get("longest")
    longest_inducer = (
        _idle_inducer(session, vehicle.id, vd_longest["start"], vd_longest["end"])
        if vd_longest else None
    )
    charge_plan = _charge_plan(session, vehicle.id,
                               _displayed_level(session, vehicle) if current_soc is not None else None)
    battery_balance = {
        "full_charge_kwh": full_charge_kwh,
        "charged_kwh": round(charged_kwh, 1),
        "used_kwh": round(used_kwh, 1),
        "used_pct": used_pct,
        "current_soc_pct": round(current_soc, 1) if current_soc is not None else None,
        "current_level_pct": (round(_level, 1) if (_level := _displayed_level(session, vehicle))
                              is not None else None),
        "trip_kwh": trip_kwh,
        "vampire_kwh": vampire_kwh,
        "vampire_hours": vampire_hours,
        "vampire_gaps": vampire_gaps,
        # The single longest qualifying parked gap this window, separate from
        # the aggregate above — e.g. "that's when I was away for the
        # weekend" vs. day-to-day idle drain.
        "vampire_longest_hours": vd_longest["hours"] if vd_longest else None,
        "vampire_longest_start": vd_longest["start"] if vd_longest else None,
        "vampire_longest_end": vd_longest["end"] if vd_longest else None,
        # What was likely running when the car parked into that gap, from
        # BatteryReading rows logged before it slept — see _idle_inducer().
        # None whenever there's nothing to positively report (no reading in
        # range, or Sentry/climate both off in every reading seen).
        "vampire_longest_inducer": longest_inducer,
    }

    # Petrol comparator (TCO): what an equivalent petrol car would have cost
    # to run this window's distance, at the configured price/consumption.
    # Both settings default to 0 (disabled) — no assumed "average car" figure
    # is guessed, since a wrong one would misinform rather than just be absent.
    petrol_comparison = None
    if (
        settings.petrol_price_per_liter > 0 and settings.petrol_l_per_100km > 0
        and driving.get("available")
    ):
        distance_km = driving["total_distance_km"]
        petrol_cost = round(
            distance_km / 100.0 * settings.petrol_l_per_100km * settings.petrol_price_per_liter, 2
        )
        ev_cost = driving.get("total_cost")
        petrol_comparison = {
            "distance_km": distance_km,
            "petrol_cost": petrol_cost,
            "ev_cost": ev_cost,
            "savings": round(petrol_cost - ev_cost, 2) if ev_cost is not None else None,
            "petrol_price_per_liter": settings.petrol_price_per_liter,
            "petrol_l_per_100km": settings.petrol_l_per_100km,
        }

    # Battery health uses the full reading history, not the display window.
    # Column-only select: analyze() needs four fields, not 2000 hydrated ORM
    # rows on every dashboard load.
    readings = _newest_readings(
        session, vehicle.id,
        (BatteryReading.soc, BatteryReading.range_km,
         BatteryReading.ts, BatteryReading.odo_km))
    # 100% reference: explicit override, else the factory figure for this
    # exact variant — model+badge+wheel from the trim, generation from the
    # VIN's model-year letter (74D means 536 km in 2023 but 549 km in 2024).
    vin_info = vin_mod.decode(vehicle.vin)
    spec_km = settings.battery_new_range_km or battery_analysis.new_range_for(
        vehicle.model, vehicle.trim, year=vin_info.get("year")
    )
    battery = battery_analysis.analyze(
        [{"soc": soc, "range_km": rng, "ts": ts, "odo_km": odo}
         for soc, rng, ts, odo in readings],
        new_range_km=spec_km,
    )

    tou = None
    if settings.energy_price_peak_kwh > 0 and settings.energy_price_offpeak_kwh > 0:
        tou = {
            "peak_price": settings.energy_price_peak_kwh,
            "offpeak_price": settings.energy_price_offpeak_kwh,
            "peak_start_hour": settings.tariff_peak_start_hour,
            "peak_end_hour": settings.tariff_peak_end_hour,
        }
    _car_rated_line(driving, battery_balance, battery, capacity_kwh)
    assessment = recommendations_engine.assess(
        driving,
        charging,
        efficiency,
        battery,
        energy_price=settings.energy_price_per_kwh,
        currency=settings.currency,
        tou=tou,
        prev=({"driving": prev_driving, "efficiency": prev_efficiency}
              if prev_driving is not None else None),
        # What likely drew power during the biggest parked gap (Sentry/climate),
        # so the standby-drain tip can name it — same figure the Battery
        # Balance card's vampire_longest_inducer uses.
        standby_inducer=longest_inducer,
    )
    # Keep the flat list under its original key for any consumer that still
    # reads it (older cached frontends, external scripts); the assessment
    # carries the same list plus the scorecard.
    recs = assessment["recommendations"]

    vehicle_out = VehicleOut.model_validate(vehicle).model_dump()
    vehicle_out.update({k: v for k, v in vin_info.items() if v})  # year, plant
    # Current odometer, for the header strip next to the window/LIVE badge —
    # the true latest reading (not the battery-health readings above, which
    # are capped/ordered for the degradation curve, not "most recent").
    current_odo = session.scalar(
        select(func.max(BatteryReading.odo_km)).where(BatteryReading.vehicle_id == vehicle.id)
    )
    vehicle_out["current_odo_km"] = round(current_odo, 1) if current_odo is not None else None
    # The pack size actually used to turn range/SoC deltas into kWh, and where
    # it came from — surfaced so a wrong figure (which scales every drive's
    # kWh) is visible and diagnosable rather than hidden.
    vehicle_out["usable_capacity_kwh"] = round(capacity_kwh, 1)
    vehicle_out["capacity_source"] = capacity_source
    vehicle_out["new_capacity_kwh"] = _new_capacity_kwh(vehicle)
    if isinstance(battery, dict):
        battery["capacity_health"] = _capacity_health(
            capacity_kwh, capacity_source, vehicle_out["new_capacity_kwh"])
    # What the car's own charge sessions imply that figure should be — the
    # only independent check on it, since a drive's kWh is derived FROM the
    # capacity and would just confirm itself (see battery.implied_capacity).
    # Shown beside the figure in use rather than tucked in a separate view:
    # capacity scales every kWh and Wh/km in the app at once, so a quiet
    # disagreement here is exactly the kind that goes unnoticed while every
    # trip reads a few percent off. Whole history, not the display window —
    # charges big enough to calibrate from are rare, so a short window would
    # usually have none.
    all_charges = sorted(_hist("full_history", _full_history, session, vehicle.id)[1],
                         key=lambda c: c.start_time)
    _mark("all_charges")
    _marks.append(("rows_all_charges", len(all_charges)))
    vehicle_out["capacity_check"] = battery_analysis.implied_capacity(list(all_charges))
    _mark("capacity_check")
    # Ground the odometer says was covered that no trip claims. The one check
    # in the app that doesn't depend on any of its own derived figures — it
    # compares each trip's recorded stop against the readings taken while the
    # car sat parked afterwards, which is where the car actually came to rest.
    # Scoped to the displayed window's drives, but against every reading in
    # that span, since a short close is only visible in the parked readings
    # that follow it.
    # since is None for the default window — _window derives that bound itself,
    # so mirror it here rather than reaching for a value that isn't set yet.
    readings_since = since if since is not None else (
        sync_mod.now_local() - timedelta(days=days))
    # ts and odo_km only: odometer_continuity reads nothing else, and whole
    # rows here cost 139 ms of the same page for 10,800 of them.
    window_readings = session.execute(
        select(BatteryReading.ts, BatteryReading.odo_km).where(
            BatteryReading.vehicle_id == vehicle.id,
            BatteryReading.ts >= readings_since,
        ).order_by(BatteryReading.ts)
    ).all()
    _mark("readings")
    _marks.append(("rows_readings", len(window_readings)))
    vehicle_out["continuity"] = driving_analysis.odometer_continuity(
        list(drives), list(window_readings))
    _mark("continuity")
    # Whether time-of-use pricing is active, so it's clear why cost figures
    # vary by time of day instead of using the flat rate.
    vehicle_out["tou_enabled"] = bool(
        settings.energy_price_peak_kwh > 0 and settings.energy_price_offpeak_kwh > 0)
    # The account's cars, so the header can offer a picker when more than one is
    # linked. Only real (account-linked) cars, not demo/imported placeholders.
    garage = []
    if state.data_source(session) == "linked":
        garage = [
            {"vin": v.vin, "name": v.name, "model": v.model}
            for v in session.scalars(select(Vehicle).order_by(Vehicle.id)).all()
            if not v.vin.startswith(("DEMO", "IMPORT"))
        ]
    _mark("done")
    return {
        # Milliseconds from the start of the request to each phase, plus how
        # much data the phase had to work with. Reported on every response
        # because a page that is only slow sometimes cannot be profiled by
        # asking it to be slow on demand.
        "timing_ms": dict(_marks),
        # An unattended promotion refused (see _warn_promote_refused): trips or
        # charges are waiting that only a person can add. Said on the page as
        # well, because the only other signal was a push notification, and on
        # 27 October four trips waited unseen behind one.
        "promote_waiting": state.get(session, state.PROMOTE_REFUSED_KEY) == "1",
        "vehicle": vehicle_out,
        "active_vin": vehicle.vin,
        "garage": garage,
        "window_days": days,
        "window_label": window_label,
        "last_charge": last_charge_summary,
        # What the energy in the pack cost, next to be used first: the Live page
        # prices the drive under way from it, as the trip will be once saved.
        "energy_left": [[round(r, 4), round(k, 3)] for r, k in energy_left[:6]],
        "generated_at": sync_mod.now_local().isoformat(timespec="seconds"),
        "currency": settings.currency,
        "last_status": last_status,
        "live_trip": live,
        "driving": driving,
        "charging": charging,
        "efficiency": efficiency,
        "battery": battery,
        "battery_balance": battery_balance,
        "charge_plan": charge_plan,
        "park_spot": (_link_park_photos(session, vehicle), _park_spot(session, vehicle))[1],
        # Which of the listed trips has a spot photo: {trip id: photo id}.
        "park_photos_by_trip": {
            str(did): pid for did, pid in session.execute(
                select(ParkPhoto.drive_id, func.max(ParkPhoto.id))
                .where(ParkPhoto.vehicle_id == vehicle.id, ParkPhoto.drive_id.is_not(None))
                .group_by(ParkPhoto.drive_id)).all()},
        "petrol_comparison": petrol_comparison,
        "week_compare": week_compare,
        "narrative": narrative_lines,
        "recommendations": recs,
        "assessment": assessment,
    }


# How many streamed records to keep for inspection. Enough to see a whole
# departure — the moment the polling app was blind to — without letting a
# key-value row grow without bound.
# Small on purpose. This buffer exists to be READ BY A HUMAN — Tesla does not
# document the units of Odometer or EnergyRemaining, so records were kept
# verbatim until someone had checked what the car actually sends. That job is
# done: miles, mph, Celsius, and EnergyRemaining's 0.02 kWh step were all
# established from it.
#
# What remained was its cost. Every batch appends a few records and rewrites
# the whole blob, so the buffer's size is paid ~1700 times a day rather than
# once. At 300 records that was about 100 KB per batch, some 200 MB of writes
# a day to carry under 1 MB of new data.
#
# It was also storing everything twice — each record flattened, and the
# original beside it to prove the flattening lost nothing. It has now proved
# that across six thousand records and every field this car sends, so only
# the flat form is kept, plus the one flag the original carried that the flat
# form does not. That halved the blob, which is what pays for a window three
# times longer: forty records covered nine minutes of a parked car and about
# three of a moving one, which is not enough to look at a journey after the
# fact.
#
# The other telemetry blobs do not have this problem. SQLAlchemy emits no
# UPDATE when a value is unchanged, and trips, mode changes and gaps are
# unchanged on almost every batch — and they are now skipped outright rather
# than re-read and re-committed to discover that.
# Cut again, from 40 to 10, once param-byte instrumentation (Sep 2026
# Supabase egress round) measured this specific write rather than guessing
# at it: 7.4 KB, every batch, continuously — the single largest write in a
# parked car's ~14 KB/batch telemetry cost, and batches do not stop while
# the car is parked (Tesla still posts one every 20-30s). At 40 records that
# was ~750 MB/month on its own. Ten records is still enough to catch a bug
# mid-batch — the case this buffer exists for — just less runway to look
# back after the fact than 40 gave.
TELEMETRY_RAW_MAX = 10
# Shadow trips kept for comparison. Was weeks of driving, sized for the
# telemetry-vs-polling trial this blob was originally built to support — and
# that trial is over (see the accuracy record: the polled path is gone, not
# merely unused). Nothing since has ever trimmed a PROMOTED entry out of this
# list, only the cap does, so at 400 it sits permanently near-full once an
# account has driven that many trips — every one of them re-read and mostly
# re-written on every batch the receiver posts, ~4,000 times a day, whether
# or not the batch touched a single trip. Promotion only ever looks back
# PROMOTE_MAX_DAYS (7), and the one caller asking for a deep look
# (/api/telemetry/charges) defaults to 40 already — so 100 is chosen for
# headroom against those, not against the old trial: several weeks at any
# ordinary trip rate, comfortably wider than any promotion outage this
# project's own incident history has produced, while the blob it bounds is a
# quarter the size it was on every one of those 4,000 daily reads.
TELEMETRY_TRIPS_MAX = 100
# Fields that say what the car thinks it is doing, and how many of their
# changes to keep. They stream only on change, so this is a log of moments
# rather than a sample of values — a few hundred covers weeks.
# CenterDisplay stays in this list as a record, not as a candidate. Measured
# across three arrivals, DisplayStateDriving ends in the same second Gear
# reaches P — and it flickers back on a mid-journey pause exactly as Gear
# does (19:29:09 to Driving-off, 19:30:50 back again, one trip). It is Gear
# with extra steps, so nothing reads it for a boundary.
TELEMETRY_MODE_FIELDS = ("BMSState", "CenterDisplay", "Gear",
                         "DriverSeatOccupied", "SentryMode", "HvacPower",
                         # Lock and unlock, timestamped: the intrusion alert
                         # cancels on an unlock reported within
                         # INTRUSION_UNLOCK_LAG_SEC of an opening, and this is
                         # where that lag can actually be read.
                         "Locked",
                         # A key added to the car is how a stolen Tesla is
                         # prepared. Logged rather than alerted on until it is
                         # known what this reads normally.
                         "PairedPhoneKeyAndKeyFobQty",
                         # Whatever this names, it is not "the driver is
                         # belted". Two arrivals, both identical: false all
                         # the way through a journey the driver spent belted,
                         # true at the exact second Gear reached P, false
                         # again half a minute later — within three seconds
                         # of the seat emptying, both times. So the true
                         # state is the short window between unbuckling and
                         # getting out, which makes the name read backwards.
                         # Kept for the record; useless as a boundary, since
                         # its transition is simultaneous with Gear's and
                         # therefore says nothing Gear did not.
                         "DriverSeatBelt",
                         # Charge boundaries, timestamped. The polled history
                         # owns charges, and this is not trying to take that
                         # over — it is here because ACChargingEnergyIn read
                         # 16.70 on a car with 31,000 km behind it, so nobody
                         # knows yet whether that counter is per-session or
                         # rolling, and the answer is the difference between
                         # being able to price a charge from the stream and
                         # not. Knowing exactly when a session started and
                         # stopped is what lets the counter either side of it
                         # be read.
                         "DetailedChargeState")
TELEMETRY_MODES_MAX = 400
# How many changes collect in state.TELEMETRY_MODES_TAIL_KEY before they are
# folded into the log. Each fold reads the whole log once; the tail it saves
# re-reading stays a few KB.
TELEMETRY_MODES_FOLD = 25
# Silence longer than this is a gap worth recording. Records arrive every few
# seconds while the car is awake, so two minutes is unambiguous — and a parked
# car that has gone to sleep produces gaps of hours, which are expected and
# harmless because no journey spans them.
TELEMETRY_GAP_MIN_SEC = 120.0
# Above this, a trip's energy figure carries more of EnergyRemaining's 0.02
# kWh step than the effect being measured, and it is kept out of the accuracy
# medians. Not a judgement on the trip — a 0.34 kWh journey is a real journey
# — only on its ability to referee.
#
# Raised from 3% when the uncertainty stopped being the 0.02 kWh step and
# became the 60-second sampling interval, which is three times larger. The
# threshold moved with it, not to keep more trips but to keep the same ones:
# on the honest measure a normal 10 km journey is 3-7% uncertain, and a 3%
# line would have thrown away all but three of nine.
#
# Which is the real lesson in this number. On the honest measure almost no
# single trip can settle a three-percent question about energy — the totals
# block is what does that, because independent errors shrink relative to a
# growing sum and a median does not.
TELEMETRY_UNC_MAX_PCT = 10.0
TELEMETRY_GAPS_MAX = 200


# A Sentry state can flicker — someone walks past twice. One message per
# escalation is a warning; six is noise that gets muted, and a muted alarm is
# worse than none.
SENTRY_COOLDOWN_SEC = 300.0


def _sentry_aware_confirmed(session: Session, vin: str, now_sentry: str | None,
                            was_sentry: str | None, ts: float,
                            confirm_sec: float) -> bool:
    """Whether THIS record is the one that should raise the Aware alert.

    Aware fires on ordinary passing traffic as readily as on someone actually
    at the car — see settings.sentry_aware_confirm_sec: "near" already covers
    a person walking past, a trolley, a cat, because that is genuinely what
    Tesla's own Sentry considers noticing something. What separates a
    passer-by from someone actually at the car, with no zone or distance
    field to ask instead, is how long the state holds: a walker is near for a
    few seconds, someone pulling a handle or standing at the boot deciding
    holds it much longer.

    So Aware is confirmed rather than announced on sight. The first record
    reporting it is remembered; the alert fires only once a LATER record
    still reads Aware and confirm_sec has passed since, timed off the
    records' own timestamps rather than when this ingest happened to run, so
    a bridge posting in bursts cannot distort it. If the state reverts before
    then, nothing held the car's attention long enough to matter, and nothing
    is sent — which is the entire point.

    Not for Panic. The caller keeps that path unthrottled: an alarm actually
    going off must never wait to be confirmed.
    """
    import json as _json

    key = state.scoped(state.SENTRY_AWARE_PENDING_KEY, vin)
    if confirm_sec <= 0:
        # The setting this replaces: fire on the transition, nothing held.
        return now_sentry == "SentryModeStateAware" and now_sentry != was_sentry
    if now_sentry != "SentryModeStateAware":
        # The stretch is over, confirmed or not — the next one starts fresh
        # rather than inheriting a start time from before this gap.
        if state.get(session, key):
            state.put(session, key, "")
        return False
    try:
        pending = _json.loads(state.get(session, key) or "null")
    except ValueError:
        pending = None
    if not isinstance(pending, dict) or pending.get("fired") or now_sentry != was_sentry:
        # A fresh transition into Aware, or nothing pending yet, or this
        # stretch already fired once — in every case, THIS record is not the
        # confirmation. Start (or restart) the clock and wait for a later one.
        if not isinstance(pending, dict) or now_sentry != was_sentry:
            state.put(session, key, _json.dumps({"since": ts, "fired": False}))
        return False
    since = float(pending.get("since") or ts)
    if ts - since < confirm_sec:
        return False
    state.put(session, key, _json.dumps({"since": since, "fired": True}))
    return True


def _sentry_alert(session: Session, vin: str, sentry_state: str, what: str,
                  car: dict) -> None:
    """Tell someone the car noticed something, at most once every few minutes.

    Named sentry_state, not state: the module of that name is what records the
    cooldown, and shadowing it here would have meant reaching for globals().
    """
    import json as _json

    key = f"sentry_alerted:{vin}"
    now = time.time()
    try:
        seen = _json.loads(state.get(session, key) or "{}")
    except ValueError:
        seen = {}
    # The cooldown stops a person walking back and forth becoming six messages.
    # It must not stop the alarm: someone triggering Aware and then setting the
    # alarm off two minutes later is exactly the sequence that matters most,
    # and the quiet period earned by the first event would have swallowed the
    # second. An escalation to Panic always gets through; a second Panic
    # inside the window does not.
    escalating = (sentry_state == "SentryModeStatePanic"
                  and seen.get("state") != "SentryModeStatePanic")
    if (not escalating
            and now - float(seen.get("at") or 0) < SENTRY_COOLDOWN_SEC):
        return
    state.put(session, key, _json.dumps({"at": now, "state": sentry_state}))

    # Tesla streams one sentry field and no more: SentryMode, with six states.
    # There is no camera, no zone, no sensor and no clip reason anywhere in the
    # 270 fields it publishes, so "which side of the car" cannot be answered
    # and this must not pretend otherwise.
    #
    # What CAN be said is whether anything actually happened to the car, and
    # that is the question being asked at one in the morning. Every field below
    # is already streaming for other reasons.
    if what == "panic":
        headline = f"ALARM went off at {sync_mod.now_local():%H:%M}."
    else:
        # Not "the car moved" — the car noticed something near it. The old
        # wording said the opposite of what Aware means.
        headline = (f"Something moved near the car at "
                    f"{sync_mod.now_local():%H:%M}. The car has not moved.")

    # Tesla's own key names, in words. TrunkFront is the frunk, which nobody
    # reading an alert at one in the morning should have to translate.
    DOOR_NAMES = {
        "DriverFront": "driver door", "DriverRear": "driver rear door",
        "PassengerFront": "passenger door", "PassengerRear": "passenger rear door",
        "TrunkFront": "frunk", "TrunkRear": "boot",
    }

    facts = []
    doors = car.get("DoorState")
    if isinstance(doors, dict) and doors:
        opened = sorted(DOOR_NAMES.get(name, name)
                        for name, is_open in doors.items() if is_open)
        facts.append("OPEN: " + ", ".join(opened) if opened else "all doors shut")
    # Windows, once the third field set is sent. Same rule as doors: unknown
    # is not a confirmed shut, so it says nothing rather than reassuring.
    windows = sync_mod._any_window_open(car)
    if windows is not None:
        facts.append("A WINDOW IS OPEN" if windows else "windows shut")
    locked = car.get("Locked")
    if locked is not None:
        facts.append("locked" if locked else "UNLOCKED")
    if car.get("DriverSeatOccupied"):
        facts.append("someone in the driver's seat")
    soc = car.get("Soc")
    if isinstance(soc, (int, float)):
        # Labelled. On its own a bare percentage could be anything.
        facts.append(f"battery {soc:.0f}%")

    where = ""
    location = car.get("Location")
    if isinstance(location, dict):
        lat, lon = location.get("latitude"), location.get("longitude")
        if lat and lon:
            where = f"\nhttps://maps.google.com/?q={lat},{lon}"

    detail = ("\n" + " · ".join(facts)) if facts else ""
    notifications.notify(
        session,
        "Sentry: alarm" if what == "panic" else "Sentry",
        f"{headline}{detail}{where}{_park_spot_line(session, session.scalars(select(Vehicle).where(Vehicle.vin == vin)).first())}",
        tag="sentry",
    )


def _telemetry_ts(stamp: str | float | None) -> float:
    """Epoch seconds from a telemetry record's createdAt, or 0.0.

    Takes an epoch back as readily as the ISO string it came from, because
    this function's own output gets stored and handed to it again:
    last_record_ts_by_vin holds what this returned, as a float, and the
    bridge watchdog reads it from there. Parsing that float as a date failed,
    returned 0.0, and 0.0 reads as "this car has never streamed" — which the
    watchdog treats as none of its business. So the one check that can notice
    a dead receiver could never fire, on a pipeline where the stream is now
    the only source of data. A push-only channel cannot report its own
    silence; this is what was supposed to.
    """
    if not stamp:
        return 0.0
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        return float(stamp)
    text = str(stamp)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    try:
        # An epoch that has been through JSON as a string. Unambiguous: no
        # ISO timestamp parses as a float.
        return float(text)
    except ValueError:
        return 0.0


def _telemetry_value(entry: dict) -> Any:
    """Pull a scalar out of one telemetry datum.

    fleet-telemetry's decoded JSON wraps every value in a one-of
    ({"stringValue": ...}, {"doubleValue": ...}, {"locationValue": {...}}, and
    more that Tesla adds without notice). Rather than enumerate them, take the
    single member and hand it on unchanged — this layer is recording what
    arrived, and a shape nobody anticipated is exactly what it must not lose.
    """
    value = entry.get("value")
    if isinstance(value, dict) and len(value) == 1:
        key, inner = next(iter(value.items()))
        # {"invalid": true} is the car saying it has no reading for this
        # field, not a reading of true. Unwrapped naively it becomes the
        # boolean, and this has already happened on real data: Gear,
        # VehicleSpeed and ChargerPhases all arrived as true in one batch.
        if key == "invalid":
            return None
        return inner
    return value


def _current_energy_kwh(session: Session, vehicle) -> float | None:
    """The car's latest streamed EnergyRemaining, in kWh, or None."""
    import json as _json

    try:
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        return None
    car = latest.get(vehicle.vin) if isinstance(latest, dict) else None
    if not isinstance(car, dict):
        return None
    ts = _telemetry_ts(car.get("_ts"))
    return sync_mod.snapshot_from_telemetry(car, ts)["energy_kwh"] if ts else None


def _park_since_last_drive(session: Session, vehicle, drives, current_soc):
    """(now, current_soc, current_energy_kwh, last_drive) for the park since
    the window's last drive, or None when there is none to measure: no
    drives, no current SoC, or a drive in progress — the fall since the last
    trip is then driving, not standing. Shared by the since-charge card and
    the matrix's parked rows so the two count the same park. The energy is
    None off the stream, and the park then keeps the Soc measure."""
    if not drives or current_soc is None:
        return None
    if _live_from_stream(session, vehicle.vin)[0] is not None:
        return None
    # Nor while a charge is running: "now" is then climbing, and the park
    # would read as drain running backwards until the charge closes and
    # starts a new window.
    if _shadow_open(session, vehicle.vin)[1]:
        return None
    last_drive = max(drives, key=lambda x: x.end_time)
    if last_drive.end_soc is None:
        return None
    now = sync_mod.now_local()
    if now <= last_drive.end_time:
        return None
    return now, float(current_soc), _current_energy_kwh(session, vehicle), last_drive


def _displayed_level(session: Session, vehicle,
                     newer_than: float | None = None) -> float | None:
    """The battery % the car's own screen shows, from the stream's
    BatteryLevel, or None when the car does not stream it. For display only:
    differences of SoC stay in Soc, which every trip and charge is stored in.

    ``newer_than`` (epoch seconds): None as well when the stream's latest
    record is older than that — a stream that has been dead for days must not
    outrank a fresher reading from somewhere else."""
    import json as _json

    try:
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        return None
    car = latest.get(vehicle.vin) if isinstance(latest, dict) else None
    if not isinstance(car, dict):
        return None
    ts = _telemetry_ts(car.get("_ts"))
    if not ts or (newer_than is not None and ts < float(newer_than)):
        return None
    level = sync_mod.snapshot_from_telemetry(car, ts)["battery_level"]
    return level if level is not None and 0.0 <= level <= 100.0 else None


def _current_soc(session: Session, vehicle) -> float | None:
    """The car's SoC now, to the decimal where the stream has it.

    BatteryReading rows are written only when SoC moves a whole point (or a
    Sentry/climate state changes), so the newest row can trail the car by up
    to 0.99% — it read 48 against the car's own 47 after a drive, putting
    since-charge Battery Used 1.7 points under the car's figure. The telemetry
    composite holds the latest Soc the car sent, and is used whenever it is at
    least as new as that row; the row still answers when the stream is stale.
    """
    import json as _json

    row = session.execute(
        select(BatteryReading.soc, BatteryReading.ts)
        .where(BatteryReading.vehicle_id == vehicle.id)
        .order_by(BatteryReading.ts.desc()).limit(1)).first()
    try:
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        latest = {}
    car = latest.get(vehicle.vin) if isinstance(latest, dict) else None
    if isinstance(car, dict):
        ts = _telemetry_ts(car.get("_ts"))
        soc = sync_mod.snapshot_from_telemetry(car, ts)["soc"] if ts else 0.0
        if 0.0 < soc <= 100.0 and (
                row is None or sync_mod._dt(ts) >= row.ts):
            return soc
    return row.soc if row else None


def _live_from_stream(session: Session, vin: str):
    """The trip in flight, as the stream has it. (open_trip, snapshot) or None.

    live_trip() wants the snapshot a journey opened on and the latest one, and
    the shadow machine holds exactly those: `open` is the record the trip
    started from and `last` is the one it most recently stepped on. Both are
    the same shape as the polled pair, because both come from a snapshot
    builder — so nothing downstream has to know which source it got.

    Preferred over the polled pair because it is current. A car streams every
    twenty seconds while it is moving; the cron is half an hour behind at
    best, and the whole point of a live readout is that it is live.
    """
    import json as _json

    try:
        shadows = _json.loads(state.get(session, state.TELEMETRY_SHADOW_KEY) or "{}") or {}
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        return None, None
    shadow = (shadows.get(vin) or {}) if isinstance(shadows, dict) else {}
    open_trip = shadow.get("open")
    if not isinstance(open_trip, dict) or open_trip.get("ts") is None:
        return None, None
    snap = shadow.get("last")
    if not isinstance(snap, dict) or snap.get("ts") is None:
        # The machine has no last step yet — rebuild from the running
        # composite, which is the car as of the newest record folded in.
        car = latest.get(vin) if isinstance(latest, dict) else None
        stamp = _telemetry_ts((car or {}).get("_ts")) if isinstance(car, dict) else None
        if not isinstance(car, dict) or not stamp:
            return None, None
        snap = sync_mod.snapshot_from_telemetry(car, stamp)

    # Carry the shadow's tracked idle across into the shape live_trip reads.
    #
    # Both machines measure the same thing and neither knew the other's names
    # for it: the shadow keeps committed idle in `idle_sec` and an unfinished
    # stationary run in `idle_run_since`, while live_trip asks the open trip
    # for `idle_min` and `still_run`/`still_since`. `open` is a plain copy of
    # the snapshot the journey started from, so it carried none of them — and
    # _confirmed_idle_min, finding nothing, returned 0.0 for every streamed
    # trip in flight.
    #
    # Which is not cosmetic: live_trip subtracts idle drain before reporting
    # Wh/km, so the live panel has been quoting the raw figure — a car that
    # has spent twenty minutes of its journey stationary reads worse than it
    # drove. The completed trip was always right, because _shadow_close reads
    # idle_sec directly; only the in-flight readout was wrong.
    #
    # Written onto a copy. `open` is the anchor the machine reopens the trip
    # from on the next record, and this is a rendering concern.
    idle_sec = float(shadow.get("idle_sec") or 0.0)
    run_since = shadow.get("idle_run_since")
    open_trip = dict(open_trip)
    open_trip["idle_min"] = idle_sec / 60.0
    if run_since is not None:
        # still_run is the run's length so far and still_since is when it
        # began; _confirmed_idle_min takes the smaller of the two against the
        # end it is given, so both have to be present and agree.
        open_trip["still_since"] = float(run_since)
        open_trip["still_run"] = max(
            (float(snap["ts"]) - float(run_since)) / 60.0, 0.0)
    return open_trip, snap


def _telemetry_battery_reading(session: Session, vin: str, snap: dict) -> bool:
    """Write a BatteryReading from the stream, on polling's own rules.

    Every dashboard figure that is not a trip reads this table: battery health
    and the degradation trend, the current-SoC fuel gauge, odometer continuity,
    and — the one that reshapes real energy — gap_sentry_state, which decides
    whether a parked gap is priced at the armed rate or the place rate.

    Polling is the only thing that has ever written these, so cutting the cron
    to a few ticks a day starves all four. The stream already carries Soc,
    RatedRange, Odometer, SentryMode at ten seconds and HvacPower, which is
    every column this table fills from a poll bar three.

    Same trigger as the polled path (see _process_vehicle): a whole point of
    SoC, or a watched state changing, or no reading at all yet. A parked car
    posts a batch every twenty seconds and none of those are true for hours on
    end, so this writes about as often as polling did rather than 1,700 times
    a day.
    """
    if not (snap.get("soc") or 0) > 0 or not (snap.get("range_km") or 0) > 0:
        return False
    vehicle = session.scalars(select(Vehicle).where(Vehicle.vin == vin)).first()
    if vehicle is None:
        return False
    # .limit(1) is load-bearing, not cosmetic. Without it this ran once per
    # telemetry batch — every ~6-20 seconds while driving — and the 2.0-style
    # session.scalars(select(...)) API does not implicitly add LIMIT the way
    # the legacy Query.first() does: Postgres returned every reading this
    # vehicle has ever had (measured: 3,451+ full rows) and .first() only then
    # picked one in Python, after all of them had already crossed the wire.
    # Found via per-request query logging during the Sep 2026 Neon egress
    # investigation — a single drive's worth of these dwarfed everything else
    # that investigation had found combined.
    last = session.scalars(
        select(BatteryReading).where(BatteryReading.vehicle_id == vehicle.id)
        .order_by(BatteryReading.ts.desc())
        .limit(1)
    ).first()
    sentry_now = snap.get("sentry_mode")
    sentry_state_now = snap.get("sentry_state")
    climate_now = snap.get("climate_on")
    cop_now = snap.get("cabin_overheat_protection")
    cop_cooling_now = snap.get("cabin_overheat_protection_actively_cooling")
    # Everything the configured field set reports and this table still holds.
    #
    # sentry_state is in here, and its absence was a real defect. The boolean
    # is (state != Off), so it is TRUE for Idle and true for Armed alike — and
    # a park goes Off -> Idle the moment it stops, then Idle -> Armed about two
    # and a half minutes later. Watching only the boolean, the first of those
    # wrote a reading and THE SECOND WROTE NOTHING.
    #
    # Which matters because the analysis reads the state, not the boolean:
    # driving.SENTRY_ARMED_STATES excludes Idle deliberately, since Idle is
    # Sentry enabled and not yet watching, and is where a car sits for a whole
    # park wherever Sentry is excluded. So an armed park left one reading
    # saying Idle and no record of it ever arming, and gap_sentry_state read
    # that gap as SENTRY OFF. Only a coincident 1% SoC change — some seventeen
    # hours of parked drain — would write a second reading and catch the truth.
    #
    # The effect on the matrix is one-directional: armed parks classified as
    # unarmed inflate ID and deflate SE, which are the two rows whose whole
    # purpose is to be told apart. The same shape as every other bug in this
    # app's history — a value written in one form and read back in another,
    # failing into silence rather than into an error.
    changed = last is not None and (
        last.sentry_mode != sentry_now
        or (last.sentry_state or None) != (sentry_state_now or None)
        or last.climate_on != climate_now
        or last.cabin_overheat_protection != cop_now
        or last.cabin_overheat_protection_actively_cooling != cop_cooling_now)
    if not (last is None or abs(last.soc - snap["soc"]) >= 1.0 or changed):
        return False
    ts = datetime.fromtimestamp(snap["ts"], sync_mod.MYT).replace(tzinfo=None)
    if last is not None and ts <= last.ts:
        # A replayed batch is older than what is already stored. Writing it
        # would put the table out of order, and gap_sentry_state and
        # odometer_continuity both read it as a sequence.
        return False
    session.add(BatteryReading(
        vehicle_id=vehicle.id,
        ts=ts,
        soc=snap["soc"],
        range_km=round(snap["range_km"], 1),
        # To the metre, as the stream reports it. These readings are where
        # recover_sleep_gap and the continuity checks learn where a car came
        # to rest, and rounded to 0.1 km a rest at 32199.542 read 32199.5 —
        # 42 m taken off the arrival it was meant to bound.
        odo_km=round(snap.get("odo_km") or 0.0, 3),
        sentry_mode=sentry_now,
        sentry_state=sentry_state_now,
        climate_on=climate_now,
        cabin_overheat_protection=cop_now,
        cabin_overheat_protection_actively_cooling=cop_cooling_now,
    ))
    return True


@router.post("/telemetry")
def telemetry_ingest(
    payload: dict = Body(...), session: Session = Depends(get_session)
):
    """See _telemetry_ingest; serialised against _settle_shadows."""
    with _SHADOW_LOCK:
        out = _telemetry_ingest(payload, session)
    _take_extras(payload)
    return out


_readings = {"n": 0, "at": 0.0}           # counted since last written, and when
_extras_charging: dict[str, bool] = {}    # vin -> charging, as last seen here


def _take_extras(payload: dict) -> None:
    """The slow readings of a batch (app/car_extras.py). In a session of its
    own and after the batch is saved: nothing here can cost the car's data."""
    import logging

    from .. import car_extras
    from ..database import SessionLocal

    try:
        by_vin: dict[str, list] = {}
        for r in payload.get("records") or []:
            if not isinstance(r, dict) or not isinstance(r.get("vin"), str) or not isinstance(r.get("data"), list):
                continue
            ts = _telemetry_ts(r.get("createdAt") or r.get("created_at"))
            fields = {e["key"]: _telemetry_value(e) for e in r["data"]
                      if isinstance(e, dict) and e.get("key") in car_extras.FIELDS | {"DetailedChargeState"}}
            if ts and fields:
                by_vin.setdefault(r["vin"], []).append({"ts": ts, "fields": fields})
        vins = set(by_vin) | {v for v, on in _extras_charging.items() if on}
        n = payload.get("signals")
        if isinstance(n, int) and not isinstance(n, bool) and 0 < n < 1_000_000:
            _readings["n"] += n
        counted = _readings["n"] and time.time() - _readings["at"] >= 60.0
        if not vins and not counted:
            return
        with SessionLocal() as s:
            def tell(title: str, body: str, tag: str) -> None:
                notifications.notify(s, title, body, tag)

            if counted:
                car_extras.count(s, _readings["n"], tell)
                _readings.update(n=0, at=time.time())
                s.commit()
            latest = _json_mod.loads(state.get(s, state.TELEMETRY_LATEST_KEY) or "{}") or {}
            for vin in vins:
                vehicle = s.scalars(select(Vehicle).where(Vehicle.vin == vin)).first()
                car = latest.get(vin)
                if vehicle is None or not isinstance(car, dict):
                    continue
                snap = sync_mod.snapshot_from_telemetry(car, time.time())
                charging = bool(snap.get("charging"))
                _extras_charging[vin] = charging
                car_extras.take(s, vehicle, vin, by_vin.get(vin, []), parked=not sync_mod.is_driving(snap),
                                charging=charging, soc=snap.get("battery_level"),
                                soon_min=get_settings().charge_soon_min, notify=tell)
            s.commit()
    except Exception:  # noqa: BLE001 — a missing extra, never a lost batch
        logging.getLogger(__name__).exception("car extras failed")


@router.get("/car-extras")
def car_extras_show(session: Session = Depends(get_session)) -> dict:
    """The Car health card: tyres, cells, software, regen, battery heat."""
    from .. import car_extras

    vehicle = _first_vehicle(session)
    return car_extras.show(session, vehicle)


def _telemetry_ingest(payload: dict, session: Session):
    """Receive a batch of Fleet Telemetry records from the receiver's bridge.

    Deliberately does not build a snapshot or touch a trip yet. Tesla does not
    document the units of Odometer or EnergyRemaining, and every accuracy bug
    this project has chased came from a figure that was quietly scaled wrong —
    so the first batches are recorded as they arrived and read before anything
    is derived from them. /api/telemetry/recent is how you read them.
    """
    import json as _json

    records = payload.get("records")
    if not isinstance(records, list):
        raise HTTPException(400, "Expected {'records': [...]}.")
    # One malformed record (a VIN that is not text) failed the whole batch,
    # and the bridge would resend it, failing again: skip it instead.
    records = [r for r in records
               if isinstance(r, dict) and (r.get("vin") is None or isinstance(r.get("vin"), str))]

    # One query for every store this batch reads, and none for re-reading
    # them — see state.enable_cache. Safe here because this is a short request
    # that already reads each store once and writes it back at the end.
    vins = {r.get("vin") for r in records if isinstance(r, dict) and r.get("vin")}
    state.enable_cache(
        session,
        # Not the four history stores (trips, charges, modes, gaps): those
        # are the big values, and most batches do not read them at all.
        state.TELEMETRY_RAW_KEY, state.TELEMETRY_LATEST_KEY,
        state.TELEMETRY_SHADOW_KEY, state.TELEMETRY_TRIP_ENDS_KEY,
        state.TELEMETRY_CHARGE_SHADOW_KEY,
        state.TELEMETRY_SEEN_KEY, state.STORE_UNREADABLE_KEY,
        state.PROMOTE_REFUSED_KEY, state.PROMOTE_FAIL_KEY,
        *(state.scoped(k, v) for v in vins
          for k in (state.LAST_STATUS_KEY, state.SENTRY_AWARE_PENDING_KEY)))

    settings = get_settings()
    now = sync_mod.now_local()
    kept = []
    amended = 0
    recovered = 0
    # The newest composite this batch produced, per car. One battery reading is
    # considered per batch from it rather than one per record: the records in a
    # batch are seconds apart and describe one state of the car, so judging
    # each would ask the same question fifty times and answer it once.
    last_snaps: dict[str, dict] = {}
    readings_written = 0
    closed = 0
    charged = 0
    arrived = time.time()
    for record in records:
        if not isinstance(record, dict):
            continue
        data = record.get("data")
        # Every field updates the in-memory live view; the live-only ones go
        # no further (see LIVE_ONLY_FIELDS), and a record carrying nothing
        # else is not stored at all.
        flat = ({e.get("key"): _telemetry_value(e) for e in data
                 if isinstance(e, dict) and e.get("key")} if isinstance(data, list) else None)
        if flat is not None:
            _live_mem_fold(record.get("vin"), record.get("createdAt") or record.get("created_at"), flat)
            flat = {k: v for k, v in flat.items() if k not in LIVE_ONLY_FIELDS}
            if not flat and isinstance(data, list) and data:
                continue
        kept.append({
            "received_at": now.isoformat(timespec="seconds"),
            "vin": record.get("vin"),
            "created_at": record.get("createdAt") or record.get("created_at"),
            # The flat form only. The original was kept beside it to prove the
            # flattening lost nothing, which it has now done for six thousand
            # records across every field this car sends — and it doubled the
            # size of the one blob written on every single batch. What the
            # original carried that the flat form does not is one flag, so
            # that is what is carried.
            "fields": flat,
            # Whether the car buffered this while out of coverage. Measured to
            # matter: an entire 35-minute drive arrived 36 minutes late this
            # way, and without the flag a replay is indistinguishable from a
            # clock problem.
            "resend": bool(record.get("isResend")),
        })

    try:
        buffered = _json.loads(state.get(session, state.TELEMETRY_RAW_KEY) or "[]") or []
    except ValueError:
        buffered = []
    buffered = (buffered + kept)[-TELEMETRY_RAW_MAX:]
    state.put(session, state.TELEMETRY_RAW_KEY, _json.dumps(buffered))

    # `or {}` after the parse as well as before it, here and everywhere this
    # store is read. The empty string covers a key that was never written;
    # this covers one that was written badly. A bug here stored the literal
    # null, and json.loads("null") is None, which every reader then crashed
    # on — so the store stayed broken and the receiver's posts kept being
    # rejected long after the bug that wrote it had been fixed. State this
    # process wrote is not automatically state it can parse.
    #
    # A telemetry message carries only what changed, so no single record ever
    # describes the car. Fold each one into a running composite — that is what
    # a snapshot can be built from.
    try:
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        latest = {}
    try:
        shadows = _json.loads(state.get(session, state.TELEMETRY_SHADOW_KEY) or "{}") or {}
    except ValueError:
        shadows = {}
    # These two hold history rather than in-flight state, and a failed parse
    # here is not a read fallback: the batch appends to the empty list it
    # falls back to and writes the result back, so one unreadable store
    # becomes a store containing only the last twenty seconds. Whether it can
    # be read is therefore tracked, and an unreadable one is left exactly as
    # it is — corrupt and inspectable — rather than quietly replaced.
    unreadable: list[str] = []
    # The four history stores are loaded only when this batch touches them.
    #
    # They were loaded on every batch, and they are the biggest values this
    # app reads: ~60 KB of trips and ~70 KB of mode changes at their caps,
    # plus gaps and charges — re-read every 6-13 seconds while the car
    # streams, to append to them perhaps a few times a day. qlog never showed
    # it because it prices a text value at a flat 20 bytes. Modes, gaps and
    # charges are append-only here, so their new entries are collected and
    # the store is read once, at the end, and only if there is something to
    # add. Trips are also read by the loop, so they load on first use — and a
    # parked batch uses them only to fold a late arrival into the newest trip,
    # which TELEMETRY_TRIP_ENDS_KEY says in a few bytes whether it could.
    checked: set[str] = set()
    trips_box: dict[str, Any] = {"list": None, "raw": None}

    def load_trips() -> list:
        if trips_box["list"] is None:
            raw = state.get(session, state.TELEMETRY_TRIPS_KEY)
            checked.add("trips")
            try:
                lst = _json.loads(raw or "[]") or []
            except ValueError:
                lst = []
                unreadable.append("trips")
            trips_box.update(list=lst, raw=raw)
            if "trips" not in unreadable and not trip_ends_raw:
                # First load since the index existed: build it once, so later
                # parked batches can consult it instead of this read.
                state.put(session, state.TELEMETRY_TRIP_ENDS_KEY,
                          _json.dumps(_trip_ends(lst)))
        return trips_box["list"]

    trip_ends_raw = state.get(session, state.TELEMETRY_TRIP_ENDS_KEY)
    try:
        trip_ends = _json.loads(trip_ends_raw or "{}") or {}
    except ValueError:
        trip_ends, trip_ends_raw = {}, ""
    new_charges: list[dict] = []
    # The % a just-closed charge stopped at, read after its close — see
    # sync.advance_charge. Written onto the stored charge below.
    end_levels: list[dict] = []
    new_modes: list[dict] = []
    new_gaps: list[dict] = []
    stored_charge_shadows = state.get(session, state.TELEMETRY_CHARGE_SHADOW_KEY)
    try:
        charge_shadows = _json.loads(
            stored_charge_shadows or "{}") or {}
    except ValueError:
        charge_shadows = {}
    try:
        seen_so_far = _json.loads(state.get(session, state.TELEMETRY_SEEN_KEY) or "{}") or {}
    except ValueError:
        seen_so_far = {}
    # Per vehicle. Silence is a property of one car's connection, and a
    # single figure across all of them means a second car streaming normally
    # hides the first one's outage completely — the gap log would go quiet
    # exactly when it matters most.
    last_seen_by_vin = dict(seen_so_far.get("last_record_ts_by_vin") or {})

    # States that mean the car noticed something. Off/Idle/Armed/Quiet are
    # the car minding its own business; these two are not.
    # What each state actually means, in the words the alert will use. Aware
    # is the car noticing something NEAR it — a person walking past, a trolley,
    # a cat. The car has not moved and nothing has been touched. Panic is the
    # alarm going off, which is a different message and deserves a different
    # reaction at one in the morning.
    SENTRY_ALERT = {"SentryModeStateAware": "aware",
                    "SentryModeStatePanic": "panic"}

    # In record order, not arrival order. A car replays what it buffered while
    # out of coverage, so a batch can carry a record older than the one before
    # it, and the machine below reads a batch as a sequence of moments.
    for record in sorted(kept, key=lambda r: _telemetry_ts(r.get("created_at"))):
        vin = record.get("vin") or "unknown"
        car = latest.setdefault(vin, {})
        was_sentry = car.get("SentryMode")
        # A field the car could not read must not erase what it last told us.
        fields = {k: v for k, v in (record.get("fields") or {}).items()
                  if v is not None}
        # Kept before the composite has its say. What the car reported is a
        # fact about the car; whether this composite will adopt the value is a
        # separate question, and the mode log wants the first of those.
        reported = dict(fields)
        ts = _telemetry_ts(record.get("created_at"))
        composite_ts = _telemetry_ts(car.get("_ts"))
        # Silence, noted before anything is folded in. What the car did while
        # it was quiet is unrecoverable — a gear change made underground is
        # never transmitted at all, so it does not arrive late, it simply does
        # not arrive — and the gap is the only evidence that a boundary inside
        # it cannot be trusted.
        prev_record_ts = float(last_seen_by_vin.get(vin) or 0.0)
        if ts and prev_record_ts and ts - prev_record_ts > TELEMETRY_GAP_MIN_SEC:
            new_gaps.append({
                "vin": vin,
                "from": sync_mod._dt(prev_record_ts).isoformat(timespec="seconds"),
                "to": sync_mod._dt(ts).isoformat(timespec="seconds"),
                "seconds": round(ts - prev_record_ts),
            })
        if ts:
            last_seen_by_vin[vin] = max(prev_record_ts, ts)
        if ts and composite_ts and ts < composite_ts:
            # Older than what the composite already describes. Its values are
            # the past, and this composite means "the car as of the newest
            # thing it has said" — letting a replay overwrite here rewinds the
            # odometer, and the next record that carries no odometer of its own
            # inherits the rewind. Measured on a replay ten minutes late: the
            # car went backwards ten kilometres without moving.
            #
            # It may still fill a hole, since a value never seen is not being
            # contradicted by anything.
            fields = {k: v for k, v in fields.items() if k not in car}
        # Before the composite is updated, because what is being recorded is
        # the moment a value MOVED, and after the update the old one is gone.
        # These fields are streamed only when they change, so nothing else in
        # the app can answer when the car decided it had stopped driving.
        stale = bool(ts and composite_ts and ts < composite_ts)
        for key in TELEMETRY_MODE_FIELDS:
            if key in reported and reported[key] != car.get(key):
                # Both clocks. `ts` is when the car says it happened; `seen`
                # is when this heard about it. They are usually seconds apart
                # and the difference is noise — until the car has been out of
                # coverage, when a change made underground is only reported on
                # reconnect and arrives looking like a change made just now.
                # Without both, a gear shifted to Park at 17:39 and heard at
                # 17:50 is indistinguishable from one shifted at 17:50, and a
                # trip's end is eleven minutes wrong with nothing to show it.
                new_modes.append({
                    "ts": (sync_mod._dt(ts).isoformat(timespec="seconds")
                           if ts else None),
                    "seen": now.isoformat(timespec="seconds"),
                    "lag_sec": round(now.timestamp() - sync_mod._dt(ts).timestamp())
                    if ts else None,
                    "vin": vin, "field": key,
                    "from": car.get(key), "to": reported[key],
                    # An older record than the composite already holds. Its
                    # value is not adopted — that is what stops a replay
                    # rewinding the car — but the fact that the car reported
                    # it, and when, is exactly what a late-reported change
                    # looks like, and dropping it here made lag_sec incapable
                    # of ever being anything but nothing.
                    **({"stale": True} if stale else {}),
                })
        car.update(fields)
        # When the car last said each of these, so a value that cannot be true
        # any more can be told from a current one: a gear (see sync._shift_of),
        # and the charger type, which the car never clears after unplugging
        # (see sync._note_charger).
        # And the car's place: a trip's end read from a place minutes old was
        # put back near its start (see sync._fresh_fix).
        # And the two climate readings: whichever came last says whether
        # climate runs (sync._climate_on), on the stored path as on Live.
        timed = ("Gear", "VehicleSpeed", "FastChargerType", "FastChargerPresent", "Location",
                 "HvacPower", "HvacFanSpeed")
        if ts and not stale and any(k in fields for k in timed):
            kt = car.get("_kt") if isinstance(car.get("_kt"), dict) else {}
            for k in timed:
                if k in fields:
                    kt[k] = ts
            car["_kt"] = kt
        if ts >= composite_ts and record.get("created_at"):
            car["_ts"] = record["created_at"]
        # Step the shadow machine on every record, not once per batch: the
        # batch is an artefact of how the bridge groups posts, and a trip
        # boundary that fell inside one would be rounded to its edge.
        # Sentry. Polling could never see this — vehicle_data reports a bare
        # on/off boolean, which is why the app's own note says the alarm state
        # is not visible in the API. It is visible here, as a transition.
        #
        # Panic is unthrottled beyond the flicker cooldown in _sentry_alert
        # itself — an alarm actually going off must never wait to be
        # confirmed. Aware goes through _sentry_aware_confirmed first: see
        # settings.sentry_aware_confirm_sec for why a passer-by and someone
        # actually at the car report the identical state and only differ in
        # how long it holds.
        now_sentry = car.get("SentryMode")
        if now_sentry == "SentryModeStatePanic":
            if now_sentry != was_sentry:
                _sentry_alert(session, vin, now_sentry, SENTRY_ALERT[now_sentry], car)
        elif now_sentry == "SentryModeStateAware":
            if ts and _sentry_aware_confirmed(session, vin, now_sentry, was_sentry,
                                              ts, settings.sentry_aware_confirm_sec):
                _sentry_alert(session, vin, now_sentry, SENTRY_ALERT[now_sentry], car)
        else:
            _sentry_aware_confirmed(session, vin, now_sentry, was_sentry,
                                    ts or 0.0, settings.sentry_aware_confirm_sec)

        ts = _telemetry_ts(record.get("created_at"))
        if ts:
            snap = sync_mod.snapshot_from_telemetry(car, ts)
            # Whether THIS record carried the odometer. The composite carries
            # the last value forward, and after a night asleep that is the
            # previous arrival, not where the car stands now.
            if "Odometer" in reported and not stale:
                snap["odo_fresh"] = True
            # And the speed: the composite carries the last one forward, so a
            # record that brings only the shift to P still reads the speed of
            # a moment before (sync.advance_shadow, moved_since_odo).
            if "VehicleSpeed" in reported and not stale:
                snap["speed_fresh"] = True
            # Likewise the displayed %: the charge capacity measure pairs it
            # with the energy at the same record (sync.advance_charge).
            if "BatteryLevel" in reported and not stale:
                snap["level_fresh"] = True
            # Newest wins, and a replay cannot displace it: a buffered record
            # arriving late still describes an older state of the car.
            seen = last_snaps.get(vin)
            if seen is None or ts >= seen["ts"]:
                last_snaps[vin] = snap
            shadow = shadows.setdefault(vin, {})
            # Charges run on their own machine. A charge is not a trip with
            # the sign flipped: it opens on a state the car reports directly,
            # has no distance, and its whole purpose is to hold three energy
            # figures side by side — so sharing the trip machine would mean
            # one set of thresholds serving two jobs badly.
            finished_charge = sync_mod.advance_charge(
                charge_shadows.setdefault(vin, {}), snap)
            if finished_charge:
                finished_charge["vin"] = vin
                new_charges.append(finished_charge)
                charged += 1
            end_level = charge_shadows[vin].pop("end_level", None)
            if end_level:
                end_levels.append(end_level)
            was_open = bool(shadow.get("open"))
            finished = sync_mod.advance_shadow(shadow, snap)
            for machine in (shadow, charge_shadows[vin]):
                if arrived - ts > sync_mod.SHADOW_QUIET_SEC:
                    machine["catch"] = round(arrived)   # see sync.catching_up
                else:
                    machine.pop("catch", None)
            if finished:
                finished["vin"] = vin
                # The trip before this one, if it ended in silence, may be
                # short by whatever the car drove after its last record. This
                # trip's opening odometer is the first reading taken since,
                # so it measures that ground.
                if _append_trip(load_trips(), finished, session=session, via="close-live"):
                    recovered += 1
                if finished.get("end_ts") is not None:
                    trip_ends[vin] = [finished["end_ts"], finished.get("end_odo_km")]
                closed += 1
            # And again the moment a trip OPENS, not only when it closes.
            # The opening odometer is the whole input to the correction, so
            # waiting for the journey to finish leaves the previous trip
            # recorded short for its entire duration — knowably short, with
            # the number needed to fix it already in hand. Someone reading
            # the dashboard in that window gets an answer this app could
            # already have corrected.
            #
            # Safe to do before the trip is real. The gap is ground the car
            # demonstrably covered, whether or not the movement now starting
            # turns into a trip of its own — and if this same pair reaches
            # _append_trip later, it finds the odometers already meeting and
            # takes nothing.
            opening = shadow.get("open")
            if opening and not was_open and opening.get("odo_km"):
                previous = next((t for t in reversed(load_trips())
                                 if t.get("vin") == vin), None)
                # With the parked reading, when there is one: without it a
                # gap is split as blind, and a car seen resting did not
                # arrive blind.
                rested = (_rested_odo_between(session, vin, previous.get("end_ts"),
                                              opening.get("ts"))
                          if previous is not None else None)
                if previous is not None and sync_mod.recover_sleep_gap(
                        previous, {"start_odo_km": opening["odo_km"],
                                   "parked_odo": opening.get("parked_odo")},
                        rested_odo_km=rested, via="open"):
                    recovered += 1
            elif not shadow.get("open"):
                # No trip is running, so this record may be the arrival of the
                # last one turning up late — the normal case for a car that
                # parks out of coverage and replays on reconnect.
                #
                # Only the most recent trip, and never one behind it. An older
                # trip's end is bounded by the start of the trip that followed
                # it, so a reading that reaches past it is not that trip's
                # arrival: it is ground the next trip already covers. Trying
                # them in turn did exactly that — a reading was refused by the
                # newest trip for adding nothing, then accepted by the one
                # before, which swallowed the newer trip whole and counted its
                # distance twice.
                # Loaded only when the index says the newest trip ended close
                # enough before this reading for amend_closed_trip to take it
                # — its own window test, applied to one number instead of to
                # the whole store. No index entry: load and let it decide.
                #
                # And only when the odometer moved past the trip's end. A car
                # left awake in the carpark posts every few seconds for the
                # whole window, and each of those batches loaded the store to
                # learn that it had not — see _trip_ends.
                end, end_odo = _trip_end_entry(trip_ends.get(vin))
                odo = snap.get("odo_km")
                reach = (trips_box["list"] is not None or end is None
                         or (0.0 <= float(snap.get("ts") or 0.0) - float(end)
                             <= sync_mod.SHADOW_TAIL_SEC
                             and odo is not None
                             and (end_odo is None
                                  or 0.0 < round(float(odo) - float(end_odo), 3)
                                  <= sync_mod.SHADOW_TAIL_MAX_KM)))
                newest_trip = next((t for t in reversed(load_trips())
                                    if t.get("vin") == vin), None) if reach else None
                if newest_trip is not None and sync_mod.amend_closed_trip(
                        newest_trip, snap):
                    amended += 1

    # Only what actually moved. Not to avoid the UPDATE — SQLAlchemy already
    # emits none when the value is unchanged, verified against the engine log
    # — but to avoid the SELECT and the COMMIT that go with it. state.put
    # reads the row and commits, so each call is a round trip whether or not
    # anything changed, and three of these five change only when something
    # happens: a trip closes, the car changes its mind, the stream goes
    # quiet. A parked car posts a batch every twenty seconds, around 1,700 a
    # day, and none of those are true for hours at a time.
    #
    # Comparing the serialised form rather than keeping a dirty flag: the
    # flag is what goes wrong later, when a new code path mutates one of
    # these and forgets to set it. A blob that did not change cannot be
    # written by accident this way, and one that did cannot be skipped.
    settings = get_settings()
    for vin, snap in last_snaps.items():
        if _telemetry_battery_reading(session, vin, snap):
            readings_written += 1
        vehicle = session.scalars(select(Vehicle).where(Vehicle.vin == vin)).first()
        if vehicle is None:
            continue
        # The three parked-car alerts, and the status the dashboard reads on
        # page load. Both were polling's alone; both stop working at a
        # four-hourly tick. Given the shadow machines' own notion of whether a
        # trip or charge is open, so "parked" here means the same thing it
        # means to the rest of the stream.
        _evaluate_alerts(session, vehicle, vin, snap,
                         (shadows.get(vin) or {}).get("open"),
                         (charge_shadows.get(vin) or {}).get("open"),
                         settings)
        _save_last_status(
            session, vin,
            status=("driving" if (snap.get("speed_kmh") or 0) > 0
                    else "charging" if snap.get("charging") else "online"),
            ts=float(snap["ts"]),
            soc=(snap.get("battery_level")
                 if snap.get("battery_level") is not None else snap.get("soc")),
            odo_km=round(snap.get("odo_km") or 0.0, 1),
            speed_kmh=snap.get("speed_kmh"),
            # Named for where it came from. A record arriving IS the car
            # talking, which is a stronger statement than a poll that found it
            # awake — and it is the difference between "asleep" and "the cron
            # has not looked recently", which the dashboard's staleness flag
            # could not previously tell apart.
            note="Streaming from the car.", source="telemetry")

    def put_if_changed(key: str, value: str, was: str | None) -> None:
        if value != (was or ""):
            state.put(session, key, value)

    def append_store(key: str, new: list, cap: int, guarded: bool = False) -> None:
        # Read-extend-write, and only when there is something to add. A
        # guarded store that will not parse is left as it is — corrupt and
        # inspectable — rather than replaced by this batch alone; the two
        # unguarded ones fall back to empty, as they always did.
        if not new:
            return
        raw = state.get(session, key)
        try:
            old = _json.loads(raw or "[]") or []
        except ValueError:
            if guarded:
                unreadable.append(key_names[key])
                return
            old = []
        state.put(session, key, _json.dumps((old + new)[-cap:]))

    key_names = {state.TELEMETRY_CHARGES_KEY: "charges"}
    append_store(state.TELEMETRY_GAPS_KEY, new_gaps, TELEMETRY_GAPS_MAX)
    if new_modes:
        # Into the small tail, folded into the log only once it has grown —
        # see state.TELEMETRY_MODES_TAIL_KEY.
        try:
            tail = _json.loads(state.get(session, state.TELEMETRY_MODES_TAIL_KEY)
                               or "[]") or []
        except ValueError:
            tail = []
        tail = (tail + new_modes)[-TELEMETRY_MODES_MAX:]
        if len(tail) >= TELEMETRY_MODES_FOLD:
            append_store(state.TELEMETRY_MODES_KEY, tail, TELEMETRY_MODES_MAX)
            tail = []
        state.put(session, state.TELEMETRY_MODES_TAIL_KEY, _json.dumps(tail))
    state.put(session, state.TELEMETRY_LATEST_KEY, _json.dumps(latest))
    state.put(session, state.TELEMETRY_SHADOW_KEY, _json.dumps(shadows))
    _live_align_to_shadows(shadows)
    trips_written = False
    if trips_box["list"] is not None and "trips" not in unreadable:
        value = _json.dumps(trips_box["list"][-TELEMETRY_TRIPS_MAX:])
        if value != (trips_box["raw"] or ""):
            _put_trips(session, trips_box["list"][-TELEMETRY_TRIPS_MAX:])
            trips_written = True
    if new_charges:
        checked.add("charges")
    pending_levels = _apply_charge_end_levels(new_charges, end_levels)
    append_store(state.TELEMETRY_CHARGES_KEY, new_charges, TELEMETRY_TRIPS_MAX,
                 guarded=True)
    if pending_levels:
        # Usually a batch or two after the charge itself, so already stored.
        try:
            stored = _json.loads(
                state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
        except ValueError:
            stored = None
        if (stored is not None
                and len(_apply_charge_end_levels(stored, pending_levels)) < len(pending_levels)):
            state.put(session, state.TELEMETRY_CHARGES_KEY, _json.dumps(stored))
    if unreadable:
        # Said once, and not per batch: a parked car posts one every twenty
        # seconds, and an alert that repeats three thousand times a day is an
        # alert nobody reads.
        flagged = state.get(session, state.STORE_UNREADABLE_KEY)
        if not flagged:
            # WHICH stores, not just "1": most batches read neither store now,
            # so the flag can only be cleared by a batch that read back the
            # very store that was broken — see the branch below.
            state.put(session, state.STORE_UNREADABLE_KEY, ",".join(sorted(set(unreadable))))
            session.commit()
            notifications.notify(
                session, "A telemetry store cannot be read",
                f"{' and '.join(unreadable)} would not parse, so it is being "
                "left untouched rather than overwritten with this batch "
                "alone. Streaming continues; the shadow record of finished "
                "journeys is not being updated.",
                tag="store-unreadable")
    elif (flagged := state.get(session, state.STORE_UNREADABLE_KEY)):
        # Cleared by a batch that read back the store(s) that were broken and
        # found them sound. A batch that never read them — most of them, now —
        # has no business declaring them fixed. "1" is the older form of the
        # flag, which did not say which store; it meant either.
        broken = ({"trips", "charges"} if flagged == "1"
                  else set(flagged.split(",")))
        if broken <= checked or (flagged == "1" and checked):
            state.put(session, state.STORE_UNREADABLE_KEY, "")
    put_if_changed(state.TELEMETRY_CHARGE_SHADOW_KEY,
                   _json.dumps(charge_shadows), stored_charge_shadows)

    # A closed trip belongs on the dashboard now, not at the next cron tick.
    #
    # Promotion has only ever run from /api/sync, which was invisible at a
    # one-minute cron and is not at thirty minutes: a journey that ended
    # fourteen minutes ago simply was not there. At the four-hourly watchdog
    # this migration is heading for, it would be missing for most of the day.
    # The stream knows the moment a trip closes, so that is where the row
    # should be written.
    #
    # Attempted on every batch. This used to run only when the batch itself
    # closed a trip, to avoid ~1,700 runs a day writing nothing — but the saving
    # was one state read, and the cost was that a promotion which failed once
    # was never retried, because every later batch skipped the code that would
    # have fixed it. _promote_shadow_trips returns immediately on an empty
    # staging area, so the ordinary path is that one read.
    #
    # Capped exactly as the sync path is. Automatic promotion is what put 183
    # journeys that never happened into this database — a float identity that
    # could not recognise its own rows — and while that cause is long fixed,
    # an unattended write to real records earns a limit on how wrong it can
    # go in one run.
    promoted = 0
    charges_promoted = 0
    if charged:
        # Charges the same way, and for the same reason: a session that has
        # finished belongs in the history now. Nothing automatic has ever
        # promoted these — only the manual endpoint — so a charge recorded by
        # the stream simply sat in the shadow store until someone asked for
        # it. That was survivable while polling recorded every session; it
        # will not be once polling stops writing.
        try:
            charges_promoted = sum(
                1 for c in _promote_shadow_charges(
                    session, apply=True, max_add=PROMOTE_AUTO_MAX_ADD)
                if c.get("action") == "add")
        except Exception:  # noqa: BLE001 — never let this reject the batch
            # Rolled back, not just swallowed. On Postgres a failed statement
            # aborts the whole transaction, so everything after this in the
            # request fails too unless the session is reset — and the drives
            # table now has a unique constraint that can raise here when two
            # promotions race.
            session.rollback()
            charges_promoted = 0
    # Not gated on whether THIS batch closed a trip.
    #
    # Gating it on ``closed`` was the same mistake the summary path already
    # fixed: it makes whichever call closed a journey the only call allowed to
    # carry it across, so a promotion that fails once is never retried by a
    # later batch. It stays staged, the dashboard looks like a car nobody
    # drove, and every subsequent batch skips the code that would fix it.
    #
    # NOT cheap on the ordinary path the way it looks. TELEMETRY_TRIPS_KEY is
    # a capped rolling buffer of every trip ever closed, not a staging area
    # that empties once promoted, so it is essentially never "[]" once the
    # first trip ever closed — the one-state-read early return almost never
    # fires, and every other batch runs the real Vehicle/Drive re-select.
    # Scoped to PROMOTE_INGEST_RECENT_DAYS rather than PROMOTE_MAX_DAYS for
    # exactly that reason: this call's job is a trip that closed moments ago,
    # so it does not need a week of drives to check against, and the full
    # depth still runs from /api/sync and from summary() (see their own call
    # sites) to catch anything this narrower window is too recent to reach.
    #
    # It does NOT make the cron unnecessary. A trip closed by the settle
    # TIMEOUT — a car that parks and goes quiet — is closed by no batch at all,
    # because there are no more batches; that one still waits for a sync tick
    # or a dashboard load to settle it.
    #
    # Attempted when there is something new to carry — this batch changed the
    # trips store — or when the last attempt anywhere did not land: a failure
    # (PROMOTE_FAIL_KEY) or a refusal (PROMOTE_REFUSED_KEY). That keeps the
    # retry property the paragraph above is about, without reading the whole
    # trips store on every batch that changed nothing. The full, unconditional
    # sweep still runs from /api/sync and summary().
    retry = (bool(state.get(session, state.PROMOTE_FAIL_KEY))
             or state.get(session, state.PROMOTE_REFUSED_KEY) == "1")
    # Or when Live has just finished a drive: its power-summed energy goes to
    # the saved trip on the next promotion, and Live usually finishes a little
    # after the stored trip closed, so waiting for the next trip or the
    # six-hourly sweep left the trip on its stored figure for hours
    # (4 November, #3313: 1.54 kWh saved against Live's and the car's 1.46).
    if trips_written or retry or _LIVE_DONE:
        try:
            # Only the rows actually written. len() counted a refusal as a
            # promotion, so the one number that says the journeys did NOT
            # land reported that one had.
            promoted = sum(
                1 for c in _promote_shadow_trips(
                    session, apply=True, max_add=PROMOTE_AUTO_MAX_ADD,
                    days=PROMOTE_INGEST_RECENT_DAYS)
                if c.get("action") in ("add", "correct"))
            _record_promote_result(session, "ingest", None)
        except Exception as exc:  # noqa: BLE001 — never let this reject the batch
            # The records are already stored. A promotion that fails costs a
            # late dashboard row, which the next sync tick will write; losing
            # the batch would cost the journey itself. Rolled back so the rest
            # of this request still has a usable session — a race against the
            # drives unique constraint lands here.
            session.rollback()
            _record_promote_result(session, "ingest", exc)
            promoted = 0

    try:
        seen = _json.loads(state.get(session, state.TELEMETRY_SEEN_KEY) or "{}") or {}
    except ValueError:
        seen = {}
    seen["first"] = seen.get("first") or now.isoformat(timespec="seconds")
    seen["last"] = now.isoformat(timespec="seconds")
    seen["last_record_ts_by_vin"] = last_seen_by_vin
    # A single figure across all cars, from before this was per-VIN. Nothing
    # has written it since, so it sat in every response reading thirteen
    # hours stale beside the per-VIN value that was correct. An answer that
    # is wrong is worse than no answer.
    seen.pop("last_record_ts", None)
    seen["batches"] = int(seen.get("batches") or 0) + 1
    seen["records"] = int(seen.get("records") or 0) + len(kept)
    state.put(session, state.TELEMETRY_SEEN_KEY, _json.dumps(seen))
    # The Live stream's drive samples since the last batch, for the trips'
    # deep dive (committed here; on failure they wait for the next batch).
    _trace_flush(session)

    return {"accepted": len(kept), "buffered": len(buffered),
            # Readings that arrived after their trip had been closed and were
            # folded into its ending rather than dropped.
            "amended_tails": amended, "recovered_gaps": recovered,
            # BatteryReading rows the stream wrote. Polling was the only thing
            # that ever wrote these, and four dashboard figures read them.
            "battery_readings": readings_written,
            # Trips that closed in this batch, and drive rows written for
            # them without waiting for the cron.
            "closed_trips": closed, "promoted": promoted,
            "closed_charges": charged, "charges_promoted": charges_promoted,
            "seen": seen}


# Which of the three configured sets a field list corresponds to. The script
# that configures the car has to know this to avoid re-sending a smaller set
# than the car already has, and it cannot work it out from its own local state
# — that state is a file on one VM, and VMs get rebuilt.
TELEMETRY_LEVEL_MARKERS = ((3, "FdWindow"), (2, "BMSState"))


@router.get("/telemetry/config")
def telemetry_config(session: Session = Depends(get_session)):
    """What the CAR is holding, as against what has arrived from it.

    /api/telemetry/fields reports fields that have actually been received, and
    on its own that is ambiguous: Fleet Telemetry transmits a field when it
    CHANGES, so one that has not arrived may be missing from the car's
    configuration, or may simply not have moved since the configuration
    landed. ACChargingEnergyIn does not move unless the car is charging;
    DCChargingPower does not move unless a DC charger is delivering.

    This asks Tesla instead. ``synced`` is the car's own acknowledgement, and
    the field list is what it is holding. Read the two endpoints together:
    configured-and-synced but not arriving means the field is quiet, which is
    ordinary; not configured means the send did not take, which is not.
    """
    vehicle = _first_vehicle(session)
    if vehicle is None:
        return {"error": "no vehicle linked"}
    import json as _json

    from ..tesla_client import TeslaClient

    token = state.active_token(session)
    if not token:
        return {"error": "no Tesla token — the app is not linked"}
    client = TeslaClient(token, state.active_base_url(session))
    try:
        raw = client.telemetry_config(vehicle.vin)
    except httpx.HTTPStatusError as exc:
        return {"error": f"Tesla returned {exc.response.status_code}",
                "detail": exc.response.text[:400]}
    except httpx.RequestError as exc:
        return {"error": f"could not reach Tesla: {exc}"}
    # TeslaClient._get already strips Tesla's "response" envelope, so what
    # comes back here IS the body: {"synced": ..., "config": {"fields": ...}}.
    # Reaching for .response again found nothing and reported a configured car
    # as unconfigured. The unwrap is tolerated a second time rather than
    # assumed absent, because one of these two layers doing it is a detail of
    # the client that this endpoint should not depend on.
    body = raw if isinstance(raw, dict) else {}
    if isinstance(body.get("response"), dict):
        body = body["response"]
    config = body.get("config") or {}
    fields = sorted((config.get("fields") or {}).keys())
    arrived = set(telemetry_fields(session)["fields"])
    # Live-only fields (pack voltage and current) never reach the database by
    # design, so the stored evidence above can never show them; the live
    # page's memory can, for as long as this process has been up.
    arrived |= {k for car in _LIVE_MEM.values() for k in car if k in LIVE_ONLY_FIELDS}
    if not fields:
        # Nothing readable. Reporting every arriving field as "unconfigured"
        # here would be worse than saying nothing: the car is plainly
        # configured — it is streaming — so the fault is in reading the
        # answer, and a diagnostic that blames the car for it is a diagnostic
        # that sends someone to reconfigure a car that is working.
        return {
            "error": "could not find a field list in Tesla's response",
            "synced": body.get("synced"),
            "arriving_now": len(arrived),
            "note": ("The car IS configured if fields are arriving — see "
                     "/api/telemetry/fields. This endpoint could not read the "
                     "configuration back, which is a separate problem."),
            "raw": _json.dumps(raw)[:1200],
        }
    return {
        "synced": body.get("synced"),
        "count": len(fields),
        "hostname": config.get("hostname"),
        # Configured on the car and nothing has arrived from it. Ordinary for
        # anything that has not changed since the configuration landed — a
        # lifetime charge counter on a car that has not charged, a DC power
        # reading on a car that has not supercharged.
        "configured_but_quiet": sorted(f for f in fields if f not in arrived and f not in LIVE_ONLY_FIELDS),
        # Live-only fields are never stored, so only this process's memory can
        # show them, and the car sends most of them only on a change (the
        # route when it changes, the heading when the car turns). Not seen
        # since the last restart is ordinary for a parked car.
        "live_only_not_seen_since_restart": sorted(f for f in fields if f not in arrived and f in LIVE_ONLY_FIELDS),
        # Arriving without being configured. Should be empty; anything here
        # means this endpoint and the stream disagree about what the car has.
        "arriving_unconfigured": sorted(f for f in arrived if f not in fields),
        "fields": fields,
        # What the car was actually told, per field, so a changed interval can
        # be confirmed as having landed rather than assumed from the script.
        "intervals": {
            name: (spec.get("interval_seconds") if isinstance(spec, dict) else None)
            for name, spec in sorted((config.get("fields") or {}).items())},
        # Fields the car resends every so many seconds even unchanged
        # (resend_interval_seconds; HvacFanSpeed), as the car holds them.
        "resend": {
            name: spec.get("resend_interval_seconds")
            for name, spec in sorted((config.get("fields") or {}).items())
            if isinstance(spec, dict) and spec.get("resend_interval_seconds")},
    }


@router.get("/telemetry/fields")
def telemetry_fields(session: Session = Depends(get_session)):
    """Field NAMES the car has actually been streaming, and the set they imply.

    Names only — no values. /api/telemetry/recent already returns the records
    themselves, but this is read by a shell script on the receiver box holding
    the sync key, and that key should not be a way to read the car's location
    out of the app. The names answer the question being asked ("which set does
    this car have") and nothing else.

    ``level`` is 3, 2 or 1 by the highest marker field present. Sets are
    cumulative, so the marker for the largest set present settles it.
    """
    import json as _json

    try:
        buffered = _json.loads(state.get(session, state.TELEMETRY_RAW_KEY) or "[]") or []
    except ValueError:
        buffered = []
    try:
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        latest = {}

    names: set[str] = set()
    for record in buffered:
        names.update((record.get("fields") or {}).keys())
    # The composite as well as the buffer. The buffer holds only the most
    # recent records, and a field that changes rarely — BMSState on a parked
    # car, the window fields on a car nobody has opened — can be absent from
    # it while the car is streaming it perfectly well. Reading the buffer
    # alone would call that a downgrade and refuse a correct configuration.
    for car in latest.values():
        if isinstance(car, dict):
            names.update(car.keys())
    # The composite carries bookkeeping of its own alongside the car's fields
    # — _ts, the timestamp of the record each composite was last folded from.
    # Those are not things the car streams, and listing them both misreports
    # the set and inflates the count.
    names = {n for n in names if not n.startswith("_")}

    level = 1
    for value, marker in TELEMETRY_LEVEL_MARKERS:
        if marker in names:
            level = value
            break
    return {"fields": sorted(names), "count": len(names), "level": level}


@router.get("/telemetry/recent")
def telemetry_recent(
    limit: int = Query(TELEMETRY_RAW_MAX, ge=1, le=TELEMETRY_RAW_MAX),
    keys_only: bool = Query(False),
    session: Session = Depends(get_session),
):
    """What the car has actually streamed, newest last.

    ``keys_only`` answers the first question worth asking — which fields is
    the car sending at all — without the volume of their values.
    """
    import json as _json

    try:
        buffered = _json.loads(state.get(session, state.TELEMETRY_RAW_KEY) or "[]") or []
    except ValueError:
        buffered = []
    try:
        seen = _json.loads(state.get(session, state.TELEMETRY_SEEN_KEY) or "{}") or {}
    except ValueError:
        seen = {}

    fields: dict[str, Any] = {}
    for record in buffered:
        for key, value in (record.get("fields") or {}).items():
            fields.setdefault(key, {"count": 0, "sample": value})
            fields[key]["count"] += 1
            fields[key]["sample"] = value  # most recent wins

    # The derived snapshot, alongside the raw fields it came from. Shown
    # rather than acted on: this is how the mapping gets checked against a
    # real car before anything downstream is allowed to depend on it.
    try:
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        latest = {}
    # Fold the buffer on top of the stored composite. The composite alone is
    # only as old as the code that started keeping it, and the buffer alone
    # loses fields that aged out of it — together they answer "what is the
    # latest the car has said about each field" in both directions.
    latest = {vin: dict(car) for vin, car in latest.items()}
    for record in buffered:
        car = latest.setdefault(record.get("vin") or "unknown", {})
        car.update({k: v for k, v in (record.get("fields") or {}).items()
                    if v is not None})
        if record.get("created_at"):
            car["_ts"] = record["created_at"]

    snapshots = {}
    for vin, car in latest.items():
        car = dict(car)
        stamp = car.pop("_ts", None)
        try:
            ts = (datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
                  if stamp else 0.0)
        except ValueError:
            ts = 0.0
        snapshots[vin] = sync_mod.snapshot_from_telemetry(car, ts)

    return {
        "seen": seen or {"note": "nothing received yet"},
        "buffered": len(buffered),
        "fields": dict(sorted(fields.items())),
        "snapshot": snapshots,
        "records": [] if keys_only else buffered[-limit:],
    }


@router.get("/fleet-token")
def fleet_token(request: Request, session: Session = Depends(get_session)):
    """Hand the telemetry box a Tesla access token for one configuration call.

    Telling a car to stream requires a payload signed by the virtual key, and
    that key deliberately never leaves the receiver box — so the token has to
    go the other way. This is the narrowest version of that trade I could
    find:

      * the ACCESS token only. The refresh token stays here, so what leaks if
        this key leaks expires by itself in hours rather than lasting until
        someone notices.
      * refreshed first, so the caller gets a full lifetime and never has to
        come back mid-run.
      * the VIN and API base alongside it, because the alternative is the
        caller guessing them, and a configuration sent to the wrong car is
        one of only three a vehicle will accept.

    Guarded by the same key as /api/sync (see main.py). Rotate that key if it
    is ever exposed — with this endpoint in place it is no longer only worth
    a sync tick.
    """
    # The key itself, always — not only when the passcode gate is on. With no
    # APP_PASSCODE the gate lets every request through, and this handed a live
    # Tesla access token to anyone who asked. The only caller is the receiver
    # box, which holds the sync key; without one configured there is no safe
    # way to serve this at all.
    key = get_settings().sync_key.strip()
    given = request.headers.get("x-sync-key") or request.query_params.get("key", "")
    if not key:
        raise HTTPException(403, "Set SYNC_KEY to use this endpoint: it hands out a "
                                 "Tesla access token and must never be open.")
    if not hmac.compare_digest(given, key):
        raise HTTPException(403, "Wrong or missing sync key.")
    token = state.active_token(session)
    if not token:
        raise HTTPException(400, "No linked Tesla account — link your account first.")

    # Refresh when we can. An access token that expires halfway through the
    # configuration call fails in a way that looks like the car refusing it.
    refresh = state.get(session, state.REFRESH_KEY)
    if refresh and auth.oauth_configured():
        try:
            tokens = auth.refresh_tokens(refresh)
            token = tokens["access_token"]
            state.put(session, state.TOKEN_KEY, token)
            if tokens.get("refresh_token"):
                state.put(session, state.REFRESH_KEY, tokens["refresh_token"])
        except (httpx.HTTPError, KeyError):
            pass  # the stored token may still be good; let the caller find out

    return {
        "access_token": token,
        "vin": state.active_vin(session),
        "base_url": state.active_base_url(session),
    }


# The coarsest the car's Consumption panel may be and still judge the climate
# model. Its lines are whole tenths of a percent of the pack, so the rounding
# alone is worth a rate — and on a short enough drive that rate is the whole
# signal. Measured across the trips photographed so far:
#
#   12 min crawl    floor 0.169   measured -0.604   rounding IS the answer
#   22 min highway  floor 0.094   measured +0.163
#   53 min city     floor 0.039   measured +0.332
#   100 min stop-go floor 0.021   measured +0.212
#
# A tenth of a kilowatt is where that stops: the floor then sits under half
# the disagreement being measured, and its contribution to the aggregate
# falls as more trips arrive while the signal does not. It keeps the
# quarter-hour drives — where a highway run and a crawl differ most, which is
# exactly what separates a rate error from a temperature one — and still
# excludes the sub-quarter-hour ones where the car's display is the
# measurement.
CLIMATE_JUDGE_MAX_FLOOR_KW = 0.10


def _totals_significance(diffs: list[float]) -> dict:
    """Whether a run of per-trip differences says anything, or just scatters.

    Size and significance are different questions and the report only
    answered the first. A total can be several percent out because every trip
    is a little high, which is a finding, or because a dozen noisy trips
    happened to land on one side, which is not — and the totals line reads
    identically either way.

    The per-trip differences carry the answer: the mean against its own
    standard error. Under about two, the sum is noise. Reported alongside the
    figures rather than instead of them, because a real 2% error and an
    unproven one are both worth seeing; it is treating the second as the
    first that costs a day.
    """
    n = len(diffs)
    if n < 3:
        return {"kwh_err_verdict": "too few judged trips to say"}
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
    se = math.sqrt(var / n)
    t = (mean / se) if se else 0.0
    return {
        "kwh_bias_kwh_per_trip": round(mean, 3),
        "kwh_bias_stderr": round(se, 3),
        "kwh_bias_t": round(t, 2),
        "kwh_err_verdict": (
            "a real bias" if abs(t) >= 2.0
            else "not distinguishable from noise"),
    }


def _energy_unc_kwh(t: dict) -> float | None:
    """What a shadow trip's energy figure is worth, computed from the trip.

    The larger of EnergyRemaining's 0.02 kWh step and one sampling interval at
    the trip's own average power — see sync.ENERGY_SAMPLE_SEC for what the
    measurement behind that is.

    The interval is the trip's OWN, measured from the gaps between its
    readings and stored when it closed. It is not a property of the app or of
    today's configuration: this figure is computed on read, so a trip
    recorded while the car sampled once a minute must not become six times
    more precise the moment the car is reconfigured. Trips closed before that
    was measured fall back to the constant, which is what this car streamed
    at for all of them.
    """
    energy = t.get("energy_kwh")
    minutes = float(t.get("duration_min") or 0.0)
    if energy is None or minutes <= 0:
        return None
    try:
        sample = float(t.get("energy_sample_sec") or 0.0)
    except (TypeError, ValueError):
        sample = 0.0
    if not sample > 0:
        sample = sync_mod.ENERGY_SAMPLE_SEC
    return round(max(sync_mod.ENERGY_QUANTUM_KWH,
                     abs(float(energy)) * sample / (minutes * 60.0)), 3)


def _compare_row(t: dict, d, t_start, car_by_drive: dict, pct) -> dict:
    """One telemetry trip beside the polled trip it overlaps, and beside
    the car's own figures where those were recorded.

    Split out of telemetry_compare so a record the store cannot read is a
    skipped row with a reason rather than a 500 over the whole report.
    """
    return {
        "telemetry": {
            "start": t["start_time"], "end": t["end_time"],
            "km": t["distance_km"], "kwh": t["energy_kwh"],
            "wh_per_km": t["wh_per_km"], "min": t["duration_min"],
            "odo": None if t.get("start_odo_km") is None else
                   [t.get("start_odo_km"), t.get("end_odo_km")],
            # Present when the arrival was recovered from a replay rather than
            # measured live — the km that would otherwise have been lost.
            "tail_recovered_km": t.get("tail_amended_km"),
            # Metres the car drove after its last record and before its next
            # one, read back off the odometer because it counts up. Present
            # only where the previous trip ended in silence. Distance is
            # measured; the energy beside it is inferred at the trip's own
            # Wh/km, and the duration is not corrected at all.
            "recovered_km": t.get("recovered_km"),
            "recovered_kwh": t.get("recovered_kwh"),
            # What EnergyRemaining's 0.02 kWh step is worth here. A trip
            # whose energy figure is mostly rounding cannot judge anything,
            # and is kept out of the medians below rather than dropped.
            # Derived here, not read off the trip. The stored field is a
            # snapshot of a formula that has already changed once — it was
            # the 0.02 kWh step until the sampling interval turned out to be
            # three times larger — so trips closed before that read 0.02 and
            # trips closed before it existed read nothing at all. Five of
            # eight judged trips had no value and three had the old one,
            # which made the totals' uncertainty band five times too narrow
            # and would have made a coin toss look like a finding.
            #
            # Recomputed from the trip's own energy and duration, every trip
            # is comparable regardless of which version of this app closed
            # it, and the next change to the formula reaches the history for
            # free.
            # The interval that figure was computed from, measured off this
            # trip's own readings when it closed. Reported because the
            # uncertainty alone cannot show the tightening worked: once the
            # sampling term falls under EnergyRemaining's 0.02 kWh step, the
            # step is what gets reported, and 10 seconds and 21 seconds
            # produce the same 0.02. Null on a trip closed before this was
            # measured, which is every trip before 12 September.
            "energy_sample_sec": t.get("energy_sample_sec"),
            "energy_unc_kwh": _energy_unc_kwh(t),
            "energy_unc_pct": None if not t.get("energy_kwh") else round(
                _energy_unc_kwh(t) * 100.0 / abs(t["energy_kwh"]), 1),
            # The same trip's energy read a second way: the difference of a
            # monotonic lifetime counter, which has no 0.02 kWh step of its
            # own. Beside kwh above rather than instead of it — the counter's
            # units are undocumented, and the gap between the two figures is
            # the measurement, not a nuisance to be reconciled away.
            "used_delta": t.get("used_delta"),
            # bms / exit / timeout / stream_lost — how the ending was
            # decided, and so how much the final odometer is worth. See
            # _shadow_close.
            "ended_on": t.get("ended_on"),
            # The temperature the climate model integrates, two ways: the mean
            # across the drive (what it now gets) and the reading at the
            # instant the trip ended (what it got until 12 September).
            #
            # Reported together because the gap between them IS the error the
            # climate scores collected before that date were contaminated by,
            # and it is measurable per trip rather than argued about. An
            # afternoon run ending in a basement and an evening one ending in
            # the open differ here by most of what separates their scores.
            "out_temp": t.get("out_temp"),
            "out_temp_end": t.get("out_temp_end"),
            # What that difference was worth, in kW, to the model itself — not
            # 0.08 per degree, which would be wrong. The model is
            # abs(t - 22) and clamped at CLIMATE_MAX_KW, so two readings two
            # degrees apart either side of 22 cost nothing, and two in the
            # clamp cost nothing either. Evaluating the real function over one
            # hour returns its kW directly and cannot drift from it.
            "out_temp_bias_kw": (
                None if t.get("out_temp") is None or t.get("out_temp_end") is None
                else round(sync_mod.climate_kwh(60.0, t["out_temp"], 1.0)
                           - sync_mod.climate_kwh(60.0, t["out_temp_end"], 1.0), 3)),
        },
        # The drive row this streamed trip became, named only so a finding
        # here can be looked up. Its figures are not reported: they ARE the
        # telemetry figures once promotion has run, and printing them beside
        # would be telemetry scored against itself.
        "drive_id": None if not d else d.id,
        "car": None if not d or d.id not in car_by_drive else {
            "km": car_by_drive[d.id]["km"],
            "kwh": round(car_by_drive[d.id]["wh_per_km"]
                         * car_by_drive[d.id]["km"] / 1000.0, 3),
            "wh_per_km": car_by_drive[d.id]["wh_per_km"],
        },
        # Signed error against the car. Negative km means that source
        # recorded a shorter trip than the car did — which is what a lost
        # departure or arrival looks like, and it inflates Wh/km by the
        # same proportion.
        "vs_car": None if not d or d.id not in car_by_drive else {
            "telemetry_km_pct": pct(t["distance_km"], car_by_drive[d.id]["km"]),
            "telemetry_whkm_pct": pct(t["wh_per_km"],
                                      car_by_drive[d.id]["wh_per_km"]),
        },
    }


@router.api_route("/telemetry/drop-trips", methods=["GET", "POST"])
@_holding_shadow_lock
def telemetry_drop_trips(
    since: str = Query(..., description="Local ISO datetime, e.g. 2026-09-08T19:00"),
    until: str | None = Query(None, description="Keep trips starting at or after this, e.g. 2026-09-08T21:00"),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Delete shadow trips recorded from ``since`` onwards (and, with ``until``,
    only those starting before it).

    ``until`` exists for a hand repair: the trips deleted from the history by
    hand are still here, and the promoter reads that as trips it has yet to
    write — it would add them back, and the cap on unattended additions
    refuses the whole run, newer trips included.
    
    Shadow trips are a derived record, rebuilt from what the car streams, and
    a bug in the code that closes them can therefore write a batch of trips
    that never happened — as one did: a clock eight hours out closed the open
    trip on every sync tick, and one evening's driving landed as eleven
    one-minute fragments. Nothing recomputes them, so they sit in the
    comparison poisoning its medians until removed by hand.

    Deliberately narrow. It takes a boundary and deletes forward from it, so
    the trips it removes are the ones the operator can see in the comparison
    and has decided are wrong. It cannot alter a trip, cannot touch the polled
    history, and previews unless asked to apply — GET without apply=true
    reports exactly what would go.
    """
    import json as _json

    try:
        cutoff = datetime.fromisoformat(since)
        stop = datetime.fromisoformat(until) if until else None
    except ValueError:
        raise HTTPException(422, f"{since!r} / {until!r} must be ISO datetimes "
                                 f"like 2026-09-08T19:00") from None

    try:
        trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        raise HTTPException(500, "The stored trips are not readable JSON.")

    def starts_at(trip: dict) -> datetime | None:
        try:
            return sync_mod._dt(float(trip["start_ts"]))
        except (KeyError, TypeError, ValueError, OSError):
            return None

    doomed, kept = [], []
    for trip in trips:
        at = starts_at(trip)
        # A trip whose start cannot be read is kept: this deletes by a
        # boundary, and one that cannot be placed against that boundary has
        # not been shown to be on the wrong side of it.
        hit = at is not None and at >= cutoff and (stop is None or at < stop)
        (doomed if hit else kept).append(trip)

    listing = [{"start": t.get("start_time"), "end": t.get("end_time"),
                "km": t.get("distance_km"), "min": t.get("duration_min")}
               for t in doomed]
    if not apply:
        return {"would_drop": len(doomed), "would_keep": len(kept),
                "trips": listing,
                "how": "Add &apply=true to this URL to delete them."}

    _put_trips(session, kept)
    session.commit()
    return {"dropped": len(doomed), "kept": len(kept), "trips": listing}


@router.api_route("/fold-p-wait", methods=["GET", "POST"])
def fold_p_wait(
    drive_id: int | None = Query(None),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Bring trips recorded from 1 to 10 October under today's P-wait rule.

    Those trips kept the energy of a wait in P outside the trip
    (``p_wait_kwh``); since 10 October it is part of the trip. This adds it
    back to the trip's energy and Wh/km and clears ``p_wait_kwh``, on the
    stored streamed trip as well as the drive row, so a re-promotion cannot
    put the old figure back. The since-charge and park books are unchanged:
    they already added the wait, and now find it inside the trip instead.

    One trip with ``drive_id``, otherwise every trip that still has one.
    Dry run by default; ``apply=true`` writes.
    """
    import json as _json

    q = select(Drive).where(Drive.p_wait_kwh.is_not(None), Drive.p_wait_kwh > 0)
    if drive_id is not None:
        q = q.where(Drive.id == drive_id)
    rows = session.scalars(q.order_by(Drive.start_time)).all()
    try:
        trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        raise HTTPException(500, "The stored trips are not readable JSON.")
    by_start = {int(float(t["start_ts"])): t for t in trips if t.get("start_ts") is not None}

    changes = []
    for d in rows:
        wait = float(d.p_wait_kwh)
        new_kwh = round(float(d.energy_used_kwh or 0.0) + wait, 3)
        new_whkm = (round(new_kwh * 1000.0 / d.distance_km, 1)
                    if d.distance_km else None)
        changes.append({"drive_id": d.id, "start": d.start_time.isoformat(timespec="minutes"),
                        "p_wait_min": d.p_wait_min, "p_wait_kwh": round(wait, 3),
                        "kwh": [round(float(d.energy_used_kwh or 0.0), 3), new_kwh],
                        "wh_per_km": [round(float(d.energy_used_kwh or 0.0) * 1000.0
                                            / d.distance_km, 1) if d.distance_km else None,
                                      new_whkm]})
        if not apply:
            continue
        d.energy_used_kwh = new_kwh
        d.p_wait_kwh = None
        t = by_start.get(int(d.shadow_start_ts)) if d.shadow_start_ts else None
        if t is not None and t.get("p_wait_kwh"):
            t["energy_kwh"] = round(float(t.get("energy_kwh") or 0.0)
                                    + float(t["p_wait_kwh"]), 3)
            km = float(t.get("distance_km") or 0.0)
            t["wh_per_km"] = round(t["energy_kwh"] * 1000.0 / km, 1) if km > 0 else None
            t["p_wait_kwh"] = None
    if not apply:
        return {"would_fold": len(changes), "trips": changes,
                "how": "Add &apply=true to this address to apply them."}
    if changes:
        _put_trips(session, trips)
    session.commit()
    return {"folded": len(changes), "trips": changes}


@router.api_route("/telemetry/recover-gaps", methods=["GET", "POST"])
@_holding_shadow_lock
def telemetry_recover_gaps(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Apply sleep-gap recovery to trips already in the store.

    The correction runs when a trip closes, so it can only ever help journeys
    driven after it was deployed. The one that proved it was needed — 338
    metres rolled into a carpark on the evening of the 9th — was closed
    before the code existed and would stay short for ever, which is the wrong
    answer for the only measurement that demonstrated the fault.

    Same bounds as the live path, because it is the same function: the
    earlier trip must have ended ``stream_lost``, the gap must be under a
    kilometre, and a pair already reconciled finds nothing left to take.
    Previews unless asked to apply.
    """
    import json as _json

    try:
        trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        raise HTTPException(500, "The stored trips are not readable JSON.")

    # Per vehicle, and in order, so "the trip before this one" means the one
    # this car drove before it rather than whichever car spoke last.
    by_vin: dict = {}
    for trip in trips:
        by_vin.setdefault(trip.get("vin"), []).append(trip)

    changed = []
    for run in by_vin.values():
        for previous, nxt in zip(run, run[1:]):
            before = previous.get("distance_km")
            if sync_mod.recover_sleep_gap(previous, nxt, via="backfill"):
                changed.append({
                    "start": previous.get("start_time"),
                    "km": [before, previous.get("distance_km")],
                    "recovered_km": previous.get("recovered_km"),
                    "recovered_kwh": previous.get("recovered_kwh"),
                })

    if not apply:
        # recover_sleep_gap mutated the objects to work out what it would do,
        # and those objects are this request's own parse of the stored JSON.
        # Nothing is written, so the store is untouched either way — but the
        # preview has to say so plainly rather than leave it to be assumed.
        return {"would_recover": len(changed), "trips": changed,
                "note": "Nothing written. Add &apply=true to keep these.",
                "how": "Add &apply=true to this URL to apply them."}

    _put_trips(session, trips)
    session.commit()
    return {"recovered": len(changed), "trips": changed}


@router.api_route("/telemetry/promote", methods=["GET", "POST"])
def telemetry_promote(
    apply: bool = Query(False),
    days: int = Query(PROMOTE_MAX_DAYS, ge=1, le=90),
    session: Session = Depends(get_session),
):
    """Carry streamed trips into the drive history the dashboard reads.

    Previews unless asked to apply, and says for each trip whether it would
    correct a polled row or add one telemetry alone saw. What polling had
    recorded is kept on the row rather than discarded, so the comparison that
    decides which source to believe still has two independent answers to
    compare — and so a row can be put back.
    """
    _settle_shadows(session)
    changed = _promote_shadow_trips(session, apply=apply, days=days)
    if not apply:
        adds = sum(1 for c in changed if c["action"] == "add")
        return {"would_change": len(changed),
                "would_add": adds, "would_correct": len(changed) - adds,
                "vehicles": {v.vin: v.id for v in
                             session.scalars(select(Vehicle)).all() if v.vin},
                "trips": changed,
                "note": "Nothing written. Add &apply=true to carry these across.",
                "how": "Add &apply=true to this URL to apply them."}
    # "changed" now means changed. It used to be the number of trips
    # CONSIDERED: a run over a settled fortnight reported 25 corrections
    # having written nothing at all.
    unchanged = sum(1 for c in changed if c.get("action") == "unchanged")
    return {"changed": len(changed) - unchanged, "unchanged": unchanged,
            "trips": changed}


@router.api_route("/db-maintenance", methods=["GET", "POST"])
def db_maintenance(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Report table bloat, and vacuum it away when asked.

    Measured on the deployed app: a bare SELECT 1 costs 8 ms, while the first
    read of the drives table costs two seconds and returns four rows. The
    curve fit over twenty-five charges takes 0.2 ms. So nothing here is
    slow at arithmetic and nothing is far from its database — the cost is in
    reaching the rows, and the times fall as the request goes on, which is
    what pages being fetched once and then cached looks like.

    Dead tuples are the reason to suspect this app in particular. Postgres
    keeps the old version of every updated row until vacuum removes it, and
    this app updates its state table several times for every batch the
    receiver posts — around 1,700 batches a day, each rewriting JSON blobs.
    The drives table took 183 inserts and 183 deletes in one evening on top
    of that.

    GET reports what the database thinks; POST with apply=true vacuums.
    VACUUM only reclaims space and refreshes statistics — it cannot change a
    row, and it is the one maintenance operation that is safe to run without
    a preview.
    """
    if engine.dialect.name != "postgresql":
        return {"available": False,
                "why": f"nothing to vacuum on {engine.dialect.name}"}

    stats_sql = sa_text("""
        SELECT relname, n_live_tup, n_dead_tup,
               pg_size_pretty(pg_total_relation_size(relid)) AS size,
               last_autovacuum, last_vacuum
        FROM pg_stat_user_tables
        ORDER BY n_dead_tup DESC
    """)
    def _snapshot(conn):
        return [{"table": r[0], "live": r[1], "dead": r[2], "size": r[3],
                 "last_autovacuum": str(r[4]) if r[4] else None,
                 "last_vacuum": str(r[5]) if r[5] else None}
                for r in conn.execute(stats_sql)]

    before = _snapshot(session.connection())
    if not apply:
        return {"tables": before, "vacuumed": False,
                "note": "Add &apply=true to VACUUM ANALYZE these.",
                "how": "POST /api/db-maintenance?apply=true"}

    # Its own connection in autocommit: VACUUM cannot run inside a
    # transaction block, and the request's session is in one.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for row in before:
            conn.execute(sa_text(f'VACUUM (ANALYZE) "{row["table"]}"'))
        after = _snapshot(conn)
    return {"vacuumed": True, "before": before, "after": after}


# What a parked car's pack can lose between a charge and a reading of it:
# about 0.03 kWh an hour here, so a few hours stays well under this.
CHARGE_END_PARKED_KWH = 0.25


@router.api_route("/telemetry/set-charge-end", methods=["GET", "POST"])
def telemetry_set_charge_end(
    start: str = Query(..., description="the charge's start_time, as stored"),
    soc_end: float | None = Query(None, ge=0, le=100, allow_inf_nan=False),
    pair_level: float | None = Query(None, ge=0, le=100, allow_inf_nan=False),
    pair_energy: float | None = Query(None, ge=0, allow_inf_nan=False),
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Set a streamed charge's end % (and closing pair) by hand.

    For putting one back after a bad repair — charge 92 was given 81.49% from
    a reading taken mid-drive. The car's own "charge complete at 85%" is the
    end % to use when nothing better was read; the pair is left alone unless
    given, since it is a measurement and the % on its own is not.
    """
    import json as _json

    try:
        charges = _json.loads(
            state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
    except ValueError:
        return {"applied": False, "why": "the charge store would not read"}
    c = next((x for x in charges if x.get("start_time") == start), None)
    if c is None:
        return {"applied": False, "why": f"no streamed charge started at {start}"}
    was = {"soc_end": c.get("soc_end"), "soc_end_via": c.get("soc_end_via"),
           "level_pair_end": c.get("level_pair_end")}
    new = dict(was)
    if soc_end is not None:
        new["soc_end"], new["soc_end_via"] = round(soc_end, 2), "manual"
    if pair_level is not None and pair_energy is not None:
        new["level_pair_end"] = [pair_level, pair_energy]
    if not apply:
        return {"applied": False, "was": was, "would_be": new}
    c.update(new)
    state.put(session, state.TELEMETRY_CHARGES_KEY, _json.dumps(charges))
    session.commit()
    promoted = _promote_shadow_charges(session, apply=True)
    return {"applied": True, "was": was, "now": new,
            "row": next(({"action": p.get("action"), "corrections": p.get("corrections")}
                         for p in promoted if p.get("start") == start), None)}


# --- Live view, in memory ----------------------------------------------------
# The live page wants the car as it is this second; nothing else does. So the
# newest value of every field is kept in this process, and the live page is
# answered from here alone: it never reads the database, and nothing it shows
# is saved for it. The same records still reach the stored path in the
# bridge's batches, which is where trips, charges and history come from — the
# live page simply does not wait for them. Fields only the live page uses
# (pack voltage and current, for instant power) are kept here only and never
# written anywhere. One worker process serves the app (run.py), so one dict is
# the whole picture; after a restart it refills from the car's next record.
LIVE_ONLY_FIELDS = frozenset({"PackVoltage", "PackCurrent", "BrakePedal", "RouteLine", "GpsHeading"})
# The car's navigation, for the Live page's map. The car sends each of these
# as invalid once the route ends (or none was set), which here clears it,
# where any other field keeps its last reading. RouteLine is the route itself,
# kilobytes of polyline: live-only, never stored.
_LIVE_NAV_KEYS = frozenset({"DestinationName", "DestinationLocation", "OriginLocation",
                            "MinutesToArrival", "MilesToArrival", "RouteLine",
                            "ExpectedEnergyPercentAtTripArrival", "RouteTrafficMinutesDelay"})
_LIVE_LOC_KEYS = frozenset({"Location", "DestinationLocation", "OriginLocation"})
LIVE_NAV_STALE_SEC = 1800     # a destination not refreshed for this long is dropped
_LIVE_MEM: dict[str, dict] = {}
# A drive the live page tracks ends once the car has sat in Park this long:
# the car's own "Current Drive" runs on through a wait in P until it powers
# down, which the stored trip machine allows the same 15 minutes for.
LIVE_TRIP_PARK_END_SEC = sync_mod.PARK_END_MIN * 60.0
# Standing this long, the stored trip closed, the gear still D: a lost P.
LIVE_STALE_GEAR_SEC = 180.0
_LIVE_KEYS = ("ts", "odo_km", "energy_kwh", "soc", "range_km", "battery_level")


def _live_snapshot(car: dict, ts: float) -> dict:
    """snapshot_from_telemetry, with a reading the car has not sent since this
    process started left unknown. The shared builder turns a missing odometer
    into 0.0, which is safe for the stored machine (it never sees a record
    without one) but here would start a drive at 0 km and count the whole
    odometer as its distance."""
    snap = sync_mod.snapshot_from_telemetry(car, ts)
    if car.get("Odometer") is None:
        snap["odo_km"] = None
    # The same for charge and range: 0 here read as "0% · 0 km" on the garage
    # line and the Range page after a restart, until the car next sent them.
    if car.get("Soc") is None:
        snap["soc"] = None
    if car.get("RatedRange") is None:
        snap["range_km"] = None
    # A car in Park is not moving, whatever the last speed it sent was: Tesla
    # may follow the last non-zero reading with an invalid one, which the fold
    # ignores, and the old speed would then hold the drive open and the dial up.
    # Only when the gear is actually known: after a restart it defaults to P,
    # and a car already rolling must not read as stopped.
    if car.get("Gear") is not None and (snap.get("shift") or "P") == "P":
        snap["speed_kmh"] = 0.0
    return snap


_LIVE_LOCK = threading.Lock()
_LIVE_ARRIVED: dict[str, float] = {}   # vin -> wall time of the last fast-lane post


def _live_latest_vin() -> str | None:
    """The car heard from most recently (a copy of the dict is walked, since
    another thread may be adding a car)."""
    items = list(_LIVE_MEM.items())
    return max(items, key=lambda kv: float(kv[1].get("_seen") or 0.0))[0] if items else None


_LIVE_TEXT_KEYS = frozenset({"Gear", "DetailedChargeState", "BMSState", "DoorState", "SentryMode",
                             "DestinationName", "RouteLine"})
_LIVE_NUM_KEYS = frozenset({"VehicleSpeed", "Odometer", "EnergyRemaining", "BatteryLevel", "Soc",
                            "RatedRange", "PackVoltage", "PackCurrent", "OutsideTemp", "InsideTemp",
                            "GpsHeading", "MinutesToArrival", "MilesToArrival",
                            "ExpectedEnergyPercentAtTripArrival", "RouteTrafficMinutesDelay"})


def _live_clean(key: str, value):
    """A value fit to keep in the live view, or None to ignore it.

    The fast lane takes whatever arrives with the sync key, and one bad value
    kept in memory would make every later live answer fail (a number where a
    gear is expected) or put NaN into the JSON the browser parses. Numbers must
    be finite, text fields must be text."""
    if value is None:
        return None
    if key in _LIVE_NUM_KEYS:
        try:
            x = float(value)
        except (TypeError, ValueError):
            return None
        # Finite and of a size a car can send: a corrupted reading of 1e300
        # is finite but overflows to infinity once multiplied (power is volts
        # times amps), and one such value would break the page's JSON.
        return x if math.isfinite(x) and abs(x) < 1e9 else None
    if key in _LIVE_TEXT_KEYS:
        return value if isinstance(value, str) else None
    if key in _LIVE_LOC_KEYS:
        # {"latitude": .., "longitude": ..}, both finite and on the globe; the
        # car's (0, 0) is no fix, not a point in the Gulf of Guinea.
        if not isinstance(value, dict):
            return None
        try:
            la, lo = float(value.get("latitude")), float(value.get("longitude"))
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(la) and math.isfinite(lo) and -90 <= la <= 90 and -180 <= lo <= 180) \
                or (la == 0.0 and lo == 0.0):
            return None
        return {"latitude": la, "longitude": lo}
    if key == "BrakePedal":
        # On or off; some firmware sends it as text.
        if isinstance(value, bool):
            return value
        return {"true": True, "false": False}.get(str(value).strip().lower())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


_LIVE_SIGN_SEEN: dict[str, int] = {}     # vin -> the sign restored or saved this process
# Finished Live drives waiting to be saved (see _live_finish). Appended under
# _LIVE_LOCK and written by the stored path, never by the Live path.
_LIVE_DONE: list[dict] = []
LIVE_DONE_KEEP_DAYS = 14
LIVE_ENERGY_MIN_COVER = 0.8      # share of the drive's seconds summed from power
LIVE_ENERGY_ODO_TOL_KM = 0.15    # both ends must meet the saved trip this closely
# and Live must agree with the stored figure within the larger of these. Was
# 0.2 kWh / 15%: trip #3343 (11 Nov 2026) had Live at 1.53 kWh against the
# car's trip card 1.5 and a stored 1.28 (the fall in EnergyRemaining, which
# the BMS re-estimates while driving): 0.25 apart, so the figure that matched
# the car was turned away by 0.05 kWh.
LIVE_ENERGY_AGREE_KWH = 0.3
LIVE_ENERGY_AGREE_FRAC = 0.25
LIVE_ENERGY_EARLY_FRAC = 0.10    # where Live's start odometer was an old one


def _live_finish(vin: str, car: dict, go: dict | None, last_ts: float | None = None) -> None:
    """Queue a finished Live drive's power-summed energy (caller holds the lock).

    Live adds up the pack's power second by second, the way the car's own
    trip meter does, and on 2 November matched the car within 1%. The saved
    trip is the difference of two EnergyRemaining readings, which step and
    lag, and read about 0.03 kWh high per trip (29 of 41 above the car). The
    saved trip takes this figure when it is the same drive (see
    _live_energy_for). Nothing here touches the database.
    """
    if not go or go.get("e_int") is None or go.get("odo_km") is None:
        return
    end = go.get("_end") if car.get("_stop") is not None else None
    if end is None:
        tick = go.get("_od")
        if not tick:
            return
        # The last record of the drive, not one arriving after a silence.
        end = {"ts": float(last_ts or car.get("_t") or 0.0), "odo_km": tick[0], "e": tick[1],
               "secs": float(go.get("e_secs") or 0.0)}
    try:
        span = float(end["ts"]) - float(go["ts"])
        rec = {"vin": vin, "start_ts": round(float(go["ts"]), 1),
               "end_ts": round(float(end["ts"]), 1),
               "start_odo": round(float(go["odo_km"]), 3),
               "end_odo": round(float(end["odo_km"]), 3),
               "kwh": round(float(end["e"]), 3),
               "top": round(float(go.get("max_speed") or 0.0), 1),
               "cover": round(min(float(end["secs"]) / span, 1.0), 3) if span > 0 else 0.0}
    except (KeyError, TypeError, ValueError):
        return
    if rec["end_odo"] - rec["start_odo"] > 0.05 and not go.get("_realigned"):
        _LIVE_DONE.append(rec)


def _live_drives_flush(write: bool = True) -> list[dict]:
    """Save the queued Live drives and return every one on record. Own
    session. With ``write`` false (a dry run: the health check runs one every
    few minutes) the queue is only read, never emptied: emptying it there
    consumed the very signal that tells the ingest to promote. Never raises."""
    if not write:
        with _LIVE_LOCK:
            pending = _LIVE_DONE[:]
        from ..database import SessionLocal
        try:
            with SessionLocal() as s:
                saved = _json_mod.loads(state.get(s, state.TELEMETRY_LIVE_DRIVES_KEY) or "[]") or []
        except Exception:   # noqa: BLE001
            saved = []
        return [r for r in saved if isinstance(r, dict)] + pending
    with _LIVE_LOCK:
        pending = _LIVE_DONE[:]
        _LIVE_DONE.clear()
    from ..database import SessionLocal
    try:
        with SessionLocal() as s:
            try:
                saved = _json_mod.loads(state.get(s, state.TELEMETRY_LIVE_DRIVES_KEY) or "[]") or []
            except ValueError:
                saved = []
            if pending:
                cut = time.time() - LIVE_DONE_KEEP_DAYS * 86400
                saved = [r for r in saved if isinstance(r, dict)
                         and float(r.get("end_ts") or 0) >= cut] + pending
                state.put(s, state.TELEMETRY_LIVE_DRIVES_KEY, _json_mod.dumps(saved))
                s.commit()
            return saved
    except Exception:   # noqa: BLE001 - the saved trip keeps its stored figure
        with _LIVE_LOCK:
            _LIVE_DONE[:0] = pending
        return []


def _live_started_early(r: dict, t: dict, s0: float) -> bool:
    """Live's record of the same drive by the clock, its start odometer from
    before the car had last parked (see _live_check_start; drives kept before
    that was put right). Its power was summed from setting off all the same."""
    if t.get("start_ts") is None or r.get("start_ts") is None:
        return False
    return (0.0 < s0 - float(r["start_odo"]) <= 1.0
            and -30.0 <= float(t["start_ts"]) - float(r["start_ts"]) <= 180.0)


def _live_energy_for(t: dict, live: list[dict]) -> float | None:
    """Live's energy for a streamed trip, when Live tracked the same drive:
    same car, both odometer ends within LIVE_ENERGY_ODO_TOL_KM, power summed
    over most of it, and agreeing with the stored figure closely enough that
    a disagreement cannot be a different drive or a gap in the power."""
    try:
        e_stored = float(t["energy_kwh"])
        s0, s1 = float(t["start_odo_km"]), float(t["end_odo_km"])
    except (KeyError, TypeError, ValueError):
        return None
    if e_stored <= 0 or s1 - s0 <= 0.05:
        return None
    # Distance recovered at either end was never seen by Live either, and its
    # energy is in the stored figure: Live's would drop it.
    if any(float(t.get(k) or 0.0) > 0 for k in ("recovered_km", "start_recovered_km")):
        return None
    for r in live:
        try:
            if (r.get("vin") != t.get("vin")
                    or abs(float(r["end_odo"]) - s1) > LIVE_ENERGY_ODO_TOL_KM
                    or float(r.get("cover") or 0.0) < LIVE_ENERGY_MIN_COVER):
                continue
            agree = max(LIVE_ENERGY_AGREE_KWH, LIVE_ENERGY_AGREE_FRAC * e_stored)
            if abs(float(r["start_odo"]) - s0) > LIVE_ENERGY_ODO_TOL_KM:
                if not _live_started_early(r, t, s0):
                    continue
                # Such a record may hold the night's standby too: only where
                # the two are close.
                agree = LIVE_ENERGY_EARLY_FRAC * e_stored
            kwh = float(r["kwh"])
        except (KeyError, TypeError, ValueError):
            continue
        if kwh > 0 and abs(kwh - e_stored) <= agree:
            return round(kwh, 3)
    return None


def _trace_energy_for(t: dict, live: list[dict], session: Session) -> float | None:
    """The same power sum from the stored samples (see _trace_note), for a trip
    whose Live record cannot be used: lost in a restart, or begun at last
    night's odometer with the night's standby in it (30 Dec, #3550). From
    leaving P to the P it ended in, as Live counts. Only where the samples
    hold the whole drive: both ends met, no hole, no restart inside it."""
    try:
        e_stored = float(t["energy_kwh"])
        s0, s1 = float(t["start_odo_km"]), float(t["end_odo_km"])
        t0, t1 = float(t["start_ts"]), float(t["end_ts"])
        if e_stored <= 0 or s1 - s0 <= 0.05 or not t.get("vin"):
            return None
        if any(float(t.get(k) or 0.0) > 0 for k in ("recovered_km", "start_recovered_km")):
            return None
        for r in live:
            # Live saw this very drive and was turned down: so is its sum here.
            if (r.get("vin") == t["vin"] and abs(float(r["end_odo"]) - s1) <= LIVE_ENERGY_ODO_TOL_KM
                    and abs(float(r["start_odo"]) - s0) <= LIVE_ENERGY_ODO_TOL_KM):
                return None
        smps = _trace_samples(t["vin"], t0 - 180.0, t1 + 60.0, session)
        rolling = [i for i, x in enumerate(smps) if float(x[1] or 0.0) > 0.5]
        if not rolling:
            return None
        a, b = rolling[0], rolling[-1]
        while a > 0 and smps[a - 1][7] != "P":
            a -= 1
        while b < len(smps) - 1 and smps[b][7] != "P":
            b += 1
        smps = smps[a:b + 1]
        # A process's first sample carries no total: a few seconds are lost
        # where that is the drive's first, the whole drive anywhere else.
        if len(smps) > 2 and (len(smps[0]) < 12 or smps[0][11] is None):
            smps = smps[1:]
        if len(smps) < 3 or any(len(x) < 12 or x[11] is None for x in smps):
            return None
        if any(float(y[0]) - float(x[0]) > TRACE_GAP_SEC for x, y in zip(smps, smps[1:])):
            return None
        odo = [float(x[3]) for x in smps if x[3] is not None]
        # The first samples may still carry an odometer from before it parked.
        first = [float(x[3]) for x in smps if x[3] is not None and float(x[0]) - t0 <= 30.0]
        if (not first or abs(odo[-1] - s1) > LIVE_ENERGY_ODO_TOL_KM
                or min(abs(o - s0) for o in first) > LIVE_ENERGY_ODO_TOL_KM
                or float(smps[0][0]) - t0 > 20.0):
            return None
        kwh = float(smps[-1][11]) - float(smps[0][11])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if kwh > 0 and abs(kwh - e_stored) <= max(LIVE_ENERGY_AGREE_KWH, LIVE_ENERGY_AGREE_FRAC * e_stored):
        return round(kwh, 3)
    return None


def _live_top_for(t: dict, live: list[dict]) -> float | None:
    """Live's top speed for a streamed trip, when Live tracked the same drive.

    Live reads the speed every second and the stored readings are 10 s apart,
    so a short peak is only in Live's. Ground recovered at an end was driven
    unseen, so there the ends may be that much further apart. A peak above the
    stored one is a peak however little of the drive Live watched."""
    try:
        s0, s1 = float(t["start_odo_km"]), float(t["end_odo_km"])
        stored = float(t.get("max_speed_kmh") or 0.0)
        tol0 = LIVE_ENERGY_ODO_TOL_KM + float(t.get("start_recovered_km") or 0.0)
        tol1 = LIVE_ENERGY_ODO_TOL_KM + float(t.get("recovered_km") or 0.0)
    except (KeyError, TypeError, ValueError):
        return None
    if s1 - s0 <= 0.05:
        return None
    for r in live:
        try:
            if (r.get("vin") == t.get("vin")
                    and (abs(float(r["start_odo"]) - s0) <= tol0 or _live_started_early(r, t, s0))
                    and abs(float(r["end_odo"]) - s1) <= tol1
                    and stored < float(r.get("top") or 0.0) <= 260.0):
                return round(float(r["top"]), 1)
        except (KeyError, TypeError, ValueError):
            continue
    return None


_LIVE_LOC_SEEN: set[str] = set()


def _live_loc_restore(vin: str) -> None:
    """After a restart, the car's last known position (once per process), so
    the Live map shows where the car is parked instead of waiting for it to
    move: the stored composite's Location (sent every 30 s while awake), else
    where the last saved drive ended. Kept with its own time, so a fresher
    reading from the car always wins."""
    if not vin or vin in _LIVE_LOC_SEEN:
        return
    _LIVE_LOC_SEEN.add(vin)
    try:
        import json as _j

        from ..database import SessionLocal
        from ..models import Drive, Vehicle
        lat = lon = None
        ts = 0.0
        with SessionLocal() as s:
            latest = (_j.loads(state.get(s, state.TELEMETRY_LATEST_KEY) or "{}") or {}).get(vin) or {}
            loc = latest.get("Location") if isinstance(latest, dict) else None
            if isinstance(loc, dict) and loc.get("latitude") is not None:
                lat, lon = float(loc["latitude"]), float(loc["longitude"])
                ts = _telemetry_ts(latest.get("_ts")) or 0.0
            else:
                d = s.scalars(select(Drive).join(Vehicle, Drive.vehicle_id == Vehicle.id)
                              .where(Vehicle.vin == vin, Drive.end_coords.is_not(None), Drive.end_coords != "")
                              .order_by(Drive.end_time.desc()).limit(1)).first()
                if d and d.end_coords:
                    a, b = (x.strip() for x in str(d.end_coords).split(",")[:2])
                    lat, lon = float(a), float(b)
                    ts = sync_mod.to_epoch(d.end_time) if d.end_time else 0.0
        clean = _live_clean("Location", {"latitude": lat, "longitude": lon}) if lat is not None else None
        if clean:
            with _LIVE_LOCK:
                car = _LIVE_MEM.setdefault(vin, {})
                kt = car.setdefault("_kt", {})
                if car.get("Location") is None:
                    car["Location"] = clean
                    kt["Location"] = float(ts or 0.0)
    except Exception:   # noqa: BLE001 - the map just waits for the car, as before
        pass


def _live_sign_restore(vin: str) -> None:
    """After a restart, take the car's power sign from the store (once per
    process) so power shows at once; see state.TELEMETRY_POWER_SIGN_KEY."""
    if vin in _LIVE_SIGN_SEEN:
        return
    _LIVE_SIGN_SEEN[vin] = 0
    try:
        import json as _j

        from ..database import SessionLocal
        with SessionLocal() as s:
            saved = (_j.loads(state.get(s, state.TELEMETRY_POWER_SIGN_KEY) or "{}") or {}).get(vin)
        if saved in (1, -1):
            with _LIVE_LOCK:
                car = _LIVE_MEM.setdefault(vin, {})
                if not car.get("_sign"):
                    car["_sign"] = 10 * saved
            _LIVE_SIGN_SEEN[vin] = saved
    except Exception:   # noqa: BLE001 - the page just waits to learn it, as before
        pass


def _live_sign_save(vin: str, sign: int) -> None:
    """Keep a firmly learned sign (a few readings in one direction) so the next
    restart does not have to learn it again."""
    if _LIVE_SIGN_SEEN.get(vin) == sign:
        return
    _LIVE_SIGN_SEEN[vin] = sign
    try:
        import json as _j

        from ..database import SessionLocal
        with SessionLocal() as s:
            cur = _j.loads(state.get(s, state.TELEMETRY_POWER_SIGN_KEY) or "{}") or {}
            if cur.get(vin) != sign:
                cur[vin] = sign
                state.put(s, state.TELEMETRY_POWER_SIGN_KEY, _j.dumps(cur))
                s.commit()
    except Exception:   # noqa: BLE001
        pass


def _live_mem_fold(vin: str | None, created_at, fields: dict) -> None:
    if not vin or not fields:
        return
    fields = {k: _live_clean(k, v) for k, v in fields.items() if isinstance(k, str)}
    _live_sign_restore(vin)
    with _LIVE_LOCK:
        before = _LIVE_MEM.get(vin) or {}
        g0, o0 = before.get("Gear"), "_go" in before
        try:
            _live_mem_fold_locked(vin, created_at, fields)
        except Exception:   # noqa: BLE001 - a bad record must never break the ingest it rides on
            import logging
            logging.getLogger(__name__).exception("live memory fold failed")
        after = _LIVE_MEM.get(vin) or {}
        learned = int(after.get("_sign") or 0)
        g1, o1 = after.get("Gear"), "_go" in after
        if g0 != g1 or o0 != o1:
            # Only on a change of gear or of the drive being open: a line or
            # two per journey, so a Live page that disagrees with the car can
            # be traced from the logs afterwards.
            t = float(after.get("_t") or 0.0)
            print(f"[live] {vin[-6:]} gear {g0}->{g1} speed {after.get('VehicleSpeed')} "
                  f"drive {'open' if o1 else 'closed'} record_age {time.time() - t:.0f}s "
                  f"keys {','.join(sorted(fields))[:80]}", flush=True)
    # Outside the lock: it may write the database, and the live streams wait
    # on this lock for every frame.
    if abs(learned) >= 8:
        _live_sign_save(vin, 1 if learned > 0 else -1)


def _live_align_to_shadows(shadows: dict) -> None:
    """Make the Live page's drive follow the stored trip machine.

    The stored trips are built from the same stream by a stricter machine
    (it opens a journey on real motion and closes it on the car's own end
    signals), and they are what the car's Current Drive and the trip list
    agree with. The live page keeps its own simpler drive in memory, and on
    23 Oct it carried on from an earlier stop (since 11:55: 26 km, 83 min)
    after the stored trip 3244 had begun at 12:36 (20.8 km, 42 min, the car's
    own 20.9 km and 41 min). Called after each batch: a live drive older than
    the stored trip's start is restarted from it, and one that has stopped
    while the stored machine has no trip open is closed.
    """
    if not isinstance(shadows, dict):
        return
    with _LIVE_LOCK:
        for vin, shadow in shadows.items():
            car = _LIVE_MEM.get(vin)
            go = car.get("_go") if car else None
            if go is None or not isinstance(shadow, dict):
                continue
            opened = shadow.get("open")
            if isinstance(opened, dict) and opened.get("ts") is not None:
                try:
                    o_ts = float(opened["ts"])
                    g_ts = float(go.get("ts") or 0.0)
                except (TypeError, ValueError):
                    continue
                # Either way round. Live older than the stored trip: it carried
                # on from an earlier stop. Live NEWER: this process restarted
                # (a deploy, a crash) mid-drive and opened its drive at the
                # first record it heard, so the page showed "drive since 09:04,
                # 2 km, 1 min" for a drive that began at 08:20 and the figures
                # started again from nothing. The stored trip survives a
                # restart, so the page takes its start from there.
                # Not back to an earlier stored start when the live drive was
                # started afresh because the driver left the car: the stored
                # machine may have missed that exit (it arrived late, and late
                # records are only gap-filled there).
                if g_ts > o_ts + 120.0 and go.get("_split"):
                    continue
                if abs(g_ts - o_ts) > 120.0:
                    stored_max = float(shadow.get("max_speed_kmh") or 0.0)
                    car["_go"] = {**{k: opened.get(k) for k in _LIVE_KEYS},
                                  "ts": o_ts,
                                  "max_speed": max(float(go.get("max_speed") or 0.0), stored_max),
                                  "_realigned": True}
                    car.pop("_stop", None)
                    print(f"[live] {vin[-6:]} drive realigned to the stored trip: "
                          f"live began {time.time() - g_ts:.0f}s ago, stored trip {time.time() - o_ts:.0f}s ago",
                          flush=True)
            elif car.get("_stop") is not None:
                # No stored trip open and the car is standing in Park: the
                # journey is over, whatever the live wait timer says.
                _live_finish(vin, car, go)
                car.pop("_go", None)
                car.pop("_stop", None)
                print(f"[live] {vin[-6:]} drive closed: the stored trip has ended", flush=True)
            elif (car.get("_zero_since") is not None and float(go.get("max_speed") or 0.0) > 0.0
                  and float(car.get("_t") or 0.0) - float(car["_zero_since"]) >= LIVE_STALE_GEAR_SEC):
                # No stored trip open and the car standing still for minutes,
                # with the gear still reading D: its P was lost (signal gone
                # in the car park) and it stayed awake. The stored machine
                # ended the trip (the car's BMS, or the wait); without this the
                # page ran on from 13:07 into the 18:20 drive (6 Dec).
                # Not queued for the saved trip (_live_finish): its summed
                # energy would carry the hours standing awake.
                car.pop("_go", None)
                car.pop("_stop", None)
                car.pop("_lastgap", None)
                car.pop("_exited", None)
                snap = _live_snapshot(car, float(car.get("_t") or 0.0))
                car["_park"] = {k: snap.get(k) for k in _LIVE_KEYS}
                print(f"[live] {vin[-6:]} drive closed: the stored trip has ended and the car "
                      f"has stood still {float(car.get('_t') or 0.0) - float(car['_zero_since']):.0f}s "
                      f"in {car.get('Gear')}", flush=True)


def _live_note_exit(vin: str, car: dict, ts: float) -> None:
    """The driver's seat read empty at ``ts``. During a stop in the drive the
    page is tracking, the driver has left the car, and the car's own Current
    Drive starts afresh when it next moves. Two cases: the reading arrives
    while the car still stands (the next move starts a new drive), or it
    arrives after the car has driven off again (poor coverage at the stop),
    and the drive is restarted from where it left that stop."""
    go = car.get("_go")
    if go is None:
        return
    stop = car.get("_stop")
    if stop is not None and ts >= float(stop) - 5.0:
        car["_exited"] = True
        return
    gap = car.get("_lastgap")
    if gap and float(gap["a"]) - 5.0 <= ts <= float(gap["b"]):
        base = gap.get("base") or {}
        car["_go"] = {**base, "ts": float(gap["b"]),
                      "max_speed": float(car.get("VehicleSpeed") or 0.0) * sync_mod.MILES_TO_KM,
                      "_split": True}
        car.pop("_lastgap", None)
        print(f"[live] {vin[-6:]} new drive from {time.time() - float(gap['b']):.0f}s ago: "
              f"word that the driver left the car arrived late", flush=True)


LIVE_START_OLD_SEC = 600.0       # a parked reading older than this is not the start's
LIVE_START_SOON_SEC = 60.0       # ...and is replaced by one arriving this soon
LIVE_START_SLACK_KM = 0.05       # odometer steps and speed rounding
LIVE_UNSEEN_KMH = 40.0           # as fast as a car is taken to go while unheard
_LIVE_START_FIELDS = {"EnergyRemaining": "energy_kwh", "Soc": "soc",
                      "RatedRange": "range_km", "BatteryLevel": "battery_level"}


def _live_check_start(vin: str, car: dict, fields: dict, snap: dict, prev_t: float,
                      was_speed: float) -> None:
    """Hold a drive's start to readings that belong to it.

    A drive starts from the last parked reading. Where the car lost its
    signal arriving, that reading is from before it had parked: 30 December,
    #3550, Live counted 4.6 km against the car's own 4.3, the 0.3 km into last
    night's bay on top of this morning's drive. Wh/km was wrong by as much,
    and the saved trip could not take Live's energy (its start was 0.3 km
    away) and read 158 Wh/km against the car's 147.8.

    So the first odometer sent after setting off is held against how far the
    car can have gone by then, from its own speed; anything over that was
    driven before."""
    go = car.get("_go")
    if go is None or "_far" not in go:
        return
    stamp = float(car.get("_t") or 0.0)
    since = stamp - float(go["ts"])
    if since > 0.0 and prev_t:
        dt = max(stamp - max(prev_t, float(go["ts"])), 0.0)
        kmh = max(was_speed, float(snap.get("speed_kmh") or 0.0))
        go["_far"] += (max(kmh, LIVE_UNSEEN_KMH) if dt > 10.0 else kmh) * dt / 3600.0
    for field, key in _LIVE_START_FIELDS.items():
        # The same for charge and range: a night's standby is not the drive's.
        if key in go.get("_old", ()) and fields.get(field) is not None:
            go["_old"].remove(key)
            if since <= LIVE_START_SOON_SEC and snap.get(key) is not None:
                go[key] = snap[key]
    odo, base = snap.get("odo_km"), go.get("odo_km")
    if fields.get("Odometer") is None or odo is None or base is None or "_odo_ok" in go:
        if "_odo_ok" in go and (not go.get("_old") or since > LIVE_START_SOON_SEC):
            for k in ("_far", "_old", "_odo_ok"):
                go.pop(k, None)
        return
    go["_odo_ok"] = True
    over = float(odo) - float(base) - go["_far"]
    if over > LIVE_START_SLACK_KM:
        go["odo_km"] = float(odo) - go["_far"]
        go.pop("_od", None)
        print(f"[live] {vin[-6:]} drive start moved on {over:.3f} km: driven before the car last parked",
              flush=True)


def _live_mem_fold_locked(vin: str, created_at, fields: dict) -> None:
    ts = _telemetry_ts(created_at)
    if ts > time.time() + 1800.0:
        # A stamp from the future (over half an hour ahead) (a relay or car with a wrong clock). Kept as
        # written it would out-rank every true record after it, per field and
        # for the drive logic alike: the page would hold the old gear and
        # speed while its age read "0s ago" for as long as the clock lasted.
        ts = time.time()
        created_at = ts
    car = _LIVE_MEM.setdefault(vin, {})
    # Each field keeps the time of the record it came from, so an older record
    # (the bridge's stored batches trail the fast lane by seconds) still fills in
    # the fields the fast lane never sends — temperature, climate, locks — and
    # can never overwrite a newer reading of the same field.
    kt = car.setdefault("_kt", {})
    older = bool(ts and ts < float(car.get("_t") or 0.0))
    was_speed = float(car.get("VehicleSpeed") or 0.0) * sync_mod.MILES_TO_KM
    was_kt = {f: float(kt.get(f) or 0.0) for f in _LIVE_START_FIELDS}
    for k, v in fields.items():
        if ts and ts < kt.get(k, 0.0):
            continue
        if v is None:
            # Invalid speed: the car's word as it comes to a stop (often in
            # place of 0), so the last speed it sent stays at a crawl. Noted
            # for Auto Spot only (a light is not a car park); the gauge and
            # the drive keep the speed as they had it.
            if k == "VehicleSpeed" and ts:
                car["_spd_inv"] = ts
            # Invalid: for the navigation fields, the route has ended.
            if k in _LIVE_NAV_KEYS and k in car:
                car.pop(k, None)
                if k == "RouteLine":
                    car.pop("_route_v", None)
                if ts:
                    kt[k] = ts
            continue
        if k == "Location":
            # The direction of travel, for a car that does not stream
            # GpsHeading (and between its readings): measured from the fix
            # where the last bearing was taken, once the car is 12 m on, so
            # a crawl of a few metres a second still turns the arrow.
            anchor = car.get("_brg_at")
            b = (v["latitude"], v["longitude"])
            if not anchor:
                car["_brg_at"] = b
            elif (haversine_km(f"{anchor[0]}, {anchor[1]}", f"{b[0]}, {b[1]}") or 0.0) > 0.012:
                car["_brg"] = navroute.bearing_deg(tuple(anchor), b)
                car["_brg_at"] = b
                car["_brg_t"] = ts or time.time()
        if k == "MilesToArrival":
            # The odometer when the car last said how far is left: the km to
            # go then counts down with the odometer between its updates
            # (the car sends them every 10 s at best).
            odo = fields.get("Odometer")
            if odo is None:
                odo = car.get("Odometer")
            car["_nav_odo"] = float(odo) if odo is not None else None
        car[k] = v
        if k == "VehicleSpeed" and (not ts or ts >= float(car.get("_spd_inv") or 0.0)):
            car.pop("_spd_inv", None)
        if k == "RouteLine":
            # Its tag, kept here so the page's answer never has to copy or
            # hash the route itself (tens of kB on a long trip) every second.
            car["_route_v"] = navroute.route_version(v)
        if ts:
            kt[k] = ts
    car["_seen"] = time.time()
    car["_v"] = int(car.get("_v") or 0) + 1      # wakes the live streams
    # Before the trailing-record return: the seat reading usually comes in the
    # stored batches, seconds behind the fast lane, and in poor coverage
    # minutes behind, after the car has already driven off again.
    seat = fields.get("DriverSeatOccupied")
    if ts and (seat is False or (isinstance(seat, str) and seat.strip().lower() == "false")):
        _live_note_exit(vin, car, ts)
    if older:
        go = car.get("_go")
        if (go and "_far" in go and fields.get("Odometer") is not None and ts <= float(go["ts"])
                and kt.get("Odometer") == ts):
            # Read before it set off, delivered after: where the drive began.
            go["odo_km"] = float(car["Odometer"]) * sync_mod.MILES_TO_KM
        return   # a trailing record: fields merged, the drive logic below is for the newest
    prev_t = float(car.get("_t") or 0.0)
    if ts:
        car["_t"] = ts
        car["_ts"] = created_at
    stamp = float(car.get("_t") or 0.0)
    if not stamp:
        return
    # The drive in flight, from the stream alone. While parked, the newest
    # reading is the would-be start; leaving Park (or rolling) freezes it —
    # odometer and pack energy from that last parked reading, the clock from
    # the moment the car left P, so a wait awake in P is not drive time. A
    # stop in P keeps the drive open, as the car's own Current Drive does,
    # until it has lasted LIVE_TRIP_PARK_END_SEC.
    snap = _live_snapshot(car, stamp)
    speed = float(snap.get("speed_kmh") or 0.0)
    moving = (snap.get("shift") or "P") != "P" or speed > 0.0
    # Standing (speed 0, or the car's invalid speed as it stops), whatever the
    # gear reads: with a P lost on the way into a car park the gear stays D
    # for hours (6 Dec: "drive since 13:07", 332 min, against the car's own
    # 20 min). See _live_align_to_shadows.
    if speed <= 0.0 or car.get("_spd_inv"):
        car.setdefault("_zero_since", stamp)
    else:
        car.pop("_zero_since", None)
    go = car.get("_go")
    # A drive begins on motion or on a gear change the car has just sent, not
    # on a gear it said hours ago: once a drive is closed over a stale D, the
    # car standing in it must not open the next one.
    if (moving and go is None and not (speed > 0.0 and not car.get("_spd_inv"))
            and fields.get("Gear") is None):
        moving = False
    if go is not None and prev_t and stamp - prev_t > LIVE_TRIP_PARK_END_SEC:
        # The car sent nothing for longer than a wait in Park may last (it
        # slept or lost its network): that drive ended when the records
        # stopped. Without this a car that powered down with no closing
        # reading stitched every later drive of the day onto it: 22 km and
        # 329 min on the page against the car's own 4.5 km and 19 min.
        _live_finish(vin, car, go, last_ts=prev_t)
        car.pop("_go", None)
        car.pop("_stop", None)
        car["_park"] = {k: snap.get(k) for k in _LIVE_KEYS}
        go = None
    # Pack power, voltage x current, every second. Its sign convention is
    # learned, not assumed: a car standing still can only be drawing from the
    # pack, and at cruising speed it is mostly drawing too, so the sign seen
    # there is "discharge".
    raw = None
    try:
        if fields.get("PackVoltage") is not None or fields.get("PackCurrent") is not None:
            raw = float(car["PackVoltage"]) * float(car["PackCurrent"]) / 1000.0
    except (KeyError, TypeError, ValueError):
        raw = None
    # Learned only where the direction is certain: cruising, or standing in
    # gear (D, R or N). Not while charging, when current flows the other way
    # at a standstill, and not in Park, which could be either.
    in_gear = car.get("Gear") is not None and (snap.get("shift") or "P") != "P"
    if (raw is not None and abs(raw) > 0.2 and not snap.get("charging")
            and (speed > 30.0 or (speed == 0.0 and in_gear))):
        car["_sign"] = max(-50, min(50, int(car.get("_sign") or 0) + (1 if raw > 0 else -1)))
    if moving:
        stopped_at = car.pop("_stop", None)
        if go is not None and car.pop("_exited", False):
            # The driver left the car during that stop, so this is a new
            # drive, as the car's own Current Drive counts it (1 November: the
            # car reset after a few minutes out; the page ran on for 34 min).
            car["_stop"] = stopped_at
            _live_finish(vin, car, go)
            car.pop("_stop", None)
            base = car.get("_stopsnap") or {k: snap.get(k) for k in _LIVE_KEYS}
            car["_go"] = {**base, "ts": stamp, "max_speed": speed, "_split": True}
            car.pop("_lastgap", None)
            print(f"[live] {vin[-6:]} new drive: the driver left the car at the last stop", flush=True)
        elif go is not None and stopped_at is not None:
            # Kept in case word that the driver got out arrives late.
            car["_lastgap"] = {"a": float(stopped_at), "b": stamp, "base": car.get("_stopsnap")}
        if go is None:
            # Nothing from a drive already closed may carry into this one.
            for k in ("_exited", "_lastgap", "_stopsnap"):
                car.pop(k, None)
            base = car.get("_park") or {k: snap.get(k) for k in _LIVE_KEYS}
            car["_go"] = {**base, "ts": stamp, "max_speed": speed}
            # Until the first odometer after it set off: how far it can have
            # gone by then (see _live_check_start). Opened by the car's own
            # gear change while standing, it left P this moment. Already
            # rolling (the car sends its gear again when it reconnects), it
            # may have been driving unheard since the record before.
            left_now = fields.get("Gear") is not None and speed <= 10.0
            quiet = stamp - prev_t if prev_t and not left_now else 0.0
            car["_go"]["_far"] = LIVE_UNSEEN_KMH * quiet / 3600.0 if quiet > 10.0 else 0.0
            car["_go"]["_old"] = [k for f, k in _LIVE_START_FIELDS.items()
                                  if stamp - was_kt[f] > LIVE_START_OLD_SEC]
        elif car.get("_go") is go:
            go["max_speed"] = max(float(go.get("max_speed") or 0.0), speed)
            # A drive that began before a reading was known (the app had just
            # restarted, and the car sends odometer and energy only when they
            # change) starts from the first one that arrives.
            for k in ("odo_km", "energy_kwh", "soc", "range_km", "battery_level"):
                if go.get(k) is None and snap.get(k) is not None:
                    go[k] = snap[k]
    else:
        if go is not None:
            stop = car.setdefault("_stop", stamp)
            if stop == stamp and go.get("e_int") is not None and snap.get("odo_km") is not None:
                # Where the drive stood when it stopped, for _live_finish: the
                # wait that follows is not this drive's if it ends here.
                go["_end"] = {"ts": stamp, "odo_km": snap["odo_km"], "e": go["e_int"],
                              "secs": float(go.get("e_secs") or 0.0)}
            # Where a drive restarting from this stop begins: the last reading
            # while standing, the same as a parked car's would-be start.
            car["_stopsnap"] = {k: snap.get(k) for k in _LIVE_KEYS}
            if stamp - stop > LIVE_TRIP_PARK_END_SEC:
                _live_finish(vin, car, go)
                car.pop("_go", None)
                car.pop("_stop", None)
        if "_go" not in car:
            for k in ("_exited", "_lastgap", "_stopsnap"):
                car.pop(k, None)
            car["_park"] = {k: snap.get(k) for k in _LIVE_KEYS}
    _live_check_start(vin, car, fields, snap, prev_t, was_speed)
    go = car.get("_go")
    if go is not None and raw is not None and car.get("_sign"):
        # The drive's energy as the pack delivered it, summed second by second
        # (regen counted back in, a wait in P included, as the car counts
        # it). Longer gaps are bridged below.
        kw = raw if car["_sign"] > 0 else -raw
        last = go.get("_p")
        if last is None and go.get("e_int") is None:
            # Power began mid-drive: what came before, from the energy reading.
            # Not where it is there from the start: a parked reading may date
            # from last night, and the night's standby is not this drive's.
            e0, e1 = go.get("energy_kwh"), snap.get("energy_kwh")
            go["e_int"] = (max(float(e0) - float(e1), 0.0)
                           if e0 is not None and e1 is not None and stamp - float(go["ts"]) > 10.0 else 0.0)
        if last and 0.0 < stamp - last[0] <= 10.0:
            go["e_int"] = float(go.get("e_int") or 0.0) + last[1] * (stamp - last[0]) / 3600.0
            go["e_secs"] = float(go.get("e_secs") or 0.0) + (stamp - last[0])
            if last[1] < 0:
                # Regen on its own as well: the energy braking put back.
                go["e_regen"] = float(go.get("e_regen") or 0.0) - last[1] * (stamp - last[0]) / 3600.0
        elif last and stamp - last[0] > 10.0:
            # A gap in the power readings (weak signal): bridged, not dropped.
            # 5 November, #3317: Live read 98.8 Wh/km against the car's 113.7
            # after the signal faded, every unbridged gap's energy missing.
            # The pack's own reading across the gap where it moved, else the
            # mean of the power either side for a gap of up to two minutes.
            gap = stamp - last[0]
            pe, e_now = go.get("_pe"), snap.get("energy_kwh")
            bridged = None
            if pe is not None and e_now is not None and "EnergyRemaining" in fields:
                # The pack's drop since its last reading, less what the power
                # already counted since that reading: the part nobody saw.
                bridged = max((pe[0] - float(e_now)) - (float(go.get("e_int") or 0.0) - pe[1]), 0.0)
            if not bridged and gap <= 120.0:
                bridged = max((last[1] + kw) / 2.0, 0.0) * gap / 3600.0
            if bridged is not None:
                go["e_int"] = float(go.get("e_int") or 0.0) + bridged
                go["e_secs"] = float(go.get("e_secs") or 0.0) + gap
        go["_p"] = (stamp, kw)
        if "EnergyRemaining" in fields and snap.get("energy_kwh") is not None:
            # A fresh pack reading, paired with the power total at that moment.
            go["_pe"] = (float(snap["energy_kwh"]), float(go.get("e_int") or 0.0))
    # Wh/km is held at the last odometer tick: energy now over distance as of
    # the tick would saw-tooth, because energy moves every second and the
    # distance only when the odometer does. Energy and distance as they stood
    # together at that tick are a consistent pair, which is how the car's own
    # Current Drive steadies its figure.
    go = car.get("_go")
    odo = snap.get("odo_km")
    if go is not None and odo is not None and go.get("odo_km") is not None:
        tick = go.get("_od")
        if tick is None or abs(float(odo) - tick[0]) > 1e-6:
            if go.get("e_int") is not None:
                used = float(go["e_int"])
            elif go.get("energy_kwh") is not None and snap.get("energy_kwh") is not None:
                used = max(float(go["energy_kwh"]) - float(snap["energy_kwh"]), 0.0)
            else:
                used = None
            if used is not None:
                go["_od"] = (float(odo), used)
    _trace_note(vin, car, stamp, snap)


# ---- Drive traces: the Live stream's samples, kept for a trip's deep dive ----
# One sample every TRACE_STEP_SEC (and on every gear change) while the car is
# out of Park, moving, or in a Live drive. Taken after the drive logic and
# never read by it: nothing here changes a trip, the gauge or the map.
TRACE_STEP_SEC = 5.0
TRACE_PENDING_MAX = 6000          # per car, about 8 h: a server that cannot write
TRACE_KEEP_DAYS = 400
_TRACE_PENDING: dict[str, list] = {}   # vin -> samples not yet written (under _LIVE_LOCK)
_TRACE_PRUNED_AT = 0.0


def _trace_note(vin: str, car: dict, stamp: float, snap: dict) -> None:
    """Caller holds _LIVE_LOCK."""
    try:
        # The pack's energy summed over EVERY power reading (about one a
        # second), not only at the samples: 5-second snapshots missed part of
        # city driving's swings and came to 13% under the trip (17 Dec,
        # #3483). The same sum the Live page keeps, which matched the car's
        # own trip meter within 1%. Each sample carries the running total.
        kt = car.get("_kt") or {}
        sign = int(car.get("_sign") or 0)
        pc_t = float(kt.get("PackCurrent") or 0.0)
        if sign and pc_t and pc_t != car.get("_tr_pct"):
            car["_tr_pct"] = pc_t
            try:
                raw_now = float(car["PackVoltage"]) * float(car["PackCurrent"]) / 1000.0
                kw_now = raw_now if sign > 0 else -raw_now
                last = car.get("_tr_p")
                # Bridged over a hole as long as a sample step may be: a
                # shorter limit left energy out of a step still counted as
                # measured.
                if last and 0.0 < pc_t - last[0] <= TRACE_GAP_SEC:
                    hrs = (pc_t - last[0]) / 3600.0
                    car["_tr_e"] = float(car.get("_tr_e") or 0.0) + (last[1] + kw_now) / 2.0 * hrs
                    # Regen on its own: braking between two samples would
                    # otherwise net off against the driving beside it.
                    lo, hi = min(last[1], kw_now), max(last[1], kw_now)
                    if lo < 0.0:
                        back = -(lo + hi) / 2.0 if hi <= 0.0 else lo * lo / (2.0 * (hi - lo))
                        car["_tr_r"] = float(car.get("_tr_r") or 0.0) + back * hrs
                car["_tr_p"] = (pc_t, kw_now)
            except (KeyError, TypeError, ValueError):
                pass
        # An invalid reading is the car coming to rest (see _spd_inv).
        speed = 0.0 if car.get("_spd_inv") else float(snap.get("speed_kmh") or 0.0)
        shift = snap.get("shift") or "P"
        if car.get("_go") is None and shift == "P" and speed <= 0.0:
            return
        last_t, last_g = car.get("_tr_t") or 0.0, car.get("_tr_g")
        # And the moment it sets off or comes to rest: a 5 s step begun
        # standing held the pull-away too, and power waiting read 39% high.
        rolling = speed > 0.5
        if stamp - last_t < TRACE_STEP_SEC and shift == last_g and rolling == car.get("_tr_m"):
            return
        car["_tr_t"], car["_tr_g"], car["_tr_m"] = stamp, shift, rolling
        # The totals start again with the process: its first sample carries
        # none, so no step is ever measured across a restart.
        total = bool(car.get("_tr_on") and car.get("_tr_p") and stamp - car["_tr_p"][0] <= TRACE_GAP_SEC)
        car["_tr_on"] = True
        kw = None
        try:
            if sign and stamp - float(kt.get("PackCurrent") or 0.0) <= 10.0:
                raw = float(car["PackVoltage"]) * float(car["PackCurrent"]) / 1000.0
                kw = round(raw if sign > 0 else -raw, 2)
        except (KeyError, TypeError, ValueError):
            kw = None
        loc = car.get("Location") if isinstance(car.get("Location"), dict) else {}
        clim = snap.get("climate_on")
        r = lambda x, n: round(float(x), n) if isinstance(x, (int, float)) else None   # noqa: E731
        sample = [round(stamp, 1), r(speed, 1), kw, r(snap.get("odo_km"), 3), r(snap.get("energy_kwh"), 3),
                  r(snap.get("battery_level") if snap.get("battery_level") is not None else snap.get("soc"), 1),
                  (1 if clim else 0) if clim is not None else None, shift,
                  r(loc.get("latitude"), 5), r(loc.get("longitude"), 5), r(snap.get("out_temp"), 1),
                  # The running totals, while power is arriving: net, and regen.
                  round(float(car.get("_tr_e") or 0.0), 5) if total else None,
                  round(float(car.get("_tr_r") or 0.0), 5) if total else None]
        pend = _TRACE_PENDING.setdefault(vin, [])
        pend.append(sample)
        if len(pend) > TRACE_PENDING_MAX:
            del pend[: len(pend) - TRACE_PENDING_MAX]
    except Exception:   # noqa: BLE001 - a sample is never worth a broken fold
        pass


def _trace_flush(session: Session | None = None) -> int:
    """Write the waiting samples as one chunk per car. Own session unless one
    is given (then committed here). Never raises; on failure the samples go
    back to wait for the next try."""
    global _TRACE_PRUNED_AT
    with _LIVE_LOCK:
        pending = {v: s for v, s in _TRACE_PENDING.items() if s}
        for v in pending:
            _TRACE_PENDING[v] = []
    if not pending:
        return 0
    from ..database import SessionLocal
    own = session is None
    s = SessionLocal() if own else session
    try:
        for v, samples in pending.items():
            s.add(TraceChunk(vin=v, t0=float(samples[0][0]), t1=float(samples[-1][0]),
                             data=_json_mod.dumps(samples, separators=(",", ":"))))
        if time.time() - _TRACE_PRUNED_AT > 86400:
            _TRACE_PRUNED_AT = time.time()
            s.query(TraceChunk).filter(TraceChunk.t1 < time.time() - TRACE_KEEP_DAYS * 86400).delete()
        s.commit()
        return sum(len(x) for x in pending.values())
    except Exception:   # noqa: BLE001 - kept for the next try
        try:
            s.rollback()
        except Exception:   # noqa: BLE001
            pass
        with _LIVE_LOCK:
            for v, samples in pending.items():
                _TRACE_PENDING[v] = (samples + _TRACE_PENDING.get(v, []))[-TRACE_PENDING_MAX:]
        return 0
    finally:
        if own:
            s.close()


TRACE_KW_MAX, TRACE_KW_REGEN_MAX = 500.0, 150.0   # beyond what the pack gives or takes
TRACE_GAP_SEC = 30.0       # a longer step between samples is a gap, not time measured
TRACE_SERIES_MAX = 720     # points sent to the phone per series


def _trace_samples(vin: str, t0: float, t1: float, session: Session) -> list:
    """The stored and still-waiting samples for ``vin`` between t0 and t1, in
    time order, one per timestamp."""
    rows = session.scalars(select(TraceChunk).where(
        TraceChunk.vin == vin, TraceChunk.t1 >= t0, TraceChunk.t0 <= t1)).all()
    out: dict[float, list] = {}
    for row in rows:
        try:
            for smp in _json_mod.loads(row.data or "[]"):
                if isinstance(smp, list) and len(smp) >= 8 and t0 <= float(smp[0]) <= t1:
                    out[float(smp[0])] = smp
        except ValueError:
            continue
    with _LIVE_LOCK:
        for smp in _TRACE_PENDING.get(vin, []):
            if t0 <= float(smp[0]) <= t1:
                out[float(smp[0])] = smp
    return [out[k] for k in sorted(out)]


def _trace_intervals(smps: list, trip_kwh: float | None = None) -> list[dict]:
    """The energy of each step between two samples. Measured where the car
    sent power at both ends within TRACE_GAP_SEC; elsewhere (a reading the
    car did not send, a stretch with no signal) estimated from this drive's
    own average power moving or standing, and those estimates scaled so the
    whole drive adds up to the trip's own energy, which stays the authority
    (17 Dec, #3479: power for 60% of the drive, the running Wh/km ended at
    87 against the trip's 177)."""
    iv: list[dict] = []
    for a, b in zip(smps, smps[1:]):
        dt = float(b[0]) - float(a[0])
        v = float(a[1] or 0.0)
        gap = dt > TRACE_GAP_SEC
        moved = a[3] is not None and b[3] is not None and float(b[3]) - float(a[3]) > 0.005
        # A step to or from the trip's own ends (_trace_ends) has no speed.
        gap = gap or (dt > 0 and "end" in (a[7], b[7]))
        moving = moved if gap else v > 0.5
        pure = not gap and (float(b[1] or 0.0) > 0.5) == moving      # the same at both ends
        # The running total of every power reading where both samples carry
        # it (from 17 Dec); else the two samples' power, averaged.
        # A step no car could make (over TRACE_KW_MAX) is two totals that do
        # not belong together: samples from before the restart rule.
        regen = None
        if dt > 0 and not gap and len(a) > 11 and len(b) > 11 and a[11] is not None and b[11] is not None \
                and -TRACE_KW_REGEN_MAX <= (float(b[11]) - float(a[11])) * 3600.0 / dt <= TRACE_KW_MAX:
            measured, kwh = True, float(b[11]) - float(a[11])
            if len(a) > 12 and len(b) > 12 and a[12] is not None and b[12] is not None:
                regen = max(float(b[12]) - float(a[12]), 0.0)
        else:
            measured = dt > 0 and not gap and a[2] is not None and b[2] is not None
            kwh = (float(a[2]) + float(b[2])) / 2.0 * dt / 3600.0 if measured else None
        iv.append({"t": float(a[0]), "dt": max(dt, 0.0), "moving": moving, "parked": a[7] == "P" and not moving,
                   "gap": gap, "pure": pure, "measured": measured, "kwh": kwh, "est": False,
                   "regen": max(regen or 0.0, -(kwh or 0.0), 0.0)})
    # A car standing still puts nothing back: energy below zero there is the
    # end of the braking before it, read a moment late.
    for p, x in zip(iv, iv[1:]):
        if x["measured"] and not x["moving"] and x["kwh"] < 0 and p["measured"] and p["moving"]:
            p["kwh"] += x["kwh"]
            p["regen"] += x["regen"]
            x["kwh"] = x["regen"] = 0.0
    mk = [x for x in iv if x["measured"]]
    mov_s = sum(x["dt"] for x in mk if x["moving"])
    wait_s = sum(x["dt"] for x in mk if not x["moving"] and x["pure"])
    kw_mov = (sum(x["kwh"] for x in mk if x["moving"]) * 3600.0 / mov_s) if mov_s > 60 else 10.0
    kw_wait = (sum(x["kwh"] for x in mk if not x["moving"] and x["pure"]) * 3600.0 / wait_s) if wait_s > 30 else 1.5
    kw_mov, kw_wait = max(kw_mov, 1.0), max(kw_wait, 0.3)
    todo = [x for x in iv if not x["measured"] and x["dt"] > 0]
    raw = [x["dt"] * (kw_mov if x["moving"] else kw_wait) / 3600.0 for x in todo]
    have = sum(x["kwh"] for x in mk)
    scale = 1.0
    if trip_kwh is not None and trip_kwh > 0 and sum(raw) > 0:
        # Within reason: one missing 5 s reading once took a whole drive's
        # shortfall (86 kW for 10 s). The rest is shared by all, below.
        scale = min(max((trip_kwh - have) / sum(raw), 0.5), 2.0)
    for x, e in zip(todo, raw):
        x["kwh"], x["est"] = e * scale, True
    for x in iv:
        if x["kwh"] is None:
            x["kwh"] = 0.0
    # Then the whole calibrated to the trip's own energy. Power read every
    # 5 s misses part of city driving's swings (17 Dec, #3483: power for the
    # whole drive, still 0.54 kWh against the trip's 0.62, which the battery's
    # 0.9% agrees with), and the trip is the authority. Within reason only:
    # far off, the samples are not this trip's and are left as they are.
    total = sum(x["kwh"] for x in iv)
    if iv and trip_kwh and trip_kwh > 0 and total > 0:
        f = trip_kwh / total
        if 0.5 <= f <= 2.0:
            for x in iv:
                x["kwh"] *= f
                x["regen"] *= f
            if abs(f - 1.0) > 0.002:
                iv[0]["cal"] = round(f, 3)
        elif not 0.5 <= f <= 2.0:
            iv[0]["off"] = True
    return iv


def _trace_ends(smps: list, d: Drive, t0: float, t1: float) -> tuple[list, float]:
    """The samples with the trip's own start and end put on where the stream
    missed them (no signal leaving or arriving), and the km so added. Those
    stretches are then estimated like any other gap; without them the table
    and the Wh/km line stopped short of the trip."""
    out, added = list(smps), 0.0
    def end(t: float, odo: float) -> list:
        return [round(t, 1), 0.0, None, round(odo, 3)] + [None] * 3 + ["end"] + [None] * 5
    seen = [float(x[3]) for x in smps if x[3] is not None]
    if not seen:
        return out, added
    a, b = d.start_odo_km, d.end_odo_km
    if a and 0.1 < seen[0] - a <= (d.distance_km or 0.0) and float(smps[0][0]) - t0 > 1.0:
        out.insert(0, end(t0, a))
        added += seen[0] - a
    if b and 0.1 < b - seen[-1] <= (d.distance_km or 0.0) and t1 - float(smps[-1][0]) > 1.0:
        out.append(end(t1, b))
        added += b - seen[-1]
    return out, round(added, 2)


def _trace_summary(smps: list, iv: list | None = None, trip_km: float | None = None) -> dict:
    """Moving, waiting, energy and climate from a drive's samples."""
    iv = iv if iv is not None else _trace_intervals(smps)
    mov = wait = park = gap = clim_on = clim_known = 0.0
    e_mov = e_wait = regen = e_secs = e_est = 0.0
    s_mov = s_wait = 0.0      # seconds the energy above covers, moving / standing (in P too)
    e_still = s_still = 0.0   # standing from end to end of a step: no pull-away in it
    km_seen = 0.0             # km of the steps whose moving time is counted
    stops, standing_since, moving_before = 0, None, False
    for a, b, x in zip(smps, smps[1:], iv):
        dt = x["dt"]
        if dt <= 0:
            continue
        # Energy over every step, a no-signal one included (estimated).
        regen += x["regen"]
        if x["moving"]:
            e_mov += x["kwh"]
            s_mov += dt
        else:
            e_wait += x["kwh"]
            s_wait += dt
            if x["pure"]:
                e_still += x["kwh"]
                s_still += dt
        if x["measured"]:
            e_secs += dt
        elif x["est"]:
            e_est += x["kwh"]
        if x["gap"]:
            gap += dt
            continue
        if a[3] is not None and b[3] is not None:
            km_seen += max(float(b[3]) - float(a[3]), 0.0)
        v, gear = float(a[1] or 0.0), a[7]
        moving = v > 0.5
        if moving:
            mov += dt
        elif gear == "P":
            park += dt
        else:
            wait += dt
        # A stop: coming to rest after moving, counted once it lasts 3 s.
        if moving:
            moving_before, standing_since = True, None
        else:
            standing_since = standing_since if standing_since is not None else float(a[0])
            if moving_before and float(b[0]) - standing_since >= 3.0:
                stops += 1
                moving_before = False
        if a[6] is not None:
            clim_known += dt
            clim_on += dt if a[6] else 0.0
    have_e = e_secs > 0 or e_est > 0
    odo = [float(x[3]) for x in smps if x[3] is not None]
    km = (odo[-1] - odo[0]) if len(odo) >= 2 else None
    speeds = [float(x[1] or 0.0) for x in smps]
    soc = [float(x[5]) for x in smps if x[5] is not None]
    temp = [float(x[10]) for x in smps if len(x) > 10 and x[10] is not None]
    span = float(smps[-1][0]) - float(smps[0][0]) if len(smps) > 1 else 0.0
    r = lambda x, n=1: round(x, n) if x is not None else None   # noqa: E731
    return {
        "span_min": r(span / 60.0), "moving_min": r(mov / 60.0), "waiting_min": r(wait / 60.0),
        "parked_min": r(park / 60.0), "gap_min": r(gap / 60.0),
        "moving_pct": r(100.0 * mov / (mov + wait + park)) if mov + wait + park > 0 else None,
        "stops": stops, "km": r(km, 2),
        # Over the steps that were seen: km from a no-signal stretch, whose
        # time is not in ``mov``, read 36 km/h as 55.
        "avg_moving_kmh": r(km_seen / (mov / 3600.0)) if km_seen > 0 and mov > 0 else None,
        "max_kmh": r(max(speeds)) if speeds else None,
        "kwh_power": r(e_mov + e_wait, 3) if have_e else None,
        "kwh_moving": r(e_mov, 3) if have_e else None,
        "kwh_waiting": r(e_wait, 3) if have_e else None,
        "kwh_regen": r(regen, 3) if have_e else None,
        "kwh_estimated": r(e_est, 3) if have_e else None,
        "power_cover_pct": r(100.0 * e_secs / span) if span > 0 else None,
        "whkm_moving": r(e_mov * 1000.0 / (trip_km or km)) if (trip_km or km or 0) > 0.05 and have_e else None,
        # From the same energy as everything else here (calibrated to the
        # trip), not the raw snapshots, so power, money and Wh/km agree.
        "avg_kw_moving": r(e_mov * 3600.0 / s_mov, 2) if have_e and s_mov > 0 else None,
        "avg_kw_waiting": r(e_still * 3600.0 / s_still, 2) if have_e and s_still > 0
        else (r(e_wait * 3600.0 / s_wait, 2) if have_e and s_wait > 0 else None),
        "max_kw": r(max(float(x[2]) for x in smps if x[2] is not None), 1) if any(x[2] is not None for x in smps) else None,
        "climate_on_min": r(clim_on / 60.0) if clim_known > 0 else None,
        "climate_on_pct": r(100.0 * clim_on / clim_known) if clim_known > 0 else None,
        "soc_start": soc[0] if soc else None, "soc_end": soc[-1] if soc else None,
        "temp_avg": r(sum(temp) / len(temp)) if temp else None,
    }


def _trace_series(smps: list, iv: list | None = None, trip_km: float | None = None) -> dict:
    """The samples as chart series against minutes from the first, at most
    TRACE_SERIES_MAX points; Wh/km is the running figure (energy so far over
    distance so far), estimated steps included, so it ends on the trip's."""
    if not smps:
        return {}
    iv = iv if iv is not None else _trace_intervals(smps)
    t0 = float(smps[0][0])
    odo0 = next((float(x[3]) for x in smps if x[3] is not None), None)
    odo1 = next((float(x[3]) for x in reversed(smps) if x[3] is not None), None)
    # Distance on the trip's own scale, so the line ends on the trip's Wh/km
    # (the samples can start a little after the trip's first odometer).
    kd = 1.0
    if trip_km and odo0 is not None and odo1 is not None and odo1 - odo0 > 0.2:
        k = trip_km / (odo1 - odo0)
        kd = k if 0.8 <= k <= 1.25 else 1.0
    e_sum, run_wh = 0.0, []
    for i, x in enumerate(smps):
        if i:
            e_sum += iv[i - 1]["kwh"]
        d = (float(x[3]) - odo0) * kd if x[3] is not None and odo0 is not None else None
        run_wh.append(round(e_sum * 1000.0 / d, 1) if d and d >= 0.5 else None)
    step = max(1, -(-len(smps) // TRACE_SERIES_MAX))
    idx = list(range(0, len(smps), step))
    if idx[-1] != len(smps) - 1:
        idx.append(len(smps) - 1)
    pick = lambda k: [smps[i][k] for i in idx]   # noqa: E731
    return {"t": [round((float(smps[i][0]) - t0) / 60.0, 2) for i in idx],
            "speed": pick(1), "kw": pick(2), "soc": pick(5), "climate": pick(6), "gear": pick(7),
            "whkm": [run_wh[i] for i in idx],
            "km": [round(float(smps[i][3]) - odo0, 2) if smps[i][3] is not None and odo0 is not None else None for i in idx]}


def _trace_bins(smps: list, iv: list | None = None) -> dict:
    """The drive in bins of whole minutes (1, 2, 5 or 10, so at most 60):
    energy spent moving, spent standing in gear, and put back by regen (as a
    negative), how much of it was estimated, and the share of the bin with
    climate on."""
    if len(smps) < 2:
        return {}
    iv = iv if iv is not None else _trace_intervals(smps)
    t0 = float(smps[0][0])
    span = float(smps[-1][0]) - t0
    width = next((w for w in (1, 2, 5, 10, 20, 30) if span / (w * 60.0) <= 60), 60)
    n = int(span // (width * 60.0)) + 1
    mov, wait, regen, est_m, est_w, clim, known = ([0.0] * n for _ in range(7))
    bw = width * 60.0
    for a, x in zip(smps, iv):
        dt = x["dt"]
        if dt <= 0:
            continue
        # A step that crosses bins (a stretch with no signal) is shared out
        # by time, not piled into the bin it started in.
        ta = float(a[0]) - t0
        cut = ta
        while cut < ta + dt - 1e-9:
            i = min(int(cut // bw), n - 1)
            nxt = min(ta + dt, (int(cut // bw) + 1) * bw)
            share = (nxt - cut) / dt
            part = dt * share
            if not x["gap"] and a[6] is not None:
                known[i] += part
                clim[i] += part if a[6] else 0.0
            kwh = x["kwh"] * share
            if x["est"]:
                if x["moving"]:
                    est_m[i] += kwh
                else:
                    est_w[i] += kwh
            back = x["regen"] * share
            regen[i] -= back
            if x["moving"]:
                mov[i] += kwh + back
            else:
                wait[i] += kwh + back
            if nxt <= cut:
                break
            cut = nxt
    return {"width_min": width,
            "t": [round(i * width + width / 2.0, 2) for i in range(n)],
            "moving": [round(x, 4) for x in mov], "waiting": [round(x, 4) for x in wait],
            "regen": [round(x, 4) for x in regen],
            # The estimated part of moving and waiting (no power reading then).
            "est_moving": [round(x, 4) for x in est_m], "est_waiting": [round(x, 4) for x in est_w],
            "climate": [round(c / k, 2) if k > 0 else None for c, k in zip(clim, known)]}


def _trace_rows(smps: list, iv: list, trip_km: float | None = None, rate: float | None = None) -> dict:
    """The drive as a table: km, speed, Wh, Wh/km, kW and money for each
    stretch of 5 minutes (1 on a drive of up to 20, 10 or more past 5 h), so
    long drives read against each other whatever width their bars have. Adds
    up to the trip: the energy is calibrated and the km on the trip's scale.
    A last stretch under a fifth of the width joins the one before."""
    span = float(smps[-1][0]) - float(smps[0][0]) if len(smps) > 1 else 0.0
    if span <= 0:
        return {}
    mins = span / 60.0
    width = 1 if mins <= 20 else 5 if mins <= 300 else 10 if mins <= 600 else 30
    bw = width * 60.0
    n = max(1, int(span // bw) + (1 if span % bw >= bw / 5.0 else 0))
    # Odometer carried over samples without one.
    odo, last = [], next((float(x[3]) for x in smps if x[3] is not None), None)
    for x in smps:
        last = float(x[3]) if x[3] is not None else last
        odo.append(last)
    seen = (odo[-1] - odo[0]) if last is not None else 0.0
    k = trip_km / seen if trip_km and seen > 0.2 else 1.0
    k = k if 0.8 <= k <= 1.25 else 1.0
    km, wh, est, top = [0.0] * n, [0.0] * n, [0.0] * n, [0.0] * n
    t0 = float(smps[0][0])
    for j, x in enumerate(iv):
        dt = x["dt"]
        if dt <= 0:
            continue
        ta = float(smps[j][0]) - t0
        step = max(odo[j + 1] - odo[j], 0.0) * k if last is not None else 0.0
        for i in range(min(int(ta // bw), n - 1), min(int((ta + dt) // bw), n - 1) + 1):
            hi = ta + dt if i == n - 1 else min(ta + dt, (i + 1) * bw)
            share = max(hi - max(ta, i * bw), 0.0) / dt
            km[i] += step * share
            wh[i] += x["kwh"] * 1000.0 * share
            est[i] += x["kwh"] * 1000.0 * share if x["est"] else 0.0
        i = min(int(ta // bw), n - 1)
        top[i] = max(top[i], float(smps[j][1] or 0.0))
    rows = []
    for i in range(n):
        a, b = i * width, mins if i == n - 1 else float((i + 1) * width)
        hrs = (b - a) / 60.0
        rows.append({"from": a, "to": round(b, 1), "km": round(km[i], 2), "kmh": round(km[i] / hrs, 1),
                     "top": round(top[i]), "wh": round(wh[i]), "kw": round(wh[i] / 1000.0 / hrs, 1),
                     # Under 3 km/h it is a wait: 0.1 km in 5 min read 1,402.
                     "whkm": round(wh[i] / km[i]) if km[i] >= 3.0 * hrs and km[i] > 0.02 else None,
                     "cost": round(wh[i] / 1000.0 * rate, 3) if rate else None,
                     "est": bool(wh[i] > 0 and est[i] / wh[i] >= 0.2)})
    return {"width_min": width, "rows": rows, "km": round(sum(km), 2), "wh": round(sum(wh)),
            "min": round(mins, 1), "cost": round(sum(wh) / 1000.0 * rate, 2) if rate else None}


def _trace_stats(smps: list, trace: dict, trip: dict) -> list[dict]:
    """Minimum, average and maximum of each measure over the drive, for the
    deep dive's table. Averages that the trip itself states (speed, Wh/km)
    are the trip's, so the table and the trip card never disagree."""
    sm, bn = trace["summary"], trace.get("bins") or {}
    r = lambda x, n=1: round(float(x), n) if x is not None else None   # noqa: E731
    sp = [float(x[1] or 0.0) for x in smps]
    spm = [v for v in sp if v > 0.5]
    kw = [float(x[2]) for x in smps if x[2] is not None]
    soc = [float(x[5]) for x in smps if x[5] is not None]
    tmp = [float(x[10]) for x in smps if len(x) > 10 and x[10] is not None]
    # Running Wh/km once a kilometre is behind the car: the first few hundred
    # metres swing wildly (a few Wh over a few metres).
    wh = [w for w, k in zip(trace["series"].get("whkm") or [], trace["series"].get("km") or [])
          if w is not None and k is not None and k >= 1.0]
    per_bin = [(m or 0) + (w or 0) + (g or 0) for m, w, g in zip(bn.get("moving") or [], bn.get("waiting") or [], bn.get("regen") or [])]
    per_bin = [x * 1000.0 for x in per_bin]
    width = bn.get("width_min") or 1
    span_h = (sm.get("span_min") or 0) / 60.0
    rows = [
        {"name": "Speed, whole trip", "unit": "km/h", "min": r(min(sp)) if sp else None,
         "avg": trip.get("avg_kmh"), "max": r(max(sp)) if sp else None,
         "note": "distance over the whole time, waits included"},
        {"name": "Speed while moving", "unit": "km/h", "min": r(min(spm)) if spm else None,
         "avg": sm.get("avg_moving_kmh"), "max": r(max(spm)) if spm else None,
         "note": "only while the wheels turn"},
        {"name": "Power", "unit": "kW", "min": r(min(kw)) if kw else None,
         "avg": r((sm.get("kwh_power") or 0) / span_h, 1) if kw and span_h > 0 else None,
         "max": r(max(kw)) if kw else None, "note": "below 0 is regen"},
        {"name": "Wh/km so far", "unit": "Wh/km", "min": r(min(wh), 0) if wh else None,
         "avg": trip.get("wh_per_km"), "max": r(max(wh), 0) if wh else None,
         "note": "after the first km; average is the trip's"},
        {"name": f"Energy per {width} min", "unit": "Wh", "min": r(min(per_bin), 0) if per_bin else None,
         "avg": r(sum(per_bin) / len(per_bin), 0) if per_bin else None,
         "max": r(max(per_bin), 0) if per_bin else None, "note": "after regen"},
        {"name": "Battery", "unit": "%", "min": r(min(soc)) if soc else None, "avg": None,
         "max": r(max(soc)) if soc else None, "note": "start to end"},
    ]
    if tmp:
        rows.append({"name": "Outside", "unit": "°C", "min": r(min(tmp)), "avg": r(sum(tmp) / len(tmp)),
                     "max": r(max(tmp)), "note": ""})
    return rows


USUAL_DAYS, USUAL_MIN, USUAL_KM = 180, 3, 0.25


def _trip_usual(session: Session, d: Drive, costs: dict) -> dict | None:
    """The middle (median) of the owner's other trips on this route: same
    start and end, the way driven, a length within USUAL_KM of this one's,
    in the USUAL_DAYS before it or after. None with fewer than USUAL_MIN."""
    if not d.start_location or not d.end_location or not d.distance_km or not d.start_time:
        return None
    span = timedelta(days=USUAL_DAYS)
    rows = session.execute(
        select(Drive.id, Drive.distance_km, Drive.duration_min, Drive.energy_used_kwh)
        .where(Drive.vehicle_id == d.vehicle_id, Drive.id != d.id,
               Drive.start_location == d.start_location, Drive.end_location == d.end_location,
               Drive.start_time >= d.start_time - span, Drive.start_time <= d.start_time + span,
               Drive.distance_km >= d.distance_km * (1 - USUAL_KM),
               Drive.distance_km <= d.distance_km * (1 + USUAL_KM))).all()
    rows = [r for r in rows if (r.energy_used_kwh or 0) > 0 and has_valid_energy(
        SimpleNamespace(energy_used_kwh=r.energy_used_kwh, distance_km=r.distance_km,
                        wh_per_km=r.energy_used_kwh * 1000.0 / r.distance_km))]
    if len(rows) < USUAL_MIN:
        return None

    def mid(vals: list, n: int) -> float | None:
        vals = sorted(float(x) for x in vals if x is not None)
        h = len(vals) // 2
        return round(vals[h] if len(vals) % 2 else (vals[h - 1] + vals[h]) / 2.0, n) if len(vals) >= USUAL_MIN else None

    return {"trips": len(rows), "wh_per_km": mid([r.energy_used_kwh * 1000.0 / r.distance_km for r in rows], 1),
            "duration_min": mid([r.duration_min for r in rows if r.duration_min], 1),
            "energy_kwh": mid([r.energy_used_kwh for r in rows], 3),
            "cost": mid([(costs.get(r.id) or {}).get("cost") for r in rows], 2)}


@router.get("/trip-trace")
def trip_trace(drive_id: int = Query(...), session: Session = Depends(get_session)):
    """One trip in depth: speed, power, running Wh/km, battery and climate
    over the drive with moving/waiting averages, from the Live stream's
    samples; for a trip from before they were kept, its speed bands. The
    trip's own figures come from the trip, unchanged."""
    d = session.get(Drive, drive_id)
    if d is None:
        raise HTTPException(404, "No such trip.")
    veh = session.get(Vehicle, d.vehicle_id)
    dist = float(d.distance_km or 0.0)
    kwh = float(d.energy_used_kwh or 0.0)
    trip = {"id": d.id, "start_time": d.start_time.isoformat(timespec="minutes") if d.start_time else None,
            "end_time": d.end_time.isoformat(timespec="minutes") if d.end_time else None,
            "route": " → ".join(x for x in (d.start_location, d.end_location) if x),
            "distance_km": round(dist, 2), "duration_min": round(float(d.duration_min or 0.0), 1),
            "energy_kwh": round(kwh, 3), "wh_per_km": round(kwh * 1000.0 / dist, 1) if dist > 0.05 and kwh > 0 else None,
            "avg_kmh": d.avg_speed_kmh, "max_kmh": round(driving_analysis.shown_top_kmh(d), 1),
            "soc_start": d.start_soc, "soc_end": d.end_soc,
            "climate_min": d.climate_min, "idle_min": d.idle_min if d.idle_tracked else None,
            "stops": d.stop_count, "out_temp": d.outside_temp_c,
            "currency": get_settings().currency}
    # What it cost: the same charge-layer price as the trip list (a manual
    # price on the trip wins), so the two never disagree.
    try:
        costs = _trip_cost_map(session, d.vehicle_id)
    except Exception:   # noqa: BLE001 - the charts still serve without it
        costs = {}
    entry = costs.get(d.id) or {}
    cost = entry.get("cost")
    if cost is not None:
        trip["cost"] = round(float(cost), 2)
        trip["cost_per_km"] = round(float(cost) / dist, 3) if dist > 0.05 else None
        trip["rate_kwh"] = round(float(cost) / kwh, 3) if kwh > 0 else None
        trip["cost_parts"] = entry.get("parts") or None
    trace = None
    if veh is not None and veh.vin and d.start_time and d.end_time:
        t0, t1 = sync_mod.to_epoch(d.start_time) - 30.0, sync_mod.to_epoch(d.end_time) + 30.0
        smps = _trace_samples(veh.vin, t0, t1, session)
        if len(smps) >= 3:
            smps, unseen = _trace_ends(smps, d, t0 + 30.0, t1 - 30.0)
            iv = _trace_intervals(smps, kwh if kwh > 0 else None)
            trace = {"points": len(smps), "summary": _trace_summary(smps, iv, dist if dist > 0 else None),
                     "series": _trace_series(smps, iv, dist if dist > 0 else None),
                     "bins": _trace_bins(smps, iv)}
            trace["stats"] = _trace_stats(smps, trace, trip)
            trace["table"] = _trace_rows(smps, iv, dist if dist > 0 else None, trip.get("rate_kwh"))
            trace["calibration"] = iv[0].get("cal") if iv else None
            trace["unseen_km"] = unseen
            trace["uncalibrated"] = bool(iv and iv[0].get("off"))
            # The money behind the split, at the trip's own price per kWh.
            sm, rate = trace["summary"], trip.get("rate_kwh")
            if rate and sm.get("kwh_power"):
                hrs = (trip["duration_min"] or sm.get("span_min") or 0.0) / 60.0
                trace["money"] = {
                    "moving": round(rate * (sm.get("kwh_moving") or 0.0), 2),
                    "waiting": round(rate * (sm.get("kwh_waiting") or 0.0), 2),
                    "regen_saved": round(rate * (sm.get("kwh_regen") or 0.0), 2),
                    "per_hour": round(float(trip["cost"]) / hrs, 2) if hrs > 0.05 else None,
                    "waiting_per_hour": round(rate * (sm.get("avg_kw_waiting") or 0.0), 2)
                    if sm.get("avg_kw_waiting") is not None else None,
                }
    bands = None
    prof = driving_analysis.speed_profile_of(d)
    if prof:
        bands = []
        for edge in sorted(prof, key=lambda k: float(k)):
            b = prof[edge] or {}
            lo = int(float(edge))
            km_b, min_b, kwh_b = float(b.get("km") or 0), float(b.get("min") or 0), float(b.get("kwh") or 0)
            if km_b <= 0 and min_b <= 0:
                continue
            bands.append({"band": f"{lo}–{lo + 10}" if lo < 160 else "160+", "km": round(km_b, 2),
                          "min": round(min_b, 1), "kwh": round(kwh_b, 3),
                          "whkm": round(kwh_b * 1000.0 / km_b, 1) if km_b >= 0.05 else None})
    return {"trip": trip, "usual": _trip_usual(session, d, costs), "trace": trace, "bands": bands}


@router.post("/telemetry/live")
def telemetry_live_push(payload: dict = Body(...)):
    """The bridge's fast lane: records forwarded the moment they arrive, kept
    in memory for the live page only. Nothing here touches the database —
    the same records still reach /api/telemetry in the bridge's normal
    batches, which is where trips, charges and history come from."""
    records = payload.get("records")
    if not isinstance(records, list):
        raise HTTPException(400, "Expected {'records': [...]}.")
    records = [r for r in records if isinstance(r, dict) and isinstance(r.get("vin"), str)]
    # One log line when the fast lane falls quiet for a while and resumes —
    # enough to tell, after a stall on the Live page, whether the car's
    # records stopped coming (lag ~0, a long gap: the car or the relay) or
    # arrived late (a long lag: the relay or this server).
    now = time.time()
    for r in records[:1]:
        if isinstance(r, dict) and r.get("vin"):
            prev = _LIVE_ARRIVED.get(r["vin"])
            _LIVE_ARRIVED[r["vin"]] = now
            if prev is not None and now - prev >= 8:
                ts = _telemetry_ts(r.get("createdAt") or r.get("created_at"))
                keys = sorted({e.get("key") for e in r.get("data") or [] if isinstance(e, dict)})
                print(f"[live] quiet {now - prev:.0f}s then {len(records)} record(s); "
                      f"lag {now - ts:.1f}s; keys {','.join(k for k in keys if k)[:120]}"
                      if ts else f"[live] quiet {now - prev:.0f}s", flush=True)
    for r in records[:50]:
        if not isinstance(r, dict) or not isinstance(r.get("data"), list):
            continue
        _live_mem_fold(r.get("vin"), r.get("createdAt") or r.get("created_at"),
                       {e.get("key"): _telemetry_value(e) for e in r["data"]
                        if isinstance(e, dict) and e.get("key")})
    return {"ok": True}


def _live_finite(o):
    """The answer with any non-finite number (inf, nan) made None: the page's
    JSON parser rejects those, and one would stop the whole live frame."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _live_finite(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_live_finite(v) for v in o]
    return o


def _live_payload_safe(vin: str | None, capacity_kwh: float | None) -> dict:
    """_live_payload, but a failure is an empty answer, never an error: the page
    keeps its last picture and the stream stays up."""
    try:
        return _live_finite(_live_payload(vin, capacity_kwh))
    except Exception:   # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("live payload failed")
        return {"driving": False, "vin": vin, "trip": None, "now": None, "server_ts": time.time()}


def _live_payload(vin: str | None, capacity_kwh: float | None) -> dict:
    """The live page's whole answer, built from memory only."""
    if not vin:
        vin = _live_latest_vin()
    _live_loc_restore(vin)
    cap = capacity_kwh or 75.0
    # A copy taken under the lock: a record folding in on another thread
    # meanwhile could otherwise change the drive mid-read (energy summed to
    # one second, power still from the one before) or fail the whole frame,
    # which the page then shows as "not driving" for a moment.
    with _LIVE_LOCK:
        mem = _LIVE_MEM.get(vin) if vin else None
        car = copy.deepcopy({k: v for k, v in mem.items() if k != "RouteLine"}) if mem else None
    ts = _telemetry_ts(car.get("_ts")) if car else None
    if not car or not ts:
        return {"driving": False, "vin": vin, "trip": None, "now": None,
                "server_ts": time.time()}
    snap = _live_snapshot(car, ts)
    # The car sends an invalid speed in place of 0 as it comes to rest, so
    # its last crawl (4 km/h) stood on the page at every such stop, and Wh/km
    # was held as if moving. From a crawl it is a stop; at speed, a reading
    # missed, and the last one stays.
    if car.get("_spd_inv") and 0.0 < float(snap.get("speed_kmh") or 0.0) <= LIVE_CRAWL_KMH:
        snap["speed_kmh"] = 0.0
    v, a = car.get("PackVoltage"), car.get("PackCurrent")
    try:
        power = round(float(v) * float(a) / 1000.0, 2) if v is not None and a is not None else None
    except (TypeError, ValueError):
        power = None
    # The car sends pack current every second while it changes; once it has
    # stopped (parked, asleep) the last figure of the drive stayed on the page
    # as if drawn now (6.9 kW in P, 23 Nov). Older than this: no reading.
    # Judged against the car's own newest reading (late bursts after weak
    # signal keep their times). With nothing at all arriving, the page goes
    # by the reading's age instead (glLiveApply).
    pc_t = float((car.get("_kt") or {}).get("PackCurrent") or 0.0)
    if power is not None and pc_t and float(ts) - pc_t > LIVE_POWER_STALE_SEC:
        power = None
    sign = int(car.get("_sign") or 0)
    if power is not None:
        # Discharge positive; until the sign is learned, unknown.
        power = (power if sign > 0 else -power) if sign else None
    now = {
        "ts": ts, "age_sec": round(max(time.time() - ts, 0.0)), "source": "memory",
        "speed_kmh": snap.get("speed_kmh"), "shift": snap.get("shift"),
        # The gear as the car sent it: "shift" reads an invalid or not yet
        # heard gear as P, which is right for ending a drive but is not the
        # car saying Park (Auto Spot took a photo at a light in D, 24 Nov).
        "gear_raw": car.get("Gear") if isinstance(car.get("Gear"), str) else None,
        # The car's newest speed reading was invalid (stopping): Auto Spot
        # reads the car as standing, the gauge is left as it was.
        "speed_inv": bool(car.get("_spd_inv")),
        "odo_km": snap.get("odo_km"), "energy_kwh": snap.get("energy_kwh"),
        "battery_level": snap.get("battery_level"), "soc": snap.get("soc"),
        "range_km": snap.get("range_km"), "out_temp": snap.get("out_temp"),
        "climate_on": snap.get("climate_on"), "charging": snap.get("charging"),
        "power_kw": power,
        # The brake pedal, where the car streams it (the relay's level-3
        # field set): wakes the page's dimmed screen.
        # A pressed reading counts for 2 minutes at most: the car sends the
        # pedal only when it changes, and a missed release must not hold the
        # page's screen bright for the rest of the drive.
        "brake": (car.get("BrakePedal") if isinstance(car.get("BrakePedal"), bool)
                  and (car.get("BrakePedal") is False
                       or time.time() - float((car.get("_kt") or {}).get("BrakePedal") or 0.0) < 120)
                  else None),
    }
    now.update(_live_position(car))
    # Rounded to what the page shows: this goes to the phone every second.
    for k, nd in (("speed_kmh", 1), ("odo_km", 3), ("energy_kwh", 3), ("range_km", 1),
                  ("battery_level", 1), ("soc", 1), ("ts", 1)):
        if isinstance(now.get(k), float):
            now[k] = round(now[k], nd)
    go = car.get("_go")
    stop = car.get("_stop")
    # A car that powered down in Park sends nothing more, so the drive is
    # closed here too once the wait in P has run out on the clock.
    if go and stop and time.time() - float(stop) > LIVE_TRIP_PARK_END_SEC:
        go = None
    # Silent for that long with no stop on record: the car powered down mid-
    # drive state and the page must not keep a drive open for it.
    if go and time.time() - ts > LIVE_TRIP_PARK_END_SEC:
        go = None
    summed = bool(go and go.get("e_int") is not None and go.get("_p") and snap.get("energy_kwh") is not None)
    if summed:
        # Energy from the summed pack power: it moves every second, where the
        # pack's energy reading moves in 0.02 kWh steps and could hold one
        # Wh/km figure for many seconds at town speeds.
        e_now = float(go["e_int"]) + go["_p"][1] * max(0.0, min(ts - go["_p"][0], 10.0)) / 3600.0
        base = 100.0
        go = {**go, "energy_kwh": base}
        snap = {**snap, "energy_kwh": base - max(e_now, 0.0)}
    trip = (sync_mod.live_trip(go, snap, cap, get_settings().drive_min_km, measured=summed)
            if go else None)
    if trip:
        # The top speed is watched every second here. live_trip also takes the
        # average as a floor for it, for a drive seen once a minute: over a
        # drive's first seconds, with the odometer a step ahead of the clock,
        # both read 1800 km/h.
        top = max(float(go.get("max_speed") or 0.0), float(snap.get("speed_kmh") or 0.0))
        if top > 0.0:
            trip["max_speed_kmh"] = round(top, 1)
            trip["avg_speed_kmh"] = min(trip["avg_speed_kmh"], trip["max_speed_kmh"])
    # Held at the last odometer tick only while moving. Once stopped the car's
    # own Current Drive keeps counting the energy spent standing (a wait in P
    # at 29 C is ~1.5 kW): its Wh/km rose from 183.6 to 226.8 over 11 minutes
    # parked. Held, this read 144 against the car's 170.1 at the end of a
    # morning drive, so a stopped car now uses the energy used so far.
    moving_now = float(snap.get("speed_kmh") or 0.0) > 0.5
    if trip and go and moving_now and go.get("_od") and go.get("odo_km") is not None:
        dist = go["_od"][0] - float(go["odo_km"])
        if dist >= max(get_settings().drive_min_km, 0.1) and go["_od"][1] > 0:
            trip["wh_per_km"] = round(go["_od"][1] * 1000.0 / dist, 1)
            trip["driving_wh_per_km"] = trip["wh_per_km"]
    if (trip and summed and trip.get("wh_per_km") is not None and trip["distance_km"] < 1.0
            and trip["wh_per_km"] < sync_mod.MIN_PLAUSIBLE_WH_PER_KM):
        # Over a drive's first few hundred metres so low a rate is the
        # odometer a step ahead of the energy, not a descent.
        trip["wh_per_km"] = trip["driving_wh_per_km"] = None
    if trip and go and go.get("_p"):
        trip["regen_kwh"] = round(float(go.get("e_regen") or 0.0), 2)
    if trip and _WHKM_CAL.get("factor") and trip.get("wh_per_km") is not None:
        trip["wh_per_km_measured"] = trip["wh_per_km"]
        trip["wh_per_km"] = _whkm_calibrated(trip["wh_per_km"])
        trip["driving_wh_per_km"] = trip["wh_per_km"]
    # The car reports HvacPower Off as it wakes and, about a minute later, On
    # once climate starts; it sends the field only when it changes, and that
    # second report has been lost (19 Nov 06:49 Off, then nothing for a whole
    # drive with the A/C running). An Off from the drive's first minutes with
    # nothing since is that wake-up reading, not a verdict: unknown, so the
    # page shows no Climate rather than a wrong "off".
    # Only while the fan speed (resent by the car every few minutes) is not
    # streaming or is older: then it, not this guess, decides.
    kt_ = car.get("_kt") or {}
    if (go and now.get("climate_on") is False
            and float(kt_.get("HvacFanSpeed") or 0.0) < float(kt_.get("HvacPower") or 0.0) + 1):
        hv_t = float(kt_.get("HvacPower") or 0.0)
        if hv_t and hv_t <= float(go.get("ts") or 0.0) + CLIMATE_WAKE_OFF_SEC:
            now["climate_on"] = None
    return {"driving": trip is not None, "vin": vin, "trip": trip, "now": now,
            "nav": _live_nav(car), "server_ts": round(time.time(), 1)}


LIVE_CRAWL_KMH = 10.0

# Pack power older than this is not shown as the car's power now.
LIVE_POWER_STALE_SEC = 30

# An HvacPower Off reported this soon after the drive began (or before it),
# with no report since, is the car's wake-up reading: see live_now's end.
CLIMATE_WAKE_OFF_SEC = 180


def _live_position(car: dict) -> dict:
    """Where the car is and which way it points, for the Live page's map."""
    loc = car.get("Location")
    if not isinstance(loc, dict):
        return {}
    kt = car.get("_kt") or {}
    out = {"lat": round(float(loc["latitude"]), 6), "lon": round(float(loc["longitude"]), 6),
           # To a tenth: the page moves the arrow on from the fix by this much.
           "loc_age_sec": round(max(time.time() - float(kt.get("Location") or 0.0), 0.0), 1)}
    hd = car.get("GpsHeading")
    # The car's own heading, however old: a parked car still faces the way
    # it last reported (the car sends the field only when it changes); else
    # the bearing between its last fixes. A fresh bearing from moving wins
    # over a heading from before the car moved.
    hd_t, brg_t = float(kt.get("GpsHeading") or 0.0), float(car.get("_brg_t") or 0.0)
    if hd is not None and (car.get("_brg") is None or hd_t >= brg_t - 5):
        out["heading"] = round(float(hd) % 360.0, 1)
    elif car.get("_brg") is not None:
        out["heading"] = round(float(car["_brg"]), 1)
    return out


def _live_nav(car: dict) -> dict | None:
    """The car's active navigation, or None: destination, time and distance
    to go, the battery % the car expects on arrival, and a tag for the route
    (the points themselves come from /api/live/route, only when it changes)."""
    kt = car.get("_kt") or {}
    have = [k for k in _LIVE_NAV_KEYS if car.get(k) is not None
            or (k == "RouteLine" and car.get("_route_v"))]
    if not have:
        return None
    newest = max(float(kt.get(k) or 0.0) for k in have)
    if time.time() - newest > LIVE_NAV_STALE_SEC:
        return None
    dest = car.get("DestinationLocation")
    miles = car.get("MilesToArrival")
    # Counted down between the car's updates: km by the odometer since the
    # car's figure, minutes by the clock, so the page moves every second.
    if miles is not None and car.get("_nav_odo") is not None and car.get("Odometer") is not None:
        miles = max(0.0, float(miles) - max(0.0, float(car["Odometer"]) - float(car["_nav_odo"])))
    mins = car.get("MinutesToArrival")
    if mins is not None:
        mins = max(0.0, float(mins) - max(0.0, time.time() - float(kt.get("MinutesToArrival") or time.time())) / 60.0)
    nav = {
        "name": car.get("DestinationName") or None,
        "dest_lat": round(float(dest["latitude"]), 6) if isinstance(dest, dict) else None,
        "dest_lon": round(float(dest["longitude"]), 6) if isinstance(dest, dict) else None,
        "minutes": round(mins, 1) if mins is not None else None,
        "km": round(float(miles) * sync_mod.MILES_TO_KM, 1) if miles is not None else None,
        "arrive_pct": (round(float(car["ExpectedEnergyPercentAtTripArrival"]), 1)
                       if car.get("ExpectedEnergyPercentAtTripArrival") is not None else None),
        "delay_min": (round(float(car["RouteTrafficMinutesDelay"]), 1)
                      if car.get("RouteTrafficMinutesDelay") is not None else None),
        "route_v": car.get("_route_v") or navroute.route_version(car.get("RouteLine")),
    }
    # Arrived: the car normally ends the route itself, but one that goes to
    # sleep first leaves it standing. In Park within 200 m of the end, it is over.
    if (nav["km"] is not None and nav["km"] <= 0.2
            and (car.get("Gear") or "") in ("ShiftStateP", "P")):
        return None
    # Navigation with nothing to show (only a stray origin, say) is none.
    if nav["dest_lat"] is None and nav["minutes"] is None and nav["km"] is None and not nav["route_v"]:
        return None
    return nav


_ROUTE_CACHE: dict[str, tuple] = {}
ROUTE_NEAR_CAR_KM = 20.0
ROUTE_SHORT_CHARS = 64        # a RouteLine this short is a point or two, not a route
ROUTE_RAW_SHOW_CHARS = 2000   # an unreadable RouteLine up to this size is shown as sent, to be read off


_ROUTE_LAST: dict[str, tuple[list, str]] = {}   # vin -> the last route that read, for traffic-only updates
BAD_ROUTES_KEEP = 5
BAD_ROUTE_MAX_CHARS = 4000
_BAD_ROUTES_SEEN: set[str] = set()


def _bad_route_keep(v: str, raw: str, how: str, here) -> None:
    """Keep a route the app could not read, as the car sent it (once per
    route, the newest few), so it can be read after the drive: the note on
    the map lasts only while the car is still sending that route. Own
    session; never raises."""
    if v in _BAD_ROUTES_SEEN or len(raw) > BAD_ROUTE_MAX_CHARS:
        return
    _BAD_ROUTES_SEEN.add(v)
    from ..database import SessionLocal
    try:
        with SessionLocal() as s:
            try:
                kept = _json_mod.loads(state.get(s, state.BAD_ROUTES_KEY) or "[]") or []
            except ValueError:
                kept = []
            kept = [r for r in kept if isinstance(r, dict) and r.get("v") != v]
            kept.append({"v": v, "at": sync_mod.now_local().isoformat(timespec="seconds"),
                         "chars": len(raw), "format": how, "raw": raw,
                         "car": [round(here[0], 5), round(here[1], 5)] if here else None})
            state.put(s, state.BAD_ROUTES_KEY, _json_mod.dumps(kept[-BAD_ROUTES_KEEP:]))
            s.commit()
    except Exception:   # noqa: BLE001 - a record for diagnosis, never a failed answer
        pass


@router.get("/live/route")
def live_route(vin: str | None = Query(None), bad: int = Query(0)):
    """The active navigation route as [[lat, lon], ...] (at most
    navroute.ROUTE_MAX_POINTS), decoded once per route and kept in memory.

    ``bad=1`` lists the last few routes the app could not read, as the car
    sent them, each with what the reader now makes of it."""
    if bad:
        from ..database import SessionLocal
        try:
            with SessionLocal() as s:
                kept = _json_mod.loads(state.get(s, state.BAD_ROUTES_KEY) or "[]") or []
        except Exception:   # noqa: BLE001
            kept = []
        for r in kept:
            pts, how = navroute.decode_route_info(r.get("raw"))
            r["reads_now"] = how if pts else "still unreadable"
            r["points_now"] = len(pts or [])
        return {"unreadable_routes": kept}
    target = vin or _live_latest_vin()
    with _LIVE_LOCK:
        car = (_LIVE_MEM.get(target) or {}) if target else {}
        raw = car.get("RouteLine")
        loc = car.get("Location")
        loc_t = float((car.get("_kt") or {}).get("Location") or 0.0)
    v = navroute.route_version(raw)
    if not v:
        # Why there is no line: the car has sent no route (none set, or the
        # car's configuration has no RouteLine yet), as opposed to one that
        # could not be read.
        return {"v": None, "points": [], "raw_chars": 0, "reason": "no RouteLine from the car"}
    got = _ROUTE_CACHE.get(v)
    if got is None:
        pts, how = navroute.decode_route_info(raw)
        got = (pts or [], how)
        _ROUTE_CACHE.clear()          # one route at a time is all the page needs
        _ROUTE_CACHE[v] = got
    pts, how = got
    if pts:
        _ROUTE_LAST[target] = (pts, how)
    elif how == navroute.TRAFFIC_ONLY and target in _ROUTE_LAST:
        # The car sent the traffic along its route and not the route: the
        # route it last sent still stands (until a destination change, when
        # the car sends a new line, or the route ends).
        pts, how = _ROUTE_LAST[target][0], "traffic update; the route as last sent"
    # The car is on its own route: a reading that passes nowhere near where
    # the car is (with a fix from the last 10 minutes) is not its route.
    try:
        here = (float(loc["latitude"]), float(loc["longitude"])) if isinstance(loc, dict) else None
    except (KeyError, TypeError, ValueError):
        here = None                   # a location missing a coordinate: no check, no error
    if pts and here and time.time() - loc_t < 600:
        step = max(1, len(pts) // 400)
        near = min((haversine_km(f"{here[0]}, {here[1]}", f"{p[0]}, {p[1]}") or 1e9)
                   for p in pts[::step] + [pts[-1]])
        if near > ROUTE_NEAR_CAR_KM:
            pts, how = [], f"{how}, but it passes {near:.0f} km from the car"
    out = {"v": v, "points": pts, "raw_chars": len(raw), "format": how}
    if not pts:
        if not how.endswith("from the car") and how != navroute.TRAFFIC_ONLY:
            _bad_route_keep(v, raw, how, here)
        out["reason"] = "RouteLine arrived but did not decode as a route"
        # An unreadable value is shown as sent (up to a size), so what the car
        # sent can be read off this page and the format worked out.
        if len(raw) <= ROUTE_RAW_SHOW_CHARS:
            out["raw"] = raw
    return out


@router.get("/live")
def live_now(
    vin: str | None = Query(None),
    capacity_kwh: float | None = Query(None, gt=20, lt=200, allow_inf_nan=False),
    view: int = Query(0),
    debug: int = Query(0),
):
    """The car right now, for the live driving view — from the telemetry
    stream in memory, never the database. The trip readout (distance, time,
    energy since leaving Park) is tracked in memory too (_live_mem_fold).
    ``power_kw`` is pack voltage x current when the car streams them,
    discharge positive.

    ``view=1`` marks a request from the Live page itself (its polling
    fallback), which counts as the page being on screen; the garage's live
    line asks without it."""
    if view:
        target = vin or _live_latest_vin()
        closed = _live_touch(target, "poll") if target else None
        if closed:
            _record_live_view(target, *closed)
    if debug:
        # What the page's answer is built from, raw: for diagnosing a Live
        # page that disagrees with the car. Same gate as every API; the VIN
        # is cut to its last six characters.
        target = vin or _live_latest_vin()
        car = dict(_LIVE_MEM.get(target) or {}) if target else {}
        keep = ("Gear", "VehicleSpeed", "Odometer", "EnergyRemaining", "BatteryLevel",
                "BrakePedal", "PackVoltage", "PackCurrent", "_t", "_ts", "_seen", "_v", "_sign", "_stop")
        go = car.get("_go")
        return {
            "vin_tail": (target or "")[-6:], "server_ts": round(time.time(), 1),
            "car": {k: car.get(k) for k in keep},
            "field_ages_s": {k: round(time.time() - float(t), 1)
                             for k, t in (car.get("_kt") or {}).items()
                             if k in ("Gear", "VehicleSpeed", "Odometer", "PackCurrent")},
            "go": ({k: go.get(k) for k in ("ts", "odo_km", "energy_kwh", "max_speed")}
                   if isinstance(go, dict) else None),
            "answer": _live_payload_safe(vin, capacity_kwh),
        }
    return _live_payload_safe(vin, capacity_kwh)


LIVE_VIEWS_MAX = 200
# A spell of the Live page on screen: from its first request or stream frame
# to its last, joined across gaps up to LIVE_SPELL_GAP seconds (a signal drop
# while the phone reconnects). Kept in memory while it runs and saved once it
# ends; the page asks either over the stream or, when that goes quiet, once a
# second, and both count.
LIVE_SPELL_GAP = 20.0
LIVE_SPELL_MIN = 10.0
_LIVE_SPELLS: dict[str, list] = {}     # vin -> [start, last, stream_n, poll_n]
_LIVE_SPELL_LOCK = threading.Lock()


def _live_touch(vin: str, kind: str = "stream"):
    """The Live page asked for this car just now, over the stream or by
    polling. Returns (start, last, stream_n, poll_n) of a spell that this call
    finds ended, for the caller to save, else None. The two counts say which
    way the page was being fed: a phone that mostly polls is one whose stream
    does not hold."""
    now = time.time()
    i = 2 if kind == "stream" else 3
    with _LIVE_SPELL_LOCK:
        sp = _LIVE_SPELLS.get(vin)
        if sp and now - sp[1] <= LIVE_SPELL_GAP:
            sp[1] = now
            sp[i] += 1
            return None
        fresh = [now, now, 0, 0]
        fresh[i] = 1
        _LIVE_SPELLS[vin] = fresh
    return tuple(sp) if sp and sp[1] - sp[0] >= LIVE_SPELL_MIN else None


def _live_flush_spells() -> None:
    """Save every spell that has gone quiet. Called from the health check
    (a cron hits it every few minutes) and when the views are read, so a
    spell is on record soon after it ends even if the page never asks again."""
    now = time.time()
    done = []
    with _LIVE_SPELL_LOCK:
        for vin, sp in list(_LIVE_SPELLS.items()):
            if now - sp[1] > LIVE_SPELL_GAP:
                done.append((vin, *sp))
                del _LIVE_SPELLS[vin]
    for vin, start, end, ns, np_ in done:
        if end - start >= LIVE_SPELL_MIN:
            _record_live_view(vin, start, end, ns, np_)


def _record_live_view(vin: str, start: float, end: float, ns: int = 0, np_: int = 0) -> None:
    """Remember one spell of the Live page on screen (see
    state.TELEMETRY_LIVE_VIEWS_KEY): [vin, open, close, stream_n, poll_n].
    Never raises."""
    from ..database import SessionLocal

    try:
        with SessionLocal() as s:
            try:
                views = _json_mod.loads(state.get(s, state.TELEMETRY_LIVE_VIEWS_KEY) or "[]") or []
            except ValueError:
                views = []
            cut = time.time() - 30 * 86400
            views = [v for v in views if isinstance(v, list) and len(v) >= 3 and v[2] >= cut]
            views.append([vin, round(start, 1), round(end, 1), int(ns), int(np_)])
            state.put(s, state.TELEMETRY_LIVE_VIEWS_KEY, _json_mod.dumps(views[-LIVE_VIEWS_MAX:]))
    except Exception:   # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("recording a live view failed")


@router.get("/live/views")
def live_views(days: float = Query(3, gt=0, le=30, allow_inf_nan=False), session: Session = Depends(get_session)):
    """When the Live page was on screen in the last ``days``, for the trip
    list to say how long it was watched during each drive, and how it was fed:
    [[vin, open_ts, close_ts, stream_n, poll_n], ...], the spell still running
    included."""
    _live_flush_spells()
    try:
        views = _json_mod.loads(state.get(session, state.TELEMETRY_LIVE_VIEWS_KEY) or "[]") or []
    except ValueError:
        views = []
    cut = time.time() - days * 86400
    out = [v for v in views if isinstance(v, list) and len(v) >= 3 and v[2] >= cut]
    with _LIVE_SPELL_LOCK:
        out += [[vin, round(sp[0], 1), round(sp[1], 1), sp[2], sp[3]]
                for vin, sp in _LIVE_SPELLS.items() if sp[1] - sp[0] >= 1.0]
    return out


@router.get("/live/stream")
async def live_stream(
    request: Request,
    vin: str | None = Query(None),
    capacity_kwh: float | None = Query(None, gt=20, lt=200, allow_inf_nan=False),
):
    """The same answer as /api/live, pushed the instant a record arrives
    (Server-Sent Events), so the page shows each reading as the relay
    delivers it instead of on its next poll. Memory only, like /api/live: a
    connection costs the database nothing. A comment line every 15 s keeps
    proxies from closing a quiet connection, and the stream ends after an
    hour so a forgotten tab does not hold one open for ever (the page simply
    reconnects)."""
    import asyncio

    from fastapi.responses import StreamingResponse

    async def events():
        # A frame goes out the moment the stream opens (the sentinel never
        # equals a real counter): otherwise a parked car with nothing new to
        # say left the page waiting 15 s for its first frame, polling meanwhile.
        last_v, last_beat, opened = object(), time.monotonic(), time.monotonic()
        last_touch = 0.0
        while time.monotonic() - opened < 3600:
            if await request.is_disconnected():
                return
            target = vin or _live_latest_vin()
            # The Live page is on screen while this connection is open: noted
            # once a second (see _live_touch), so a drop that never closes
            # the connection cleanly still leaves the spell it was.
            if target and time.monotonic() - last_touch >= 1.0:
                last_touch = time.monotonic()
                closed = _live_touch(target)
                if closed:
                    await asyncio.to_thread(_record_live_view, target, *closed)
            car = _LIVE_MEM.get(target) if target else None
            v = (car or {}).get("_v")
            if v != last_v:
                last_v = v
                last_beat = time.monotonic()
                yield "data: " + _json_mod.dumps(_live_payload_safe(target, capacity_kwh)) + "\n\n"
            elif time.monotonic() - last_beat > 15:
                last_beat = time.monotonic()
                # The age on screen keeps counting while the car is quiet.
                yield "data: " + _json_mod.dumps(_live_payload_safe(target, capacity_kwh)) + "\n\n"
            await asyncio.sleep(0.1)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.api_route("/telemetry/charge-end-level", methods=["GET", "POST"])
def telemetry_charge_end_level(
    apply: bool = Query(False),
    session: Session = Depends(get_session),
):
    """Read the newest streamed charge's end % from the car as it stands now.

    For a charge that closed before the post-close reading existed (charge 92
    was stored at 84.0 against the car's 85). The car's latest BatteryLevel
    and EnergyRemaining are one same-instant pair, and parking since the
    charge moves both along the same line, so that pair can end the session's
    capacity measure. It stands for the end % only while nothing has been
    driven since: a trip would have used some of it.
    """
    import json as _json

    try:
        charges = _json.loads(
            state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
        latest = _json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
        trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
        cshadows = _json.loads(
            state.get(session, state.TELEMETRY_CHARGE_SHADOW_KEY) or "{}") or {}
        tshadows = _json.loads(
            state.get(session, state.TELEMETRY_SHADOW_KEY) or "{}") or {}
    except ValueError:
        return {"applied": False, "why": "a telemetry store would not read"}
    if not charges:
        return {"applied": False, "why": "no streamed charge stored"}
    c = charges[-1]
    vin = c.get("vin")
    car = latest.get(vin) if isinstance(latest, dict) else None
    ts = _telemetry_ts(car.get("_ts")) if isinstance(car, dict) else None
    out = {"charge_start": c.get("start_time"), "charge_end": c.get("end_time"),
           "soc_end_was": c.get("soc_end"), "soc_end_via": c.get("soc_end_via"),
           "level_pair_end_was": c.get("level_pair_end")}
    if not ts:
        return {**out, "applied": False, "why": "no current reading from the car"}
    snap = sync_mod.snapshot_from_telemetry(car, ts)
    level, energy = snap.get("battery_level"), snap.get("energy_kwh")
    out["now"] = {"at": sync_mod._dt(ts).isoformat(timespec="seconds"),
                  "level": level, "energy_kwh": energy}
    driven = [t for t in trips if t.get("vin") == vin
              and float(t.get("start_ts") or 0.0) > float(c.get("end_ts") or 0.0)]
    pair_end = c.get("level_pair_end")
    # The energy can only have drifted down by what a parked car uses. More
    # than that and something used it — on 11 Oct a drive still under way,
    # not yet a finished trip, took charge 92 to 81.49%.
    drop = (float(pair_end[1]) - float(energy)
            if pair_end and len(pair_end) == 2 and energy is not None else None)
    why = ("the car has been driven since this charge" if driven
           else "the car is on a drive now" if (tshadows.get(vin) or {}).get("open")
           else (f"the pack has used {drop:.2f} kWh since the charge, more than "
                 "parking accounts for") if drop is not None and drop > CHARGE_END_PARKED_KWH
           else "the car is charging again" if (cshadows.get(vin) or {}).get("open")
           else "no current % and energy from the car" if level is None or energy is None
           else "the car's reading is older than the charge" if ts <= float(c.get("end_ts") or 0.0)
           else None)
    if why:
        return {**out, "applied": False, "why": why}
    out["soc_end_now"] = round(float(level), 2)
    if not apply:
        return {**out, "applied": False, "would_apply": True}
    c.setdefault("before_end_level", {"soc_end": c.get("soc_end"),
                                      "soc_end_via": c.get("soc_end_via"),
                                      "level_pair_end": c.get("level_pair_end")})
    _apply_charge_end_levels(charges, [{"start_ts": c["start_ts"], "level": level,
                                        "energy": energy}])
    state.put(session, state.TELEMETRY_CHARGES_KEY, _json.dumps(charges))
    session.commit()
    promoted = _promote_shadow_charges(session, apply=True)
    return {**out, "applied": True,
            "row": next(({"action": p.get("action"), "corrections": p.get("corrections")}
                         for p in promoted if p.get("start") == c.get("start_time")), None)}


@router.api_route("/telemetry/promote-charges", methods=["GET", "POST"])
def telemetry_promote_charges(
    apply: bool = Query(False),
    days: int = Query(PROMOTE_MAX_DAYS, ge=1, le=90),
    session: Session = Depends(get_session),
):
    """Write streamed charging sessions that polling never recorded.

    Adds only — a polled charge is left exactly as it is, energy included.
    Which of the car's counters matches its own "Added" display is not settled
    (see CHARGE_ENERGY_SOURCE), and re-pricing a consistent history on an
    unsettled answer moves every trip costed from it. This fills the gaps.

    Plans by default. The preview lists all four counters per session beside
    the one that would be written, because the choice between them is the
    open question and a preview showing only the winner would hide what a
    person needs to judge it against their own charge.
    """
    changed = _promote_shadow_charges(session, apply=apply, days=days)
    adds = sum(1 for c in changed if c.get("action") == "add")
    if not apply:
        corrects = sum(1 for c in changed if c.get("action") == "correct")
        return {
            "would_add": adds,
            "would_correct": corrects,
            "already_recorded": len(changed) - adds - corrects,
            "energy_source": CHARGE_ENERGY_SOURCE,
            "charges": changed,
            "note": ("Nothing written. Add &apply=true to carry these across. "
                     "energy_source names which counter would be used, and "
                     "counters shows all four so it can be judged."),
        }
    return {"added": adds,
            "corrected": sum(1 for c in changed if c.get("action") == "correct"),
            "charges": changed}


@router.api_route("/telemetry/drop-promoted", methods=["GET", "POST"])
def telemetry_drop_promoted(
    apply: bool = Query(False),
    days: int = Query(PROMOTE_MAX_DAYS, ge=1, le=90),
    session: Session = Depends(get_session),
):
    """Delete drive rows that promotion ADDED, keeping ones it corrected.

    Written to clear up after itself. Promotion ran automatically for about
    fourteen sync ticks while it could not recognise the rows it had written
    the tick before — identity was decided by float equality on a timestamp
    that does not survive a round trip to Postgres — so it added the same
    fourteen journeys again on every tick. Around 198 drives that never
    happened.

    Only rows promotion created: source is telemetry AND polled_km is null,
    which means no polled row was corrected to make it. A corrected row is
    left alone here and belongs to /api/telemetry/unpromote, which puts
    polling's figures back rather than deleting anything.

    Deleting real driving history is exactly the operation that should not be
    easy, so this previews unless asked, counts what it would remove, and
    names the days it touches.
    """
    since = sync_mod.now_local() - timedelta(days=days)
    rows = session.scalars(
        select(Drive).where(Drive.start_time >= since,
                            Drive.source == "telemetry",
                            Drive.polled_km.is_(None),
                            Drive.shadow_start_ts.is_not(None))
        .order_by(Drive.start_time)
    ).all()

    by_day: dict[str, int] = {}
    for row in rows:
        day = row.start_time.date().isoformat()
        by_day[day] = by_day.get(day, 0) + 1
    listing = [{"id": r.id, "start": r.start_time.isoformat(timespec="seconds"),
                "km": round(r.distance_km or 0.0, 3)} for r in rows[:40]]

    if not apply:
        return {"would_drop": len(rows), "by_day": by_day,
                "first_40": listing,
                "note": "Nothing deleted. Add &apply=true to remove these.",
                "how": "Add &apply=true to this URL to delete them."}
    for row in rows:
        session.delete(row)
    session.commit()
    return {"dropped": len(rows), "by_day": by_day}


@router.api_route("/telemetry/unpromote", methods=["GET", "POST"])
def telemetry_unpromote(
    apply: bool = Query(False),
    days: int = Query(PROMOTE_MAX_DAYS, ge=1, le=90),
    session: Session = Depends(get_session),
):
    """Put back what polling said, on rows telemetry corrected.

    The promise made when polled_km and polled_kwh were added was that they
    were "also the way back". They were not, until this existed — and the
    first preview against the real history was wrong in a way the code did
    not explain, which is exactly when a way back stops being a nicety.

    Restores distance and energy, clears source and shadow_start_ts so the
    row is a polled row again, and leaves rows telemetry ADDED alone: those
    have nothing to go back to, and deleting a journey the car really drove
    is a worse answer than keeping one whose figures are argued about.
    Previews unless asked to apply.
    """
    since = sync_mod.now_local() - timedelta(days=days)
    rows = session.scalars(
        select(Drive).where(Drive.start_time >= since,
                            Drive.source == "telemetry").order_by(Drive.start_time)
    ).all()

    restored, added = [], []
    for row in rows:
        if row.polled_km is None:
            added.append({"id": row.id, "km": round(row.distance_km or 0.0, 3),
                          "start": row.start_time.isoformat(timespec="seconds")})
            continue
        restored.append({"id": row.id,
                         "start": row.start_time.isoformat(timespec="seconds"),
                         "km": [round(row.distance_km or 0.0, 3),
                                round(row.polled_km, 3)],
                         "kwh": [round(row.energy_used_kwh or 0.0, 3),
                                 round(row.polled_kwh or 0.0, 3)]})
        if apply:
            row.distance_km = row.polled_km
            row.energy_used_kwh = row.polled_kwh or 0.0
            row.polled_km = row.polled_kwh = None
            row.shadow_start_ts = None
            row.source = ""
    if apply and restored:
        session.commit()

    body = {"restored": len(restored), "trips": restored,
            # Named rather than silently skipped: after this runs they are
            # the only telemetry rows left, and someone reading the history
            # should know why.
            "kept_because_polling_never_saw_them": added}
    if not apply:
        body["note"] = "Nothing written. Add &apply=true to restore these."
    return body


@router.get("/telemetry/charges")
def telemetry_charges(
    limit: int = Query(40, ge=1, le=TELEMETRY_TRIPS_MAX),
    session: Session = Depends(get_session),
):
    """Charging sessions as the stream saw them, with all three meters.

    Not a replacement for the polled charge history and not wired into it.
    This exists to answer one question that has kept energy_added_kwh at zero
    since telemetry was turned on: the car reports a wall meter and a pack
    meter, they disagree by about five percent because that is what the
    onboard charger loses, and nobody knows which of them the polled history
    has been storing all along.

    kwh_wall     ACChargingEnergyIn — what the meter on the wall charged for
    kwh_pack_meter DCChargingEnergyIn — what got past the converter. Despite
                 the name it runs on an AC charge too; the names describe the
                 side of the converter, not the socket
    kwh_pack_level the rise in EnergyRemaining, which is the pack's own level
                 rather than a meter of anything, and the coarsest of the
                 three at a 0.02 kWh step

    Read the car's own "Added" figure after a session and whichever column
    matches is the answer. Until then this asserts nothing: pricing every
    charge in the history on a guess would be wrong in a way nobody would
    ever see.
    """
    import json as _json

    _settle_shadows(session)
    try:
        charges = _json.loads(state.get(session, state.TELEMETRY_CHARGES_KEY) or "[]") or []
    except ValueError:
        charges = []
    return {"charges": len(charges), "recent": charges[-limit:]}


@router.get("/telemetry/modes")
def telemetry_modes(
    limit: int = Query(60, ge=1, le=TELEMETRY_MODES_MAX),
    field: str = Query(""),
    session: Session = Depends(get_session),
):
    """When the car changed its mind about what it was doing.

    BMSState, CenterDisplay, Gear and the rest are streamed only when they
    change, so the running composite holds the current value and nothing holds
    the moment it moved. That moment is the whole question here: a car sitting
    in Park with its driver still aboard is ambiguous to this app for ten
    minutes by a timer, while the car itself evidently decides at some point
    that the journey is over — it applies Easy Entry, and its own Current
    Drive panel resets. If BMSState leaves Drive, or CenterDisplay leaves
    DisplayStateDriving, that is the car's own answer, and worth far more than
    a threshold picked by hand.

    Nothing reads this yet. It is here to be looked at.
    """
    import json as _json

    modes = []
    # The log, then the tail not yet folded into it.
    for key in (state.TELEMETRY_MODES_KEY, state.TELEMETRY_MODES_TAIL_KEY):
        try:
            modes += _json.loads(state.get(session, key) or "[]") or []
        except ValueError:
            pass
    modes = modes[-TELEMETRY_MODES_MAX:]
    # changes is the whole log; matching is what the filter left. Reporting
    # only the filtered count made an empty filter indistinguishable from an
    # empty log — asked for DetailedChargeState mid-charge, this answered
    # {"changes": 0, "recent": []}, which reads as the log having been wiped
    # rather than as that one field not having moved yet.
    matching = [m for m in modes if not field or m.get("field") == field]
    return {"changes": len(modes), "field": field or None,
            "matching": len(matching),
            "watching": list(TELEMETRY_MODE_FIELDS),
            "recent": matching[-limit:]}


@router.get("/telemetry/gaps")
def telemetry_gaps(
    limit: int = Query(40, ge=1, le=TELEMETRY_GAPS_MAX),
    session: Session = Depends(get_session),
):
    """Stretches the car said nothing.

    Most of these are a parked car asleep, and mean nothing. The ones that
    matter fall inside a journey: a gear change made out of coverage is never
    transmitted, so a car that parks underground and drives off again ten
    minutes later leaves no trace of either event, and the journey reads as
    one unbroken drive. Measured: a park at 17:39 and the departure that
    followed it are both simply absent from the record.

    The silence cannot recover what was lost. It can say that something was
    lost, which is the difference between an answer that is wrong and one that
    admits it does not know.

    Unless it was not lost. Fleet Telemetry buffers while the car is out of
    coverage and replays afterwards, flagging each replayed record isResend,
    and the trip machine counts every record that arrives older than one it
    has already read and then discards it. That count is `replayed` below,
    and it is the whole question: at zero, the car sends nothing after a
    blackout and the missing distance is genuinely gone; above zero, the car
    does send it and this app is throwing it away. Nothing should be built on
    top of a guess about which, so the counter is reported rather than acted
    on.
    """
    import json as _json

    try:
        gaps = _json.loads(state.get(session, state.TELEMETRY_GAPS_KEY) or "[]") or []
    except ValueError:
        gaps = []
    try:
        shadows = _json.loads(state.get(session, state.TELEMETRY_SHADOW_KEY) or "{}") or {}
    except ValueError:
        shadows = {}
    replayed = {vin: int((sh or {}).get("out_of_order") or 0)
                for vin, sh in shadows.items() if isinstance(sh, dict)}

    # Which silences contain a journey.
    #
    # This is the whole difference between a sleeping car and a dead bridge,
    # and both halves of it were already here — the gap list and the drive
    # history — never crossed. Every gap in this log reads alike: a parked car
    # says nothing, and so does a receiver that has stopped.
    #
    # A gap with a drive inside it does not. Measured, 8 September: the stream
    # went quiet at 17:39 and returned at 06:39, which looks exactly like an
    # overnight sleep — except three journeys were driven inside it, 9.2 km
    # that only polling recorded. It surfaced three days later as an odometer
    # discontinuity, because nothing looks for this.
    #
    # Retrospective, unlike the bridge-quiet alert, which can only catch a
    # fault while a poll happens to be looking. This finds one after the fact,
    # from evidence already on record — and once polling stops writing, a
    # journey lost this way leaves no row at all, so the gap is the only place
    # it will ever be visible.
    # Per car. A gap belongs to one vehicle, and matching it against every
    # drive on the account would let one car's journeys mark another car's
    # silence as a fault. Entries written before gaps carried a vin have none;
    # those are matched against everything, which is the truth about them —
    # there was one car when they were written.
    vin_to_vehicle = {v.vin: v.id for v in session.scalars(select(Vehicle)).all() if v.vin}
    drives = session.scalars(select(Drive).order_by(Drive.start_time)).all()
    marked = []
    for g in gaps[-limit:]:
        row = dict(g)
        try:
            a = datetime.fromisoformat(str(g.get("from")))
            b = datetime.fromisoformat(str(g.get("to")))
        except (TypeError, ValueError):
            marked.append(row)
            continue
        want = vin_to_vehicle.get(g.get("vin"))
        inside = [d for d in drives
                  if d.start_time and d.end_time
                  and (want is None or d.vehicle_id == want)
                  and d.start_time >= a and d.end_time <= b]
        row["drives_inside"] = len(inside)
        row["km_inside"] = round(sum(d.distance_km or 0.0 for d in inside), 3)
        # Named for what it means rather than what it measures. A silence the
        # car drove through is a silence something was missed in.
        row["missed_journeys"] = bool(inside)
        marked.append(row)
    return {"gaps": len(gaps), "over_seconds": TELEMETRY_GAP_MIN_SEC,
            "replayed": replayed, "replayed_total": sum(replayed.values()),
            # The count that matters. Zero means every silence here was a
            # parked car; anything else is a stream that missed a journey.
            "gaps_with_journeys": sum(1 for g in marked if g.get("missed_journeys")),
            "km_missed": round(sum(g.get("km_inside") or 0.0 for g in marked), 3),
            "recent": marked}


@router.get("/telemetry/compare")
def telemetry_compare(
    days: int = Query(14, ge=1, le=90),
    session: Session = Depends(get_session),
):
    """Shadow trips beside the polled trips they overlap.

    This is what decides whether telemetry takes over. Not a calendar: when
    distance agrees to within a percent or so and the starts telemetry catches
    are the ones polling was late for, it has earned the switch. Until then
    the polled rows remain the history and these remain an opinion.

    Matching is by time overlap rather than by identity, because the two
    sources disagree about exactly the thing being measured — where a trip
    begins. A polled trip that starts minutes after the car actually moved is
    the blind departure head this migration exists to remove, and it will show
    up here as a start_delta_min, not as a failure to match.
    """
    import json as _json

    # A trip whose stream ended when the car went to sleep is still open, and
    # would otherwise be missing from the very report asking where it went.
    _settle_shadows(session)
    try:
        shadow_trips = _json.loads(state.get(session, state.TELEMETRY_TRIPS_KEY) or "[]") or []
    except ValueError:
        shadow_trips = []

    # The car's own Current Drive panel, where one was recorded. It is the
    # referee rather than a third contestant: polling and telemetry are both
    # measured against it, because "which of our two numbers is right" is not
    # a question either of them can answer about itself.
    try:
        car_rows = _json.loads(state.get(session, state.CAR_READINGS_KEY) or "[]")
    except ValueError:
        car_rows = []
    car_by_drive = {int(r["drive_id"]): r for r in car_rows
                    if isinstance(r, dict) and r.get("drive_id") is not None}

    since = sync_mod.now_local() - timedelta(days=days)
    drives = session.scalars(
        select(Drive).where(Drive.start_time >= since).order_by(Drive.start_time)
    ).all()
    # Rows telemetry ADDED are not polling's answer to anything, and must not
    # stand in for one. Rows promotion CREATED used to be excluded here,
    # because pairing a telemetry trip with a row telemetry wrote would have
    # reported a delta of zero and added a perfect agreement to every median.
    #
    # That was right while the comparison was telemetry against polling. It is
    # wrong now that it is telemetry against the CAR: the row is no longer the
    # reference, it is only how a car reading is found — readings are recorded
    # against a drive id. Excluding these rows meant a trip polling never saw
    # could never be judged at all, which is precisely backwards, since those
    # are the journeys telemetry exists to capture.
    #
    # Measured, 11 September: the 11:48 trip was promoted as a new row, and
    # this filter hid it, so its car reading had nowhere to attach and the
    # trip reported drive_id null with no vs_car at all.


    def pct(new: float | None, old: float | None) -> float | None:
        if new is None or not old:
            return None
        return round((new - old) / old * 100.0, 1)

    # One unreadable shadow record must not cost the whole comparison. These
    # are written by a machine that has been changed several times while the
    # car kept streaming, so the store can hold rows from more than one shape
    # of this code — and the answer to "how did that drive go" should not be a
    # 500 because a record from three deploys ago is missing a key.
    try:
        gaps = _json.loads(state.get(session, state.TELEMETRY_GAPS_KEY) or "[]") or []
    except ValueError:
        gaps = []
    gap_spans = []
    for g in gaps:
        try:
            gap_spans.append((datetime.fromisoformat(g["from"]),
                              datetime.fromisoformat(g["to"]),
                              g.get("vin")))
        except (KeyError, TypeError, ValueError):
            continue

    vin_to_vehicle = {
        v.vin: v.id for v in session.scalars(select(Vehicle)).all() if v.vin}

    rows, matched_ids, skipped = [], set(), []
    prev_end_odo, unaccounted = None, 0.0
    for t in shadow_trips:
        try:
            t_start = sync_mod._dt(t["start_ts"])
            t_end = sync_mod._dt(t["end_ts"])
        except (KeyError, TypeError, ValueError, OSError) as exc:
            skipped.append({"record": str(t)[:120], "why": f"{type(exc).__name__}: {exc}"})
            continue
        if t_end < since:
            continue
        best = None
        # Only this car's drives. Two vehicles in one account are driven at
        # much the same times — a commute and a school run overlap almost
        # every morning — and matching on time alone would score one car's
        # telemetry against the other car's polled trip, which is not a
        # measurement of anything. Falls back to time alone when the streaming
        # VIN is not a linked vehicle, since then there is nothing to confuse
        # it with.
        want_vehicle = vin_to_vehicle.get(t.get("vin"))
        for d in drives:
            if d.id in matched_ids or not d.start_time or not d.end_time:
                continue
            if want_vehicle is not None and d.vehicle_id != want_vehicle:
                continue
            # Any overlap at all counts. The boundaries are the disagreement.
            if d.start_time <= t_end and t_start <= d.end_time:
                overlap = (min(d.end_time, t_end) - max(d.start_time, t_start))
                if best is None or overlap > best[1]:
                    best = (d, overlap)
        d = best[0] if best else None
        if d:
            matched_ids.add(d.id)
        try:
            row = _compare_row(t, d, t_start, car_by_drive, pct)
        except Exception as exc:  # noqa: BLE001 — name the bad record, keep the rest
            skipped.append({"record": t.get("start_time", str(t)[:60]),
                            "why": f"{type(exc).__name__}: {exc}"})
            continue
        # Distance the odometer says was driven between one trip and the next.
        # It should be nothing: a trip ends where the following one begins.
        # Anything here is real driving that no trip covers — a departure lost
        # while the car was out of coverage, or a boundary drawn wrongly. The
        # figure is reported rather than absorbed, because inventing a trip to
        # hold it would be a guess, and hiding it makes an incomplete record
        # look complete.
        gap = None
        if (prev_end_odo is not None and t.get("start_odo_km") is not None):
            gap = round(float(t["start_odo_km"]) - prev_end_odo, 3)
            gap = gap if gap > 0.001 else None
        row["telemetry"]["odo_gap_before_km"] = gap
        if gap:
            unaccounted += gap
        # Seconds of silence inside this journey. Not an error in itself — but
        # a boundary that falls in one is a boundary nobody saw, and the trip's
        # duration is then a lower bound rather than a measurement.
        # A trip is only charged with its own car's silence. Entries written
        # before gaps carried a vin have none, and are counted for everyone —
        # there was only one car then, so that is the truth about them.
        blackout = sum(
            (min(b, t_end) - max(a, t_start)).total_seconds()
            for a, b, gap_vin in gap_spans
            if a < t_end and t_start < b
            and (gap_vin is None or gap_vin == t.get("vin")))
        row["telemetry"]["blackout_sec"] = round(blackout) or None
        if t.get("end_odo_km") is not None:
            prev_end_odo = float(t["end_odo_km"])
        rows.append(row)

    # Trips the stream matched to a drive row. Named for what it is: the
    # polled FIGURES are gone from this report, but whether a streamed trip
    # found its row at all is still worth counting — an unmatched one is a
    # journey the history does not have.
    matched = [r for r in rows if r["drive_id"] is not None]
    # Judged against the CAR, which needs no polled row — the car's own screen
    # is independent of both sources. Gating this on a polled row tied the only
    # comparison that still means anything to the one that has stopped: at a
    # half-hourly cron polling records journeys wrongly or not at all, so as
    # its rows thin out the car comparison would have gone quiet with them and
    # looked like the accuracy report breaking.
    #
    # A row still qualifies only when its own figures are all present. Gating
    # on telemetry_km_pct alone let a trip through whose Wh/km is None — which
    # happens whenever the energy counter did not move — and percentile()
    # cannot order None against a float, so one such trip took down the whole
    # report.
    judged = [r for r in rows if r["vs_car"] and all(
        r["vs_car"][k] is not None for k in
        ("telemetry_km_pct", "telemetry_whkm_pct"))]
    # Two kinds of trip cannot judge anything, and averaging them in makes
    # the verdict worse rather than more cautious.
    #
    # A trip with no odometer bracket was measured before that fix existed;
    # its distance came from somewhere this app no longer uses, and it is
    # the -12.5% outlier dragging the median around. It is history, not a
    # live defect.
    #
    # A trip whose energy is mostly the 0.02 kWh step cannot say whether
    # anything is 3% out. Ten percent is where the step stops being noise
    # and starts being the figure.
    excluded = [{"start": r["telemetry"]["start"],
                 "why": ("no odometer bracket" if r["telemetry"]["odo"] is None
                         else "energy is "
                              f"{r['telemetry']['energy_unc_pct']}% quantisation")}
                for r in judged
                if r["telemetry"]["odo"] is None
                or (r["telemetry"]["energy_unc_pct"] or 0.0) > TELEMETRY_UNC_MAX_PCT]
    judged = [r for r in judged
              if r["telemetry"]["odo"] is not None
              and (r["telemetry"]["energy_unc_pct"] or 0.0) <= TELEMETRY_UNC_MAX_PCT]
    # Against the car, not against polling. These two medians used to be
    # telemetry-versus-polled — how far the streamed trip sat from the polled
    # one, and how much of its opening polling had missed. Both were questions
    # about polling, answerable only while polling was still measuring
    # properly, and neither says anything now: the polled row is either absent
    # or was recorded by a cron that sees a fraction of each journey.
    #
    # The car is the referee that does not depend on either source.
    km_deltas = [r["vs_car"]["telemetry_km_pct"] for r in judged
                 if r["vs_car"] and r["vs_car"]["telemetry_km_pct"] is not None]
    whkm_deltas = [r["vs_car"]["telemetry_whkm_pct"] for r in judged
                   if r["vs_car"] and r["vs_car"]["telemetry_whkm_pct"] is not None]

    return {
        "days": days,
        # Records the store held but this could not read. Empty is the normal
        # case; anything here names what went wrong with that one trip.
        "skipped": skipped,
        "telemetry_trips": len(rows),
        "matched": len(matched),
        # A streamed trip with no drive row is a journey the history does not
        # have. Expected only for something driven before promotion caught up.
        "unmatched": len(rows) - len(matched),
        # A drive row with no streamed trip: driven before the configuration
        # landed, or during a stream outage. Worth watching rather than
        # ignoring — it is the shape a bridge failure takes in this report.
        "no_stream": len([d for d in drives if d.id not in matched_ids]),
        # Judged, where the car has spoken. The car is the only reference that
        # does not come from this app, which is what makes it a referee rather
        # than a second opinion.
        "judged": len(judged),
        # Trips the car spoke for but which cannot referee, and why. Listed
        # rather than silently dropped: a shrinking judged count with no
        # explanation is how a comparison quietly stops meaning anything.
        "not_judged": excluded,
        "vs_car": None if not judged else {
            "km_err_pct": round(percentile(
                [r["vs_car"]["telemetry_km_pct"] for r in judged], 0.5), 2),
            "whkm_err_pct": round(percentile(
                [r["vs_car"]["telemetry_whkm_pct"] for r in judged], 0.5), 2),
        },
        # Summed, not just averaged. A median compares each trip against the
        # car and treats a boundary drawn in the wrong place as an error —
        # but energy that lands on the wrong side of a boundary is not lost,
        # it is on the next trip, and a sum puts it back.
        #
        # Measured, on the two trips of 10 September afternoon: individually
        # +7.8% and -9.1% against the car, which reads as a source that
        # cannot measure energy. Added together they are within 2%, and the
        # car's own Since Charge panel agreed to the decimal on distance —
        # 18.0 km against 18.004. The disagreement was never about how much
        # energy was used, only about which trip used it.
        "totals": None if not judged else {
            "km": [round(sum(r["telemetry"]["km"] for r in judged), 2),
                   round(sum(r["car"]["km"] for r in judged), 2)],
            "kwh": [round(sum(r["telemetry"]["kwh"] or 0.0 for r in judged), 2),
                    round(sum(r["car"]["kwh"] for r in judged), 2)],
            "km_err_pct": pct(sum(r["telemetry"]["km"] for r in judged),
                              sum(r["car"]["km"] for r in judged)),
            "kwh_err_pct": pct(sum(r["telemetry"]["kwh"] or 0.0 for r in judged),
                               sum(r["car"]["kwh"] for r in judged)),
            # What the telemetry energy total is worth, which is the only
            # thing that says whether its error is a finding or a coin toss.
            # Each trip's uncertainty is dominated by EnergyRemaining's
            # 60-second sampling interval, and those are independent between
            # trips, so they add in quadrature and the total gets relatively
            # tighter as trips accumulate. A total error inside this band has
            # not been shown to exist.
            "kwh_unc_pct": round(
                math.sqrt(sum((r["telemetry"]["energy_unc_kwh"] or 0.0) ** 2
                              for r in judged))  # recomputed, see _energy_unc_kwh
                / sum(r["car"]["kwh"] for r in judged) * 100.0, 2)
            if sum(r["car"]["kwh"] for r in judged) else None,
            # And whether that error is real, which is a different question
            # from whether it is large. The per-trip differences are what
            # carry the answer: their mean against its own standard error is
            # a t, and under about two the total is a sum of noise that
            # happened to land on one side.
            #
            # Worth stating outright because reading the percentage alone got
            # it wrong. A 2.3% total against a 1.22% band looked like a
            # systematic overstatement worth hunting; the per-trip mean was
            # +0.032 kWh with a standard error of 0.027, t = 1.19, and the
            # lead it produced — that LifetimeEnergyUsed was a cleaner
            # traction measure — did not survive contact with the same trips.
            **_totals_significance([
                (r["telemetry"]["kwh"] or 0.0) - r["car"]["kwh"]
                for r in judged]),
            "order": "telemetry, car",
        },
        "summary": {
            # Kilometres the odometer recorded between trips rather than
            # inside one. Zero is the healthy answer, and it is the one figure
            # here that needs neither source to be trusted.
            "unaccounted_km": round(unaccounted, 3),
            # Telemetry against the car, per trip, not against polling.
            "median_km_err_pct": round(percentile(km_deltas, 0.5), 2)
            if km_deltas else None,
            "worst_km_err_pct": round(max(km_deltas, key=abs), 2)
            if km_deltas else None,
            "median_whkm_err_pct": round(percentile(whkm_deltas, 0.5), 2)
            if whkm_deltas else None,
            "worst_whkm_err_pct": round(max(whkm_deltas, key=abs), 2)
            if whkm_deltas else None,
        },
        "trips": rows[-60:],
    }
