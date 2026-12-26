"""The setup checklist of a one-server install (scripts/setup/server.sh).

There, the app, the receiver the car streams to and the web server share one
box, and what is left for a person is two taps: sign in with Tesla, and approve
the key in the Tesla app. ``/setup`` shows where that stands and says what to
do next; ``/api/setup/status`` is the same for the box itself, whose ``ev
connect`` sends the car its settings as soon as the key is approved.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from . import auth, state
from .config import get_settings
from .database import get_session

router = APIRouter()
# Asked of Tesla at most this often: every open page and the box ask here, and
# Tesla may charge for each question. So while the key stays unapproved, less
# and less often: {asking for less than: every}. Opening the page starts over.
PAIRED_EVERY_SEC = ((15 * 60.0, 20.0), (2 * 3600.0, 300.0), (float("inf"), 3600.0))
_paired: dict[str, tuple[float, bool | None]] = {}
_asking_since: dict[str, float] = {}


def enabled() -> bool:
    return os.environ.get("EV_ONE_SERVER", "") == "1"


def _state_dir() -> Path:
    return Path(os.environ.get("EV_STATE_DIR", "/app/data"))


def _connect() -> dict:
    """What the box last said about sending the car its settings."""
    return _told("connect.json")


def _told(name: str) -> dict:
    try:
        d = json.loads((_state_dir() / name).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def key_paired(session: Session, vin: str) -> bool | None:
    """Whether the car has approved this app's key; None when Tesla does not say."""
    at, was = _paired.get(vin, (0.0, None))
    now = time.monotonic()
    asking = now - _asking_since.setdefault(vin, now)
    if at and now - at < next(every for upto, every in PAIRED_EVERY_SEC if asking < upto):
        return was
    out = None
    try:
        resp = httpx.post(
            f"{state.active_base_url(session)}/api/1/vehicles/fleet_status",
            json={"vins": [vin]}, timeout=15.0,
            headers={"Authorization": f"Bearer {state.active_token(session)}"})
        resp.raise_for_status()
        body = resp.json()
        body = body.get("response", body) or {}
        if vin in (body.get("key_paired_vins") or []):
            out = True
        elif vin in (body.get("unpaired_vins") or []):
            out = False
    except (httpx.HTTPError, ValueError, AttributeError):
        out = None
    _paired[vin] = (time.monotonic(), out)
    return out


def _arriving(session: Session, vin: str) -> bool:
    from .api.routes import _LIVE_MEM

    if _LIVE_MEM.get(vin):
        return True
    try:
        latest = json.loads(state.get(session, state.TELEMETRY_LATEST_KEY) or "{}") or {}
    except ValueError:
        return False
    return bool(isinstance(latest, dict) and latest.get(vin))


def _heard_at(session: Session, vin: str) -> float:
    """When the car's newest stored reading was taken (epoch), 0 for never."""
    try:
        seen = json.loads(state.get(session, state.TELEMETRY_SEEN_KEY) or "{}") or {}
        return float((seen.get("last_record_ts_by_vin") or {}).get(vin) or 0.0)
    except (ValueError, TypeError, AttributeError):
        return 0.0


def _arriving_here(session: Session, vin: str, car: dict) -> bool:
    """Whether the car sends to THIS box, for the checklist's last ticks.

    A history copied from another server (app/copy_db.py) brings that server's
    last readings along, which said "the car is sending" about a car that had
    no signal. Only a reading newer than the settings this box sent counts.
    """
    from .api.routes import _LIVE_MEM

    try:
        sent = float(car.get("at") or 0.0)
        # _t, not the entry itself: a restart fills that with the last place.
        live = float((_LIVE_MEM.get(vin) or {}).get("_t") or 0.0)
    except (TypeError, ValueError):
        return False
    return bool(sent) and max(live, _heard_at(session, vin)) > sent


DRIVING_QUIET_SEC = 20 * 60   # a trip left open by lost signal stops counting


