"""Hands this install's settings to its own receiver box, once, when allowed.

scripts/setup/move.sh needs the Tesla app's secret, the passcode and the
database's address. Google's SSH window cannot paste on a phone and those are
far too long to type, so the box asks here instead. It takes two things at
once: the SYNC_KEY that box already holds, and a tap on ``/allow`` by someone
signed in with the passcode. A tap is good for one answer, for a few minutes,
and is kept in memory only.
"""
from __future__ import annotations

import hmac
import os
import re
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import one_server
from .config import get_settings

router = APIRouter()
ALLOWED_SEC = 15 * 60
MIN_PASSCODE = 6   # server.sh asks for as much: that app is on the open internet
_allowed: dict[str, object] = {"until": 0.0, "history": True}
_NO_STORE = {"Cache-Control": "no-store"}

# What a person may have added beside the four basics and wants to keep.
_KEEP = re.compile(
    r"^(GOOGLE_MAPS_\w+|CARTO_KEY|CURRENCY|ENERGY_\w+|TARIFF_\w+|PETROL_\w+|RATED_WH_PER_KM"
    r"|BATTERY_\w+|TELEGRAM_\w+|VAPID_\w+|LOW_SOC_\w+|SENTRY_\w+|INTRUSION_\w+|WORK_TAG_\w+"
    r"|AC_CHARGE_LOSS_PCT|(BACKUP|REPORT|EVENT)_WEBHOOK_URL)$")


def _not_ready() -> str:
    s = get_settings()
    if one_server.enabled():
        return "This app already runs on its own server."
    if len(s.app_passcode.strip()) < MIN_PASSCODE:
        return ("Your passcode is shorter than 6 characters, which is too short for the new server. "
                "In Render, open Environment, make APP_PASSCODE longer, wait for the app to restart, "
                "then open this page again.")
    if not (s.tesla_client_id.strip() and s.tesla_client_secret.strip() and s.sync_key.strip()):
        return "This app is missing its Tesla Client ID, Client Secret or SYNC_KEY in Render."
    return ""


@router.get("/api/move/settings")
def move_settings(request: Request) -> JSONResponse:
    # The key itself, in the header, whoever else the passcode gate let in.
    key = get_settings().sync_key.strip()
    given = request.headers.get("x-sync-key", "")
    if not key or not hmac.compare_digest(given.encode(), key.encode()):
        return JSONResponse({"detail": "Only the receiver box may ask."}, 403, _NO_STORE)
    if why := _not_ready():
        return JSONResponse({"detail": why}, 409, _NO_STORE)
    if time.monotonic() >= float(_allowed["until"]):  # type: ignore[arg-type]
        return JSONResponse({"waiting": True}, 202, _NO_STORE)
    _allowed["until"] = 0.0
    s = get_settings()
    db = (os.environ.get("DATABASE_URL") or s.database_url).strip()
    return JSONResponse({
        "TESLA_CLIENT_ID": s.tesla_client_id.strip(),
        "TESLA_CLIENT_SECRET": s.tesla_client_secret.strip(),
        "APP_PASSCODE": s.app_passcode.strip(),
        "COPY_FROM": db if _allowed["history"] and db.startswith("postgres") else "",
        "extra": {k: v for k, v in sorted(os.environ.items())
                  if _KEEP.match(k) and v.strip() and "\n" not in v},
    }, headers=_NO_STORE)


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{title} · EV Analyzer</title><style>
:root{{color-scheme:dark}}*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;background:#0b0f14;color:#e6ebf0;font:17px/1.55 system-ui,-apple-system,sans-serif;padding:max(28px,env(safe-area-inset-top)) 16px 40px}}
main{{max-width:520px;margin:0 auto}}h1{{font-size:24px;margin:0 0 10px}}p{{margin:0 0 14px;color:#b3bfcb}}
label{{display:flex;gap:12px;align-items:center;padding:14px 16px;border:1px solid #232c37;border-radius:12px;background:#12181f;margin-bottom:16px}}
input{{width:22px;height:22px;flex:none}}button{{width:100%;padding:15px;border:0;border-radius:12px;background:#e82127;color:#fff;font:600 17px system-ui}}
</style></head><body><main><h1>{title}</h1>{body}</main></body></html>""", headers=_NO_STORE)


@router.get("/allow")
def allow_page() -> HTMLResponse:
    if why := _not_ready():
        return _page("Not possible yet", f"<p>{why}</p>")
    return _page("Allow the move?", """
<p>Your own Google server is about to take over this app. It needs this app's settings:
the Tesla app's ID and secret, your passcode, your map key and the like.</p>
<p>Tap Allow only if you started the move yourself. It works once, for 15 minutes.</p>
<form method="post" action="/allow"><label><input type="checkbox" name="history" value="1" checked>
<span>Bring my trips, charges, places and photos along</span></label>
<button type="submit">Allow</button></form>""")


@router.post("/allow")
def allow(history: str = Form("")) -> HTMLResponse:
    if why := _not_ready():
        return _page("Not possible yet", f"<p>{why}</p>")
    _allowed.update(until=time.monotonic() + ALLOWED_SEC, history=history == "1")
    return _page("Allowed ✓", "<p>Go back to the server's window. It goes on by itself "
                              "within a few seconds.</p>")
