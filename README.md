# ⚡ EV Analyzer

A self-hosted analytics app for your Tesla with its own clean dashboard design.
It logs **drives** and **charging sessions**, analyses your **driving, usage and
charging patterns**, and produces **concrete, prioritised recommendations** to
improve efficiency, cut charging cost and protect long-term battery health.

Journeys come from **Fleet Telemetry**: the car opens an mTLS connection to a
receiver you run and streams what it is doing, rather than being asked. A trip
is bounded by the gear change the car reports, and its energy is a subtraction
of the car's own `EnergyRemaining` — so no battery-capacity constant enters the
figure. Polling remains, reduced to a watchdog. See
[Live data: Fleet Telemetry](#live-data-fleet-telemetry).

It ships with a **demo mode** that generates realistic sample data, so you can
explore the full dashboard immediately — no Tesla account or token required.

### 🔗 Live demo dashboard

**▶ https://chuahph.github.io/EV-Analyzer/**

A static build of the dashboard (with baked-in demo data) is published to
GitHub Pages automatically on every push to `main` by the
[Deploy dashboard to GitHub Pages](.github/workflows/pages.yml) workflow, so the
analytics can be viewed straight from the repo with no setup.

> First-time setup: in the repository, go to **Settings → Pages** and set the
> **Source** to **GitHub Actions**. The workflow then builds and deploys on the
> next push to `main`. You can also run the workflow manually from the Actions
> tab (*Run workflow*).

To build the same static site locally:

```bash
python scripts/build_site.py --out site   # → ./site (open site/index.html)
```

---

## Quick setup (one server, one paste)

The short way for a new user: a web name, a Tesla developer app, then in
[Google Cloud Shell](https://shell.cloud.google.com):

```bash
bash <(curl -sL https://chuahph.github.io/EV-Analyzer/setup)
```

`scripts/setup/cloud.sh` makes one free-tier `e2-micro` server;
`scripts/setup/server.sh` puts the app, its database, the car's receiver and
the web server on it; `/setup` in the app walks through signing in and
approving the key; `ev` on the server handles updates (4 times a day, going back if a
new version does not start), backups and sending the car its settings. The
steps are in [the quick guide](app/static/docs/quick-setup.html), and the whole app is
drawn as flow charts in [How it works](app/static/docs/how-it-works.html)
(written by `scripts/build_flow.py`).

Afterwards the same line with a word at the end does the upkeep: `map` (add a
Google map key), `status`, `update`. On the server itself: `sudo ev status`,
`ev update`, `ev logs`. To install from a fork: `EV_REPO=https://github.com/you/EV-Analyzer bash <(...)`.

### Moving an older install onto one server

Only for a copy whose app still runs on Render, with the receiver on its own box.

In the SSH window of the box the car already streams to:

```bash
curl https://<your-app>/move | sudo bash
```

Then open `https://<your-app>/allow` and tap **Allow**: the box fetches the
app's settings itself, once, so nothing long has to be typed. The work runs on
its own; if the window closes, `sudo ev-move` shows it again.

It keeps the web name, the Tesla app and the car's key, and copies the history
(everything but the Tesla sign-in). Nothing changes until the web name points at
the box; if the last part fails, the receiver is put back. To go back later:
`sudo ev-move back`.

## Features

**Data logging**
- **Fleet Telemetry (primary).** The car streams to a receiver you host; a
  shadow state machine in `app/sync.py` turns that stream into trips and
  charges as they happen. Boundaries come from the car's own gear and speed
  reports rather than being inferred between two distant polls, and trip
  energy is a difference of `EnergyRemaining`, so it carries no capacity
  assumption. Where the Live view tracked the same drive (same odometer at
  both ends, pack power summed over most of it), the trip takes Live's
  power-summed energy instead, which is how the car's own trip meter counts
  and removes the ~0.03 kWh per trip that the stepped reading adds.
  On the Live page Wh/km shows a dash until the drive has a figure of its own,
  greys the speed and power when readings are over 5 seconds old, and settles
  about 10 seconds after parking: compare it with the car's screen then.
  A single trip's Wh/km (Live and Recent Trips) is then calibrated to the
  car's own Current Drive card once five or more car readings
  (`/api/add-car-reading`) agree; the measured figure is kept beside it, and
  totals over a period stay measured. `/api/whkm-calibration` shows the
  factor in force.
- **Polling (watchdog).** Kept for the three things a one-way stream cannot
  do: wake a car, prove it is reachable, and notice that the stream has
  stopped. It no longer writes history — `/api/health` reports
  `polling.writes_history: false`.
- Streamed trips land in a staging area first and are promoted into the drive
  history deliberately, because a wrong row in the real history is a repair
  job and a wrong row in staging is a delete.
- Stores to Postgres or SQLite (any SQLAlchemy URL). See
  [Database](#database).
- Demo mode generates ~4 months of realistic data with built-in seasonal and
  speed effects.

**Analytics**
- **Driving** — distance, trips, time, average/peak speed, distance by speed
  band, trips by hour & weekday, most frequent routes.
- **Efficiency** — Wh/km vs the rated figure, efficiency by outside
  temperature, weekly trend, best/worst drives, sensitivity of consumption to
  speed and temperature (least-squares fitted).
- **Charging** — total energy & cost, AC vs DC split, average cost per kWh,
  charge-target (end-SoC) distribution, share of 100% charges, charging by
  hour and location.
- **Battery health vs fleet** — once an odometer reading exists, the health
  card compares this pack's own degradation against a typical Tesla pack at
  the same mileage (a rough yardstick from widely-cited aggregate studies,
  not per-VIN precision), so "6% degradation" reads as *ahead of* or
  *behind* what's normal at that distance rather than in isolation.
- **vs Petrol (TCO)** — optional: set `PETROL_PRICE_PER_LITER` and
  `PETROL_L_PER_100KM` for a "vs Petrol" KPI card showing what this window's
  distance would have cost in an equivalent petrol car, vs. what it actually
  cost to charge. Hidden until both are configured.

**🚗 Car Health** — tyre pressure (Tesla's own warnings, and one tyre losing air
against the other three), when charging ends, how even the battery cells are at
rest, battery heat, braking energy and the car's software with Wh/km before and
after a change. Kept in a table of its own (`app/car_extras.py`); no trip, energy
or cost figure reads it. **⚙️ Settings** estimates the month's readings, which is
what Tesla bills by, and can stop asking the car for these.

**🚘 Photo of the car** — the owner's own, on the first page, moved and zoomed to
fit (table `car_photos`). Without one, a drawing in the car's paint.

**📶 Weak signal** — `sw.js` keeps the app and the last figures on the phone and
shows them, with their date, when the server does not answer within a few
seconds. The newest parking photo is kept there too.

**Recommendations engine**
Turns the analysis into actionable advice with estimated savings, e.g.:
- "37% of charges go to 100%" → set the daily limit to 80–90%.
- "High speed is costing significant range" → with the Wh/km penalty per km/h.
- "Cold weather is hurting efficiency" → pre-condition while plugged in.
- **Smart charging advisor** (advisory only) — with a time-of-use tariff
  configured, sizes a real currency figure from the account's own peak-hour
  charging energy (e.g. "146.6 kWh charged at peak → RM 109.97/window could
  be saved by scheduling charging after 22:00"), rather than a generic hint.
  Purely a suggestion in the recommendation feed — it never sets a schedule
  or sends any command to the car.

**Dashboard**
A dark, responsive single-page dashboard (Chart.js) with KPI cards, six charts
and the recommendation feed. Installs on iOS/Android as a **PWA** (home-screen
app, full-screen, offline). Plus a CLI text/JSON report.

**📝 Your Month, In Words** — on a plain days-based window of 14+ days, a
short data-driven narrative (not a stats table) comparing the window against
the equal-length period immediately before it, e.g. *"You drove 6,364 km
across 255 trips. Average efficiency was 162 Wh/km, 8% above the rated
figure. Your most frequent route was Home → Office (116 times)."* Every
figure is pulled straight from the same analysis the KPI cards use — this
just picks which facts are worth saying and phrases them. The same narrative
also enriches the [scheduled monthly report](#scheduled-reports)'s webhook
payload.

**Two ways to load your own data** (buttons in the dashboard header)
1. **📁 Load Tesla Data** — upload a Tesla *Download Your Data* export
   (CSV / JSON / ZIP). The importer matches columns loosely, converts miles→km,
   and replaces the demo data with yours.
2. **🔗 Link Tesla Account** — either *Sign in with Tesla* (OAuth, needs a Tesla
   developer app) or paste an access token. The token is stored only on your
   own server; run the collector to log new sessions over time.

---

## Quick start (demo mode)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python run.py serve            # → http://localhost:8000
```

The first run seeds demo data automatically. Open the dashboard, or:

```bash
python run.py report           # text analysis report in the terminal
python run.py report --json    # full analysis as JSON
```

### With Docker

```bash
docker compose up --build      # → http://localhost:8000
```

---

## Loading your own data

The dashboard header has two buttons. **📁 Load Tesla Data** works everywhere,
including the static Pages app / installed PWA (it parses and analyses in the
browser). **🔗 Link Tesla Account** needs the self-hosted backend.

### 📁 Load Tesla Data (manual import)

Request your data from Tesla (**tesla.com → Privacy → Download Your Data**),
then upload the export. The importer accepts **CSV**, **JSON**, or the whole
**ZIP** export and replaces the current data set. The ZIP reader walks nested
folders, recurses into nested zips, treats `.csv`/`.tsv`/`.txt` as delimited
data, and skips macOS `__MACOSX`/`.DS_Store` junk. Columns are matched loosely
(case/spacing/punctuation insensitive) and miles are converted to km
automatically.

| Drives | Charges |
|--------|---------|
| `start_time`, `end_time` | `start_time`, `end_time` |
| `distance` (km or miles) | `energy_added` (kWh) |
| `duration`, `start_soc`, `end_soc` | `charge_type` (AC/DC), `max_power` |
| `energy_used`, `avg_speed`, `max_speed` | `start_soc`, `end_soc` |
| `outside_temp`, `start_location`, `end_location` | `location`, `cost`, `outside_temp` |

Drive vs charge files are detected automatically from their columns. You can
also re-import this app's own `GET /api/export` JSON. Equivalent API call:

```bash
curl -F "file=@my_drives.csv" http://localhost:8000/api/import
```

### 🔗 Link Tesla Account

- **Sign in with Tesla (OAuth):** set `TESLA_CLIENT_ID` / `TESLA_CLIENT_SECRET`
  (from a [Tesla developer app](https://developer.tesla.com)) in `.env`, then
  click the button to complete the OAuth flow.
- **Access token:** paste a token (from
  [tesla_auth](https://github.com/adriankumpf/tesla_auth)) and pick the API base
  URL. The token is validated against Tesla and stored only on your server.

```bash
curl -X POST http://localhost:8000/api/link/token \
  -H 'Content-Type: application/json' \
  -d '{"access_token":"<token>","base_url":"https://owner-api.teslamotors.com"}'
```

Once linked, run `python run.py collect` to log new drives/charges over time.

---

## Connecting your real Tesla (via .env)

1. Obtain an access token for the **Fleet API** (e.g. via
   [Tesla Auth](https://github.com/adriankumpf/tesla_auth)). The **Owner API**
   still works for polling alone, and is what `TESLA_API_BASE_URL` defaults
   to, but it cannot carry Fleet Telemetry — so choose the Fleet API unless
   you have a reason not to.
2. Copy `.env.example` to `.env` and set:

   ```env
   TESLA_ACCESS_TOKEN=your-token
   TESLA_API_BASE_URL=https://owner-api.teslamotors.com
   RATED_WH_PER_KM=150        # your model's rated consumption
   ENERGY_PRICE_PER_KWH=0.30
   ```

   Charging cost defaults to separate AC/DC rates instead of the flat price
   above — real bills usually differ a lot between AC and DC fast charging.
   The defaults are typical Malaysian public rates, reviewed against
   published operator prices (no live feed exists for either); set either
   to 0 to fall back to the flat/ToU rate for that type.

   ```env
   ENERGY_PRICE_AC_KWH=1.10   # RM/kWh, public AC (lower, ~0.44, if home)
   ENERGY_PRICE_DC_KWH=1.40   # RM/kWh, public DC fast charging
   ```

   A genuinely free AC session (e.g. a Tesla Destination Charger) has no
   telemetry field distinguishing it from a paid one, so it's a manual flag
   rather than auto-detected — tick **Free** in **Add Historical Charge** to
   force that session's cost to 0.

   Any individual session priced differently from the configured AC/DC
   default — a promo rate, a pricier one-off public charger — can be fixed
   from the **Recent Charges** card: tap ✎ next to it and enter the actual
   RM/kWh rate; the cost recalculates from that instead.

   **Billed kWh.** A charger bills what it delivered, which is more than
   reached the battery. AC sessions are priced on the car's figure plus 5%.
   For DC, enter the billed kWh from one receipt (✎ → *Billed kWh*): the app
   learns this car's DC loss from DC receipts (9.7% on the first Supercharger
   receipt) and prices every DC session without a receipt on the car's figure
   plus that loss. `/api/reprice-dc-loss` previews the same for past DC
   sessions at their own rates; add `&apply=true` to save it.

   **Condo charger.** All charging at Home is on the condo's chargers, priced
   at your Home AC and Home DC rates. Sessions inside the Home place carry the
   *Condo charger* label (a session over 15 kW counts as DC). *Apply to past
   charges* tags earlier Home sessions after a preview.

   **Superchargers.** A CCS2 car reports a Supercharger as CCS.
   `/api/set-charger-network?charge_id=<id>&network=Tesla&apply=true` labels
   a session and remembers its place, so later DC sessions there show as
   Tesla. The same is in the ✎ dialog as *Charger*: Tesla Supercharger, CCS,
   CHAdeMO or GB on DC, and Tesla Destination Charger (shown as TDC) on AC,
   remembered per place and type. A Supercharger shows as *DC · SuC*. A charge at a named place of its own is not priced as Home or Office
   just because it is within their 2 km pricing radius.

   Optional: time-of-use pricing instead of the flat rate above — driving
   cost, and charging cost for whichever charger type has no AC/DC rate set,
   then price each session by its own start time. Both rates must be set
   (> 0) to enable it; leaving either at 0 keeps the flat rate.

   ```env
   ENERGY_PRICE_PEAK_KWH=1.20      # RM/kWh during peak hours
   ENERGY_PRICE_OFFPEAK_KWH=0.45   # RM/kWh outside them
   TARIFF_PEAK_START_HOUR=8        # 24h, default 8
   TARIFF_PEAK_END_HOUR=22         # 24h, default 22
   TARIFF_WEEKEND_OFFPEAK=true     # whole weekend at the off-peak rate (default)
   ```

3. Serve the dashboard:

   ```bash
   python run.py serve
   ```

   `python run.py collect` also still exists — the original local collector,
   polling the API in a loop and logging sessions from what it sees between
   calls. It is the fallback for a setup **not** running
   [Fleet Telemetry](#live-data-fleet-telemetry), and it is strictly worse at
   the one thing that matters most: a boundary polled between two calls
   minutes apart is inferred, where a streamed one is reported. Leave it
   running under tmux/systemd if you use it.

   **Fleet Telemetry needs the Fleet API**, not the Owner API — the virtual
   key that signs the configuration has no Owner API equivalent. Note that
   `TESLA_API_BASE_URL` still *defaults* to the Owner API host, so a telemetry
   setup has to set it explicitly.

When a token is present the app switches out of demo mode automatically and the
dashboard badge shows **live**.

> Note: the live collector reads `vehicle_data` snapshots and reconstructs
> sessions from state transitions (park ↔ drive, plug ↔ charge). It is
> intentionally compact rather than a full-fidelity GPS logger.

---

## Live data: Fleet Telemetry

The car connects outward to a receiver you run and pushes what it is doing.
Nothing polls it for a journey, so a trip is bounded by the gear change the car
itself reported rather than inferred between two snapshots minutes apart.

```
  Car ──mTLS WebSocket──▶ receiver ──ZMQ──▶ bridge.py ──HTTPS──▶ /api/telemetry
                  (tesla/fleet-telemetry)                       (this app)
                  └──────────────── all on your one server ────────────────┘
```

**The receiver stores nothing.** It forwards records, and the app beside it keeps the history. The bridge
keeps a small disk spool, and only for the one hop the car cannot re-send: the
car buffers and replays what it could not deliver (measured — a 35-minute drive
arrived 36 minutes late and rebuilt to within 0.4%), but once it has handed a
record over it will never send it again, so a batch dropped between the bridge
and the app is gone in a way no other failure here is.

### Live map

The Live page has a **Map** design (swipe left or right to it): the car as an
arrow on a dark map, following it, with the speed, this drive's km, minutes,
Wh/km, power and battery floating over it. When a destination is set in the
car, the route the car is navigating is drawn, with the destination, the
arrival time, minutes and km to go and the battery % the car expects on
arrival. The Cockpit's right-hand side is a small map at all times: driving,
with the power on it and the battery bar under it; its trip computer on the
left holds three pages of four tiles (km, min, average and top speed; Wh/km,
regen, battery used and net kWh; the car's range now, the range at this
drive's rate, cost and outside temperature), dragged up or down a row at a
time; parked, with the last trip over it. Round Mix
keeps a map in its right-hand column at all times; its six figures sit on the
left as three paired boxes: top and average km/h, battery used % and net kWh,
time and distance. Dial has the map where its Battery bar was, with the
battery % on the map in the bar's colours.

All of it is the car's own navigation, streamed: `Location` and `GpsHeading`
every second, and `DestinationName`, `DestinationLocation`, `MinutesToArrival`,
`MilesToArrival`, `RouteLine` (a base64 polyline, precision 6),
`RouteTrafficMinutesDelay` and `ExpectedEnergyPercentAtTripArrival`. The car
sends each as invalid when the route ends, which clears it; a destination not
refreshed for 30 minutes is dropped. `RouteLine` and `GpsHeading` are
live-only, never stored, and the stored history keeps `Location` at 30 s.

**Refresh:** the car's position arrives every second; between fixes the
arrow and the view glide on at the car's speed and heading (five steps a
second, at most 1.5 s ahead), so the map moves smoothly. The car sends minutes
and miles to arrival every 10 s at best; between them the km to go counts
down with the odometer and the minutes with the clock.

**Google Maps with live traffic** (optional, closest to the car's own map):
with a Google key the map is Google's, in a dark night style, with Google's
live traffic colours on every road (the route line is drawn wide and
translucent so the traffic shows through it). To get a key:

1. Google Cloud console → pick or create a project → **APIs & Services →
   Library** → enable **Maps JavaScript API**. Google asks for a billing
   account; a personal dashboard is one map load per opening of the Live
   page, inside Google's free monthly allowance.
2. **APIs & Services → Credentials → Create credentials → API key**.
3. Edit the key: **Application restrictions → Websites**, add
   `https://<your-domain>/*`; **API restrictions → Restrict key → Maps
   JavaScript API**. Save.
4. For a map that turns with the car: **Google Maps Platform → Map management →
   Create Map ID**, any name, Map type **JavaScript**, **Vector** (tick Tilt and
   Rotation) → Save.
5. In the app: **🗺️ Google map** at the bottom of the dashboard, paste the key and
   the Map ID, **Save**. It is kept in the app's database and used at once.
   (`GOOGLE_MAPS_KEY` and `GOOGLE_MAPS_MAP_ID` in the settings work too, or the
   setup line with `map` at the end; what is typed in the app comes first.)

With a Map ID the map is Google's vector map and turns with the car, the road
ahead up, the car's arrow drawn by the page low in the map (78% of the way
down) so most of the view is the road ahead. Without one it stays north up.

The route is drawn solid blue with a dark edge. While a destination is set
and no line can be drawn, a note on the map says why ("No route from the car
yet", or "Route unreadable"), as does `/api/live/route`.

The key reaches the browser (that is how Google's maps work), which is why it
is restricted to this site. Without a key, or if Google refuses it or cannot
be reached, the map falls back to **Saver** by itself.

Saver is the free map, on OpenStreetMap tiles (CARTO's dark ones if `CARTO_KEY`
is set), turned the same way: road ahead up, the car low in the view. Tiles are
loaded only when a map is on screen; a swipe over it still changes the design.
Leaflet is served from `app/static/vendor/`.

### Setting it up

The [quick setup](#quick-setup-one-server-one-paste) does all of it: the
receiver, its certificate, the key pair, and sending the car its settings. What
it relies on:

- **A domain of your own.** Tesla only streams to a host under the domain the app
  registered, and the car needs a publicly trusted certificate there. The app
  sits on `<your-domain>`, the receiver on `telemetry.<your-domain>`.
- **DNS only** (grey cloud) for both records. Cloudflare's proxy ends TLS, and
  the car's mutual-TLS handshake cannot survive that.
- **One port, two readers.** The car and the browser both come to 443; nginx
  tells them apart by the name asked for, before anything is decrypted, and
  passes the car's connection to `tesla/fleet-telemetry` untouched.
- **Settings signed on the server.** The configuration must be signed by the
  virtual key paired with the car. The private key stays in `/etc/tesla/keys`,
  so the signing happens there, with Tesla's own vehicle-command proxy.
- **The key first, then the sign-in.** The first sign-in registers the domain
  with Tesla, which reads the public key at that moment. The checklist at
  `/setup` keeps the order.
- **Google billing upgraded to pay-as-you-go.** A new account is a 90-day trial,
  and the server stops when it ends otherwise.

`sudo ev connect` sends the car its settings if they have not gone yet; the
button on `/setup` asks for them to be sent again.

### What streams, and the one thing to know about it

About 40 fields, each with a minimum interval — `EnergyRemaining` every 10 s,
`Soc` every 60 s, `SentryMode` every 10 s, `OutsideTemp` every 300 s.

**Fields transmit only when they change.** A field that is configured but quiet
is indistinguishable from one that was never configured, which is how a
configuration re-run once took `BMSState` off the car and nothing looked wrong
for days. This is why `/api/telemetry/fields` exists: it reports what has
actually arrived, not what was requested.

Configuration is also **queued, not applied**. Tesla stores it and hands it to
the car the next time it connects, so `synced: false` on a sleeping car is
normal — it is the car's own acknowledgement that is worth waiting for.

### Checking it

| what | url |
| --- | --- |
| is the receiver configured, and did the car acknowledge | `/api/telemetry/config` |
| which fields have actually arrived | `/api/telemetry/fields` |
| the raw records, newest last | `/api/telemetry/recent` |
| streamed trips vs the recorded history | `/api/telemetry/compare` |
| stretches the car said nothing | `/api/telemetry/gaps` |
| carry staged trips into the history | `/api/telemetry/promote` |

If the path breaks, the watchdog says so: an awake, reachable car that has
streamed nothing for `BRIDGE_QUIET_ALERT_MIN` minutes raises an alert. That
check runs in the server's [30-minute check](#keeping-it-in-sync).

---

## Database

On the server it is one SQLite file, `/var/lib/ev-analyzer/tesla_analyzer.db`,
on the server's own disk, so there is no database account and no transfer or
compute allowance to watch. It is [backed up](#automated-backups) every night.

Any SQLAlchemy URL works through `DATABASE_URL`, Postgres included.
`app/copy_db.py` copies the history of another database into a new, empty one.

Schema changes are applied at boot, additively. A guard the data cannot
satisfy is declined rather than failed — a unique index that would conflict
with existing duplicates leaves the app running and says so in
`/api/health` under `schema`, rather than taking the deployment down.

---

## Keeping it in sync

There is nothing to set up: a timer on the server (`ev-tick`) calls `/api/sync`
every 30 minutes. No outside cron service and no GitHub schedule is needed.

**What the check is for.** The car streams its own trips and charges, so the
check does not log driving: `/api/health` reports `"writes_history": false`. It
does what a one-way stream cannot do for itself. Reaching the car is the only
thing that proves it is awake, so only a poll can tell a stream that has died
from a car that is asleep. A late check costs no trip; a check that never comes
costs the alarm. `/api/health` shows `sync.last_tick_min_ago`, and flags
`sync.stale` when several were missed.

**Why 30 minutes, and not less.** Each check may read an awake car. Tesla bills
those reads, and each one resets the car's sleep countdown, so a tight interval
keeps the car awake and costs battery. With `BRIDGE_QUIET_ALERT_MIN` at 20, a
dead stream is reported 20 to 50 minutes after it stops.

**A check does not force a read.** The app never reads a sleeping car, and an
awake one at most once every `SYNC_POLL_INTERVAL_MIN` (2 minutes by default;
`CHARGE_POLL_INTERVAL_MIN` while a charge is open).

**Very short moves** (under `DRIVE_MIN_KM`, 0.1 km by default) are filtered
out as odometer/GPS jitter rather than logged as a trip. Raise it (e.g. `0.5`)
if you'd rather not see tiny phantom drives from a car nudged while parked or
a multi-point turn; lower it if even 0.1 km is still filtering out real
moves you want caught.

---

## Updates

The server looks for a new version on `main` four times a day (from 3:30 and 9:30,
am and pm Malaysia time, within an hour), saves the
database, builds the app and starts it. It never does so during a drive: the new
version then waits for the next time. If it does not answer once started, the
server goes back to the one before. To do it now, tap **⟳ Update now** at the foot
of the app's first page (the server looks for the tap every minute), or on the server:

```bash
sudo ev update
```

or, for a server made with the setup line, paste that line in Google Cloud Shell
with `update` at the end. The app
answers 502 for a few minutes while it restarts. The dashboard's footer shows the
version that is running.

The automatic update changes the app only. New versions of the server's own
scripts (`ev`, the bridge, the car's settings) run as root there, so they wait
for a tap on **⟳ Update now**; the app says when there are some (the first page,
a bar on the dashboard, and one message by day if alerts are on). A new list
of what the car sends goes to the car after that tap, by itself. A server
set up before 26 December 2026 needs this once to know the buttons:

```bash
sudo bash /opt/ev-analyzer/scripts/setup/ev refresh
```

**Restart app** and **Restart server** are beside it. When Ubuntu's own updates
ask for a restart, the server does that itself after the nightly copy (3:10 am
Malaysia time), and not while the car is being driven.

## Optional settings

Telegram and the low battery and Sentry limits are under **⚙️ Settings** at the
bottom of the dashboard, and the Google map key under **🗺️ Google map**: kept in
the database, used at once, before the server's own.

The rest are set on the server. `sudo ev set NAME=value` changes the common ones
(prices, currency, rated Wh/km, the Google geocoding key) and restarts the app. For any other setting named below,
add the line on the server and start the app with it:

```bash
echo 'EVENT_WEBHOOK_URL=https://...' | sudo tee -a /etc/ev-analyzer/extra.env /etc/ev-analyzer/app.env >/dev/null
sudo ev install
```

`extra.env` keeps it when the setup line is run again. Elsewhere, put the same line
in `.env`.

### Running something on a schedule

The jobs below are optional and are not scheduled for you. Add the ones you want
with `sudo crontab -e` on the server (times are UTC):

```cron
0 2 1 * * curl -fsS -o /dev/null -H "x-sync-key: $(cat /etc/ev-analyzer/sync.key)" http://127.0.0.1:8000/api/reports/monthly
0 3 * * 0 curl -fsS -o /dev/null -H "x-sync-key: $(cat /etc/ev-analyzer/sync.key)" http://127.0.0.1:8000/api/backup
```

---

## Automated backups

The server saves the database every night, and before every update, to
`/var/lib/ev-analyzer/backups`, and keeps the last seven. `sudo ev backup` makes
one now. Those copies are on the same disk; for one somewhere else, use
**⬇ Export CSV** in the app now and then, or have the export sent:

`GET /api/backup` builds the same ZIP as **⬇ Export CSV** and POSTs it to a
webhook you configure.

1. Set `BACKUP_WEBHOOK_URL` ([how](#optional-settings)) to where the ZIP should
   go: your own small receiving endpoint, a presigned upload URL (S3, Cloudflare
   R2, Backblaze B2), or a relay service (e.g. [Pipedream](https://pipedream.com)
   or [Make](https://www.make.com)) that forwards it to email.
2. [Schedule](#running-something-on-a-schedule) `/api/backup`. Daily or weekly is
   plenty.
3. Without `BACKUP_WEBHOOK_URL` set, the endpoint returns a 400 explaining
   that — it never silently no-ops.

The posted body is `Content-Type: application/zip`, raw bytes (not
multipart) — a generic HTTP endpoint or presigned PUT URL can consume it
directly. Slack/Discord's own incoming webhooks expect multipart file
uploads, so those need a small relay in between rather than the URL directly.

---

## Scheduled reports

`GET /api/reports/monthly` POSTs a driving/charging/efficiency summary — as
JSON — to a webhook, on whatever schedule you give it.

1. Set `REPORT_WEBHOOK_URL` ([how](#optional-settings)).
2. [Schedule](#running-something-on-a-schedule) `/api/reports/monthly`. It doesn't
   track a period; it summarises the last `?days=N` days, default 30.
3. Without `REPORT_WEBHOOK_URL` set, the endpoint returns a 400 explaining
   that — it never silently no-ops.

The JSON body includes a top-level `"text"` field — a plain-English summary
line — which **Slack and Discord incoming webhooks read directly**, so
pointing either straight at this endpoint's URL works with no relay needed
(unlike the raw-ZIP backup above). The same payload also carries the full
structured figures (`driving`, `charging`, `efficiency`) for anything that
wants to parse it instead.

## Proactive alerts

`/api/alerts/check` (GET or POST) evaluates a handful of conditions and
**pushes a notification only when one fires** — efficiency slipping vs the
previous period, the battery projected to lose range faster than typical, a
service due/overdue, or an unusually large standby drain while parked. It
reuses the same web-push subscriptions and event webhook as everything else,
and a one-server install runs it by itself every morning after 9. It de-duplicates
internally — a standing condition is re-sent only when it changes meaningfully
or after a ~7-day cooldown — so running it more often than daily is harmless,
it just won't nag. With neither VAPID push keys nor `EVENT_WEBHOOK_URL`
configured it's a safe no-op (nothing to deliver to).

---

## Generic event webhook

Set `EVENT_WEBHOOK_URL` to have EV Analyzer POST a small JSON payload —
`{"event", "title", "body", "timestamp"}` — whenever a **charge completes**,
the **battery goes low**, or a **drive finishes**, for home automation (Home
Assistant, IFTTT, Zapier, n8n, a webhook-triggered Shortcut, ...) to react to.
Independent of [push notifications](#push-notifications) below — it fires
even without VAPID keys configured, and vice versa, so you can use either,
both, or neither. Drive-complete only fires here, not as a push notification
(a push alert per every single trip would be unwanted noise for anyone who
already has charge/low-battery push enabled). A delivery failure is silently
ignored — a flaky third-party endpoint never blocks the sync loop that
triggered it.

---

## Push notifications

Get an alert on your phone/desktop the moment a charge finishes or the
battery drops low — no app-store app, this uses the standard [Web Push
API](https://web.dev/articles/push-notifications-web-push-protocol), the same
mechanism sites like Twitter/Gmail use for browser notifications, delivered
through the PWA you already installed.

1. Generate a keypair:
   ```bash
   sudo docker exec ev-app python run.py push-keys   # on the server
   python run.py push-keys                           # anywhere else
   ```
   Paste the three printed lines (`VAPID_PRIVATE_KEY_PEM`,
   `VAPID_PUBLIC_KEY_PEM`, `VAPID_SUBJECT_EMAIL`) into your
   [settings](#optional-settings). The subject email is a contact
   address a push service could use if a subscription misbehaves — it's
   never emailed to you and doesn't need to be a real inbox you check.
2. Optionally set `LOW_SOC_NOTIFY_PCT` (e.g. `20`) to also get a one-time
   "Battery low" alert when SoC drops to/below that level — it re-arms once
   the battery recovers above the threshold (+5% hysteresis), so plugging in
   and charging resets it rather than it firing once ever.
3. Optionally set `SENTRY_DRAIN_NOTIFY_PCT` (e.g. `3`) for a live "Sentry Mode
   is draining your battery" alert. Because Sentry keeps the car online, the
   sync poll sees it draining in near-real-time — so you get a prompt "turn it
   off if the car's somewhere safe" nudge once Sentry has cost this many
   percentage points since the car parked, once per parked episode (re-armed
   when the car drives off or Sentry goes off).
4. Restart the app, open the dashboard, and tap **🔔 Enable notifications** at the
   bottom of the page (only appears once VAPID keys are configured). Your
   browser will ask for notification permission once. A **✉️ Send test** button
   next to it fires a test notification so you can confirm delivery.

That's it — every device that taps the button gets notified independently
(subscriptions aren't tied to a single browser/phone). Tap the button again
on a device to turn its notifications off. Currently wired up: **charging
complete** and **battery low**; the delivery mechanism (`app/notifications.py`
— a single `notify(session, title, body)` call) is meant to be easy to hook
up to more events later (car left unlocked, sync gone stale, ...).

> Uses the `webpush` package rather than the more commonly-referenced
> `pywebpush` — the latter depends on `http-ece`, which fails to build with
> current Python/setuptools and would break the Docker build. `webpush` is a
> pure `cryptography` + `pydantic` + `PyJWT` implementation of the same
> RFC 8291/8292 protocol, with no C-extension dependency.

---

## Better location names (Google Maps, optional)

Trip and charge locations are reverse-geocoded automatically via OpenStreetMap's
Nominatim — free, no API key, no setup. Its POI/business coverage is sparser
in some regions than Google's, though, so a drive to a specific shop or
restaurant can come back named after the street instead.

To use Google's Geocoding API instead:

1. [console.cloud.google.com](https://console.cloud.google.com) → create/select
   a project → **APIs & Services → Library** → enable **Geocoding API**.
2. **APIs & Services → Credentials → Create credentials → API key.**
3. On the server: `sudo ev set GOOGLE_MAPS_API_KEY=<the key>`.

Google is tried first once the key is set; Nominatim is still the automatic
fallback for any lookup that fails (bad key, exhausted quota, no result), so
this can never block a trip from being logged and named — worst case, it's as
if the key weren't set. Google's free monthly credit comfortably covers a
personal account's usage.

---

## Named places (Home/Office)

Trip locations are reverse-geocoded automatically, but a street address isn't
as useful as "Home". Tap **📍 Places** at the bottom of the dashboard (or the
small 📍 next to a trip's own start/end location) to name a spot — any trip
starting or ending within its radius (default 150 m) then shows that name
instead, **including trips already logged**. Delete a place any time; it only
stops applying to new trips going forward.

Two ways to add one:
- **📍 next to a trip** — uses that trip's own coordinates, so you only type
  the name.
- **📡 Use my location** in the Places panel — uses the device's GPS (asks for
  browser location permission once).

Self-hosted only (needs the backend database to persist against), so the
button stays hidden in the static/demo build.

Once at least one place is defined, an in-progress drive also gets a live
**ETA** KPI card: straight-line distance and time to the nearest place you
haven't reached yet, plus the SoC it projects on arrival at the drive's own
current pace and efficiency. It's a gut-check, not turn-by-turn navigation —
no map/routing service is involved.

---

## Compare Cars

With more than one real car linked to the account, **⚖ Compare Cars** on the
garage page shows every car's driving distance, efficiency, cost, charging
and battery-health figures for the same window, side by side — useful for a
household with more than one Tesla to see at a glance which car is driven
more, costs more to run, or is degrading faster, without switching the
active car back and forth. Hidden with a single car (nothing to compare).

---

## Service & tyre tracker

Tap **🔧 Service & Tyres** to log maintenance (tyre rotation, cabin air
filter, brake fluid, ...) and see when each is next due, from Tesla's own
published general intervals — e.g. tyre rotation every 10,000 km or 12
months, whichever comes first. A type never logged shows **Not logged**
rather than a false "overdue" (it may well have been done before you started
tracking); logging it once starts the countdown. Purely what you enter here
— the car doesn't report service history over the API. Self-hosted only.

---

## Adding a missed historical charge

Neither path can reconstruct a session it was not there for. Telemetry begins
at the moment the car was configured to stream, and the poll only ever saw
what it asked for while it was running — so a charge from before the car was
linked, or one dropped by a bug since fixed, has nothing left to rebuild it
from. Tap **🔌 Add Historical
Charge** to log one by hand: start/end time, energy added, AC/DC, SoC, cost
(auto-calculated from your configured tariff if left blank). Purely
additive — it inserts one charge and leaves everything else untouched,
unlike **📁 Load Tesla Data**, which replaces your *entire* history and
would wipe a live-linked account's synced data. Self-hosted only.

---

## Install on iPhone / iPad (PWA) — no computer needed

EV Analyzer is an installable **Progressive Web App** — it adds to your home
screen, launches full-screen with its own icon, and works offline.

**It runs entirely on the phone.** In the installed app / on the Pages site, the
import and the full analysis run **in the browser** (`analysis.js` + `importer.js`,
with JSZip for `.zip`) — no backend, no host PC. Upload your Tesla export on the
iPhone and it parses and analyses on-device; your data is kept only in the
browser's local storage (use **Use demo data** in the import dialog to clear it).

> The **🔗 Link Tesla Account** button still needs the self-hosted backend (Tesla's
> API can't be called directly from a browser). For on-device use, export your
> data from Tesla and use **📁 Load Tesla Data**.

1. Open the dashboard in **Safari** on your iPhone/iPad:
   - the live demo — **https://chuahph.github.io/EV-Analyzer/**, or
   - your own app — `https://<your-domain>`.
2. Tap the **Share** button (the square with an ↑ arrow).
3. Choose **Add to Home Screen**, then **Add**.
4. Launch it from the new **⚡ EV Analyzer** icon — it opens like a native app.

> iOS only allows installing PWAs from **Safari** (not Chrome/Firefox on iOS).
> The static demo works fully offline once opened; the self-hosted app caches the
> last view so it still opens offline and refreshes when back online.

Under the hood this is a web app manifest + Apple meta tags + a service worker
(`app/static/sw.js`, served at `/sw.js`) with runtime caching. App icons are
generated by `python scripts/make_icons.py`.

---

## CLI

```
python run.py serve [--port 8000] [--reload]   Web dashboard + REST API
python run.py seed  [--days 120] [--force]     Seed demo data
python run.py collect                          Live Tesla API collector
python run.py report [--days 90] [--json]      Print analysis report
python run.py reset                            Drop & recreate schema
```

## API

| Endpoint | Description |
|----------|-------------|
| `GET /api/health` | Status and mode (demo/live) |
| `GET /api/vehicles` | Registered vehicles |
| `GET /api/drives?days=30` | Drive records |
| `GET /api/charges?days=30` | Charging records |
| `GET /api/summary?days=90` | **Full analysis + recommendations** (powers the dashboard) |
| `GET /api/export` | Export stored data as re-importable JSON |
| `POST /api/import` | Import a Tesla data export (CSV/JSON/ZIP) |
| `POST /api/link/token` | Link an account with an access token |
| `GET /api/link/oauth/start` · `…/callback` | Tesla OAuth sign-in flow |

---

## Architecture

```
app/
  sync.py           The shadow state machine: turns the telemetry stream into
                    trips and charges. The largest module here, and where a
                    journey's boundaries and energy are actually decided.
  api/routes.py     REST endpoints, promotion, the telemetry ingest
  state.py          Runtime state in the settings table (shadows, staged
                    trips, tick history). The container is rebuilt on every
                    update, so what must survive one is in the database
  models.py         Vehicle / Drive / Charge / BatteryReading / Place / ...
  database.py       Engine, session, additive boot migrations
  config.py         Settings (.env)          tesla_client.py  Fleet API client
  collector.py      Demo seeder              sample_data.py   Data generator
  schemas.py        API response models      main.py          FastAPI app
  alerts.py         The four trend alerts    notifications.py Push / webhook
  tariff.py         Pricing                  pricing_prefs.py Rate preferences
  importer.py       Bring your own data      vin.py           VIN decoding
  auth.py           Passcode + OAuth         services.py      Shared DB ops
  static/           Dashboard (HTML/CSS/JS)
  analysis/
    driving.py  charging.py  efficiency.py  battery.py  service.py
    narrative.py  recommendations.py  __init__.py (stats helpers)
  one_server.py     The /setup checklist      move_out.py  An old install's settings
scripts/setup/
  cloud.sh server.sh  Make the server, install everything on it
  ev  move.sh         Its upkeep, and moving an older install
scripts/telemetry/
  01-vm-setup.sh    Stand up the receiver on a fresh Ubuntu box
  02-configure-vehicle.sh  Sign and send the field config to the car
  bridge.py         ZMQ -> /api/telemetry, with a disk spool. Deliberately
                    dumb: it interprets nothing, so no wrong judgement can
                    hide on a box nobody looks at.
                    The app serves all three itself (/vm, /car and
                    /scripts/telemetry/bridge.py), from the code it runs, so
                    a relay is only ever built from your own fork.
tests/              pytest suite (815 tests)
```

## Tests

```bash
pytest -q
```

---

## Disclaimer

Not affiliated with or endorsed by Tesla, Inc. "Tesla" is a trademark of its
owner. Use of the Tesla API is subject to Tesla's terms. Recommendations are
heuristic guidance, not engineering advice.