def driving(session: Session) -> bool:
    """A trip is under way, so the box leaves a new version for later: the
    restart would blank the Live page for a minute or two."""
    from .api.routes import _LIVE_MEM, _shadow_open

    vin = state.active_vin(session) or ""
    if not vin or not _shadow_open(session, vin)[0]:
        return False
    try:
        live = float((_LIVE_MEM.get(vin) or {}).get("_t") or 0.0)
    except (TypeError, ValueError):
        live = 0.0
    return time.time() - max(live, _heard_at(session, vin)) < DRIVING_QUIET_SEC


def unfinished(session: Session) -> bool:
    """No car has sent anything yet: the app opens on the checklist, so a phone
    put away after the sign-in comes back to the step that is left."""
    if not state.active_token(session):
        return True
    vin = state.active_vin(session) or ""
    return not (vin and _arriving(session, vin))


@router.get("/api/setup/status")
def setup_status(session: Session = Depends(get_session)) -> dict:
    domain = (get_settings().tesla_partner_domain or "").strip().lower()
    vin = (state.active_vin(session) or "") if state.active_token(session) else ""
    linked = bool(vin)
    car = _connect()
    arriving = linked and _arriving_here(session, vin, car)
    # A car that streams has approved the key; no need to ask Tesla.
    paired = True if arriving else (key_paired(session, vin) if linked else None)
    return {"one_server": enabled(), "domain": domain,
            "tesla_app": auth.oauth_configured(), "linked": linked, "paired": paired,
            "car": {"state": car.get("state"), "text": car.get("text"), "at": car.get("at")},
            "arriving": arriving, "ready": arriving, "driving": driving(session),
            # A history is there already: the app is worth opening meanwhile.
            "history": linked and _arriving(session, vin)}


@router.post("/api/setup/connect")
def setup_connect() -> JSONResponse:
    """Ask the box to send the car its settings again, now."""
    if not enabled():
        return JSONResponse({"ok": False}, status_code=404)
    _asking_since.clear()
    _paired.clear()
    try:
        (_state_dir() / "connect.request").write_text(str(int(time.time())))
    except OSError:
        return JSONResponse({"ok": False}, status_code=500)
    return JSONResponse({"ok": True})


def extras_on() -> bool | None:
    """Whether the car is asked for the extra readings (app/car_extras.py).
    None where this server cannot switch them."""
    told = _told("update.json") if enabled() else {}
    if not told or tools_new(told):
        return None
    return not (_state_dir() / "extras.off").exists()


@router.post("/api/settings/extras")
def extras_switch(on: bool, session: Session = Depends(get_session)) -> JSONResponse:
    """Ask the car for the extra readings, or stop. The box sends it the new
    list within a minute (ev connect); trips and Live are not affected."""
    if extras_on() is None:
        return JSONResponse({"detail": "Tap Update now on the first page first."}, status_code=409)
    if driving(session):
        return JSONResponse({"detail": "The car is being driven. Try again once it is parked."}, status_code=409)
    off = _state_dir() / "extras.off"
    try:
        off.unlink(missing_ok=True) if on else off.write_text("off")
        (_state_dir() / "connect.request").write_text(str(int(time.time())))
    except OSError:
        return JSONResponse({"detail": "Not saved. Try again."}, status_code=500)
    return JSONResponse({"extras": on})


_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
_TOOLS = ("setup/ev", "telemetry/02-configure-vehicle.sh", "telemetry/bridge.py")


def _my_tools() -> str | None:
    try:
        return hashlib.sha256(b"".join((_SCRIPTS / t).read_bytes() for t in _TOOLS)).hexdigest()[:16]
    except OSError:
        return None


def tools_new(told: dict) -> bool:
    """The server's own tools differ from the ones that came with this version
    (scripts/setup/ev, tools_id). Those run as root, so the nightly update
    leaves them alone, and they wait for a tap on Update now."""
    mine = _my_tools()
    return bool(mine and told.get("tools")) and told["tools"] != mine


def tap_wanted(session: Session) -> str | None:
    """Which waiting update to tell the owner about: its id, or None when there is
    none, they were told already, a tap is under way, or the car is driving."""
    told = _told("update.json") if enabled() else {}
    if not tools_new(told) or told.get("state") in ("looking", "updating", "rebooting"):
        return None
    mine = _my_tools()
    if (_state_dir() / "update.request").exists() or state.get(session, state.TOOLS_TOLD_KEY) == mine:
        return None
    return None if driving(session) else mine


@router.get("/api/server")
def server_status(session: Session = Depends(get_session)) -> dict:
    """What the box last said. can: it knows the buttons (it writes update.json
    once its own tools are new enough)."""
    told = _told("update.json") if enabled() else {}
    return {"can": bool(told), "state": told.get("state"), "text": told.get("text"),
            "at": told.get("at"), "waiting": enabled() and (_state_dir() / "update.request").exists(),
            "tools_new": tools_new(told), "driving": bool(told) and driving(session)}


@router.post("/api/server/{what}")
def server_ask(what: Literal["update", "restart", "reboot"], anyway: bool = False,
               session: Session = Depends(get_session)) -> JSONResponse:
    """Ask the box to update, or to restart the app or itself. It looks for this
    every minute, and takes one of these words and nothing else: an update only
    ever fetches the branch it already follows. During a drive only with anyway."""
    if not enabled() or not _told("update.json"):
        return JSONResponse({"ok": False, "why": "not set up"}, status_code=404)
    if not anyway and driving(session):
        return JSONResponse({"ok": False, "why": "driving"}, status_code=409)
    try:
        (_state_dir() / "update.request").write_text("update-anyway" if anyway and what == "update" else what)
    except OSError:
        return JSONResponse({"ok": False, "why": "not saved"}, status_code=500)
    return JSONResponse({"ok": True, "at": int(time.time())})


def sign_in_failed(path: str, detail: object) -> RedirectResponse | None:
    """Back to the checklist with the reason, in place of raw JSON on a phone."""
    if not enabled() or not path.startswith("/api/link/oauth/"):
        return None
    return RedirectResponse("/setup?" + urlencode({"why": str(detail)[:400]}), status_code=303)


@router.get("/setup")
def setup_page() -> HTMLResponse:
    # Someone is looking: ask Tesla often again.
    _asking_since.clear()
    _paired.clear()
    return HTMLResponse(PAGE, headers={"Cache-Control": "no-store"})


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Connect your car · EV Analyzer</title><link rel="icon" href="/static/icons/icon-192.png">
<style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:#0b0f14;color:#e6ebf0;font:16px/1.5 system-ui,-apple-system,sans-serif;padding:max(24px,env(safe-area-inset-top)) 16px 40px}
main{max-width:520px;margin:0 auto}h1{font-size:24px;margin:0 0 4px}p{margin:0}.sub{color:#97a4b2;margin-bottom:20px}
ol{list-style:none;margin:0;padding:0}li{display:grid;grid-template-columns:32px 1fr;gap:12px;padding:16px;border:1px solid #232c37;border-radius:12px;background:#12181f;margin-bottom:10px}
li .n{width:32px;height:32px;border-radius:50%;display:grid;place-items:center;font-weight:700;background:#1d2630;color:#97a4b2}
li.done .n{background:#14532d;color:#4ade80}li.now{border-color:#22d3ee}li.now .n{background:#0e4a57;color:#67e8f9}li.later{opacity:.55}li.bad{border-color:#f59e0b}li.bad .n{background:#5a3c07;color:#fbbf24}
#why{border:1px solid #f59e0b;background:#2a1f08;border-radius:12px;padding:14px 16px;margin-bottom:14px;font-size:14.5px;overflow-wrap:anywhere}#why small{display:block;color:#b3bfcb;margin-top:6px;font-size:13px}li b{display:block}li span{color:#b3bfcb;font-size:14.5px}
.btn{display:inline-block;margin:12px 8px 0 0;padding:12px 18px;border-radius:10px;border:0;background:#e82127;color:#fff;font:600 16px system-ui;text-decoration:none;cursor:pointer}
.btn.alt{background:#232c37}.foot{color:#97a4b2;font-size:13.5px;margin-top:16px}a{color:#67e8f9}
</style></head><body><main><h1>⚡ Connect your car</h1><p class="sub" id="sub">Two taps, then a drive.</p><div id="why" hidden role="alert"></div><ol id="steps" aria-live="polite"><li><i class="n">…</i><div><b>Checking</b></div></li></ol>
<p class="foot"><a href="/?look">Look around the app first</a></p></main><script>
const E=(t)=>{const d=document.createElement('div');d.textContent=t==null?'':t;return d.innerHTML};
let last='';
const why=new URLSearchParams(location.search).get('why');
if(why){const w=document.getElementById('why'),keys=/CLIENT_ID|401|unauthorized|invalid_client/i.test(why);w.hidden=false;
  w.innerHTML=(keys?'<b>Tesla did not accept this app\u2019s registration.</b> Check at developer.tesla.com that the Allowed Origin and Redirect URI are for https://'+E(location.host)+'. If the Client ID or Secret was mistyped, paste the setup line in Google Cloud Shell again and enter them again.':'<b>The Tesla sign-in did not finish.</b> Please try again.')+'<small>'+E(why)+'</small>';
  history.replaceState(null,'','/setup')}
function draw(s){
  const c=s.car||{},st=[];
  const add=(k,t,x,h)=>st.push([k,t,x,h||'']);
  add('done','Your server is running','https://'+s.domain);
  add(s.linked?'done':'now','Sign in with Tesla',s.linked?'Signed in.':'Use the Tesla account your car is on, and allow everything it asks.',s.linked?'':'<a class="btn" href="/api/link/oauth/start">Sign in with Tesla</a>');
  const key='<a class="btn" href="https://tesla.com/_ak/'+encodeURIComponent(s.domain)+'" target="_blank" rel="noopener">Approve in the Tesla app</a>';
  if(!s.linked)add('later','Approve the key','Lets the car trust your server.');
  else if(s.paired===true)add('done','Approve the key','The car trusts your server.');
  else add('now','Approve the key','On the phone with the Tesla app, near the car. You may be asked to tap your key card. This page notices by itself.',key);
  const again='<button class="btn alt" type="button" id="again">Try again now</button>';
  if(s.arriving||c.state==='sent')add('done','Connect the car',s.arriving?'The car is sending.':c.text);
  else if(!s.linked||s.paired===false)add('later','Connect the car','Done for you once the key is approved.');
  else if(c.state==='failed')add('bad','Connect the car',(c.text||'It did not work.')+' It is tried again by itself.',again);
  else if(c.state==='unpaired')add('bad','Connect the car',s.paired===true?'The car did not take the settings yet. This is tried again by itself.':'The car refused because the key is not approved yet. Approve it above, then:',again);
  else add('now','Connect the car','Being done for you, within a minute or two.');
  add(s.arriving?'done':(c.state==='sent'?'now':'later'),'First data from the car',s.arriving?'All set. Your next drive shows up by itself.':(c.state==='sent'?'Unlock the car or open the Tesla app to wake it. It can take a few minutes.':'Comes by itself.'),s.ready?'<a class="btn" href="/">Open EV Analyzer</a>'+again.replace('Try again now','Send the car its settings again'):(c.state==='sent'?(s.history?'<a class="btn" href="/">Open EV Analyzer</a>':'')+again:''));
  const html=st.map(([k,t,x,h],i)=>'<li class="'+k+'"><i class="n" style="font-style:normal">'+(k==='done'?'✓':k==='bad'?'!':i+1)+'</i><div><b>'+E(t)+'</b><span>'+E(x)+'</span>'+(h?'<div>'+h+'</div>':'')+'</div></li>').join('');
  if(html===last)return;last=html;
  document.getElementById('steps').innerHTML=html;
  document.getElementById('sub').textContent=s.ready?'Everything is connected.':'Two taps, then a drive.';
  const b=document.getElementById('again');
  if(b)b.onclick=async()=>{b.disabled=true;b.textContent='Asked: within a minute';await fetch('/api/setup/connect',{method:'POST'}).catch(()=>{})};
}
async function tick(){let wait=6000;
  if(!document.hidden)try{const r=await fetch('/api/setup/status');if(r.status===401){location.href='/login';return}if(r.ok){const s=await r.json();draw(s);if(s.ready)wait=60000}}
  catch(_){document.getElementById('sub').textContent='No connection. Trying again…'}
  setTimeout(tick,wait)}
tick();document.addEventListener('visibilitychange',()=>{if(!document.hidden)fetch('/api/setup/status').then(r=>r.ok&&r.json()).then(s=>s&&draw(s)).catch(()=>{})});
</script></body></html>"""
