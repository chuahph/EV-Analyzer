"use strict";

const charts = {};
let lastData = null;   // most recent /summary payload, for re-rendering lists
const GRID = "#262b34";
const TICK = "#9aa4b2";
// Shared Y-axis tick count for the weekly/daily efficiency trend charts —
// a fixed count (not just a maxTicksLimit ceiling) so their gridline row
// gap always matches exactly, regardless of each chart's own Wh/km range.
const EFF_Y_TICKS = 6;

// Shared by every chart pairing a zero-based bar/left-axis series with a
// naturally-high-riding right-axis line (trip counts vs Wh/km, distance vs
// Wh/km): a line whose real-world values never approach 0 always rides near
// the top of its own zero-based axis, so a tall bar on a tight axis crosses
// right through it. Give the bar axis extra headroom — by default 2.2x the
// tallest bar, rounded up to a whole-number tick step — so bars settle into
// the chart's lower half and leave the top clear for the line. A lower
// multiplier trades away some of that safety margin for less empty space in
// the middle of the chart — still enough clearance once other spacing (a
// taller box, a lighter tick font) has already reduced how tight the two
// series ride, but tuned per chart rather than raised globally.
function barAxisHeadroom(maxVal, ticks = EFF_Y_TICKS, multiplier = 2.2) {
  if (!(maxVal > 0)) return undefined;
  const step = Math.ceil((maxVal * multiplier) / (ticks - 1));
  return step * (ticks - 1) || undefined;
}

// A fixed multiplier on the bar series' own aggregate max (barAxisHeadroom,
// above) only protects against the tallest bar overall — it can still let a
// bar collide with the line at one specific point, if that point's bar
// happens to be tall while that point's *own* line value happens to be low
// relative to the rest of the window (reported live: a 6-day window whose
// very first day was both its largest bar and one of its lower line values —
// the aggregate-max-based headroom had no way to see that specific pairing).
// This checks every point's bar against that same point's line value
// directly, so the guarantee holds for the actual data instead of just the
// two series' independent extremes.
function dualAxisPlan(barVals, lineVals, ticks = EFF_Y_TICKS) {
  const barMax = Math.max(0, ...barVals.filter((v) => v > 0));
  const lines = lineVals.filter((v) => v != null);
  if (!(barMax > 0) || !lines.length) {
    return { barAxisMax: barAxisHeadroom(barMax, ticks), lineAxisMax: undefined };
  }
  const lineMax = Math.max(...lines);
  const lineMin = Math.min(...lines);
  const lineSpan = Math.max(lineMax - lineMin, lineMax * 0.05, 1);
  // Headroom above the line's own peak, for its point label to sit in —
  // basing it on the *span* alone badly undershoots a narrow-range series
  // (a set of Wh/km values within a few points of each other has a tiny
  // span but is still nowhere near 0, so it still needs real headroom on
  // its own terms; reported live, this let the line itself render directly
  // through its own point labels on an hourly chart whose Wh/km values all
  // sat within a ~10-point band). Whichever of the two needs is larger.
  const lineAxisMax = Math.ceil((lineMax + Math.max(lineSpan * 0.12, lineMax * 0.08)) / 10) * 10;
  const MARGIN = 0.16;   // fraction of chart height kept clear between the two series
  let neededBarAxisMax = barMax * 1.4;   // sane floor even with a single data point
  barVals.forEach((b, i) => {
    const l = lineVals[i];
    if (!(b > 0) || l == null) return;
    const lineFrac = l / lineAxisMax;
    const need = b / Math.max(lineFrac - MARGIN, 0.1);
    if (need > neededBarAxisMax) neededBarAxisMax = need;
  });
  const step = Math.ceil(neededBarAxisMax / (ticks - 1));
  return { barAxisMax: step * (ticks - 1) || undefined, lineAxisMax };
}

Chart.defaults.color = TICK;
Chart.defaults.borderColor = GRID;
Chart.defaults.font.family = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";
// Every chart's tooltip themed once here, globally — a panel-coloured card
// with the same hairline border and rounded corners as the rest of the UI,
// instead of Chart.js's plain default black box that reads as unstyled
// against the rest of the dashboard.
Object.assign(Chart.defaults.plugins.tooltip, {
  backgroundColor: "rgba(28, 34, 44, .96)",
  titleColor: "#e6e9ef",
  bodyColor: "#e6e9ef",
  borderColor: GRID,
  borderWidth: 1,
  cornerRadius: 8,
  padding: 10,
  boxPadding: 5,
  titleFont: { weight: "700", size: 12 },
  bodyFont: { size: 12 },
  titleMarginBottom: 6,
});

function fmt(n, digits = 0, fixed = false) {
  if (n === null || n === undefined) return "–";
  // fixed: always show exactly `digits` decimals (e.g. "928.0", not "928")
  // — for a handful of KPI headline numbers where consistent formatting
  // matters more than trimming a redundant ".0". Off by default so every
  // other existing fmt() call (charts, trip lists, ...) is untouched.
  return Number(n).toLocaleString(undefined, {
    maximumFractionDigits: digits,
    minimumFractionDigits: fixed ? digits : 0,
  });
}

function destroy(id) {
  if (charts[id]) { charts[id].destroy(); delete charts[id]; }
}

function makeChart(id, config) {
  destroy(id);
  const ctx = document.getElementById(id);
  charts[id] = new Chart(ctx, config);
}

// --- Chart visual helpers -------------------------------------------------
// A #rrggbb colour with an alpha (0..1) applied, as an 8-digit hex string.
function alpha(hex, a) {
  const v = Math.round(Math.max(0, Math.min(1, a)) * 255).toString(16).padStart(2, "0");
  return hex + v;
}
// Vertical fill gradient (brighter at the top, fading down) so a flat bar or
// area reads with a little depth instead of a solid block. Returns the plain
// colour until the plot area exists — Chart.js re-evaluates scriptable
// colours once after layout, when chartArea is available.
function vGradient(chart, hex, topA, botA) {
  const area = chart.chartArea;
  if (!area) return alpha(hex, topA);
  const g = chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
  g.addColorStop(0, alpha(hex, topA));
  g.addColorStop(1, alpha(hex, botA));
  return g;
}

// Inline plugin: draw each bar's own value just above it, so exact figures are
// legible at a glance (bars that differ by a few percent otherwise look
// identical). Skips a label that would overlap the one drawn just before it
// (by horizontal reach vs text width — same collision avoidance as
// allPointLabelsPlugin below), so a wide chart (24 hours) gets every bar
// labelled while a dense one (90 daily bars) thins itself out automatically
// instead of the numbers running together. Opt-in per chart via
// options.plugins.barLabels = { fmt, size, color } — size (default 11) lets a
// dense chart use a tinier label than a low-count one (speed band, temperature).
const barLabelsPlugin = {
  id: "barLabels",
  afterDatasetsDraw(chart, _args, opts) {
    if (!opts || typeof opts.fmt !== "function") return;
    const ds = opts.datasetIndex || 0;
    const meta = chart.getDatasetMeta(ds);
    if (!meta || meta.hidden) return;
    const { ctx } = chart;
    ctx.save();
    ctx.font = `700 ${opts.size || 11}px ` + Chart.defaults.font.family;
    ctx.fillStyle = opts.color || "#c9d1dc";
    ctx.textAlign = "center";
    ctx.textBaseline = "bottom";
    let claimedRight = -Infinity;
    meta.data.forEach((el, i) => {
      const v = chart.data.datasets[ds].data[i];
      if (!v) return;   // skip 0/null — an empty hour needn't say "0"
      const text = opts.fmt(v);
      const halfW = ctx.measureText(text).width / 2;
      if (el.x - halfW < claimedRight) return;   // would collide -- skip
      ctx.fillText(text, el.x, el.y - 4);
      claimedRight = el.x + halfW + 3;   // small gap before the next label
    });
    ctx.restore();
  },
};

// Inline plugin: a headline number (and caption) in a doughnut's empty centre —
// the ring shows the proportion, the centre shows the magnitude. Opt-in via
// options.plugins.centerText = { value, label }.
const centerTextPlugin = {
  id: "centerText",
  afterDraw(chart, _args, opts) {
    if (!opts || opts.value == null || !chart.chartArea) return;
    const { ctx, chartArea } = chart;
    const cx = (chartArea.left + chartArea.right) / 2;
    const cy = (chartArea.top + chartArea.bottom) / 2;
    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = "#e6e9ef";
    ctx.font = "800 23px " + Chart.defaults.font.family;
    ctx.fillText(String(opts.value), cx, cy - (opts.label ? 9 : 0));
    if (opts.label) {
      ctx.fillStyle = TICK;
      ctx.font = "600 11px " + Chart.defaults.font.family;
      ctx.fillText(opts.label, cx, cy + 13);
    }
    ctx.restore();
  },
};
// Inline plugin: a small value label above every point on a line dataset —
// skips a label that would overlap the one drawn just before it (by
// horizontal reach vs text width), so a sparse chart (a handful of weeks)
// gets every point labelled as intended while a dense one (90 daily points)
// thins itself out automatically instead of turning into an unreadable
// smear. Opt-in via options.plugins.allPointLabels = { fmt, color, size }
// (size defaults to 10).
const allPointLabelsPlugin = {
  id: "allPointLabels",
  afterDatasetsDraw(chart, _args, opts) {
    if (!opts || typeof opts.fmt !== "function") return;
    const ds = opts.datasetIndex || 0;
    const meta = chart.getDatasetMeta(ds);
    if (!meta || meta.hidden) return;
    const { ctx, chartArea } = chart;
    ctx.save();
    ctx.font = `700 ${opts.size || 10}px ` + Chart.defaults.font.family;
    ctx.fillStyle = opts.color || "#c9d1dc";
    ctx.textAlign = "center";
    ctx.textBaseline = "bottom";
    let claimedRight = -Infinity;
    meta.data.forEach((el, i) => {
      const v = chart.data.datasets[ds].data[i];
      if (v == null) return;
      const text = opts.fmt(v);
      const halfW = ctx.measureText(text).width / 2;
      if (el.x - halfW < claimedRight) return;   // would collide -- skip
      const y = Math.max(el.y - 6, chartArea.top + 10);
      ctx.fillText(text, el.x, y);
      claimedRight = el.x + halfW + 3;   // small gap before the next label
    });
    ctx.restore();
  },
};
Chart.register(barLabelsPlugin, centerTextPlugin, allPointLabelsPlugin);

// Text from outside this app — geocoded addresses, OpenStreetMap place names
// anyone can edit, names typed into forms — about to go into innerHTML. A
// "place" called <img src=x onerror=...> near where the car parks would
// otherwise run as script inside the signed-in dashboard.
function h(text) {
  return String(text == null ? "" : text).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// When to charge next, from the summary's charge_plan: the day the battery
// is expected to reach the floor at what this car usually uses on each day of
// the week. The line under it names the next days' figures.
function glChargeBy(p) {
  if (!p) return null;
  const by = new Date(p.by);
  if (!(by.getTime() > 0)) return null;
  const now = new Date();
  if (p.days_left <= 0.25) return { when: "Now", day: "now", sub: `${fmt(p.pct_now, 1, true)}% · at or near ${fmt(p.floor_pct)}%`, tone: "red" };
  const d = by;
  const days = Math.max(0, Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 86400000));
  const dayName = d.toLocaleDateString(undefined, { weekday: "short" });
  const wk = p.week_pct || [], on = (k) => {
    const x = new Date(now.getFullYear(), now.getMonth(), now.getDate() + k);
    return `${x.toLocaleDateString(undefined, { weekday: "short" })} ${fmt(wk[(x.getDay() + 6) % 7])}%`;
  };
  const usual = wk.length === 7 ? `usually ${on(0)}, ${on(1)}` : `${fmt(p.pct_per_day, 1)}%/day`;
  const label = days === 0 ? "Today" : days === 1 ? "Tomorrow" : `${dayName} ${d.getDate()} ${d.toLocaleDateString(undefined, { month: "short" })}`;
  return {
    when: label, day: days <= 1 ? label.toLowerCase() : dayName,
    sub: `~${fmt(p.days_left, 1)} days to ${fmt(p.floor_pct)}% · ${usual}`,
    tone: days <= 1 ? "red" : days <= 3 ? "amber" : "green",
  };
}
// A request given up on after ms: on a signal too weak to answer, one can hang
// for a minute without failing.
async function fetchIn(url, opt, ms) {
  const ctl = new AbortController(), limit = setTimeout(() => ctl.abort(), ms);
  try {
    const r = await fetch(url, { ...opt, signal: ctl.signal });
    return { ok: r.ok, status: r.status, kept: r.headers.has("x-ev-kept"), body: await r.text() };
  } finally { clearTimeout(limit); }
}
// Its JSON, or an error for anything but an answer that is fine.
async function jsonIn(url, ms) {
  const r = await fetchIn(url, { credentials: "same-origin" }, ms);
  if (!r.ok) throw Object.assign(new Error(url), { status: r.status });
  return JSON.parse(r.body);
}
// ---- Where I parked: a phone photo of the spot (bay, level, pillar) ----
// Tesla gives no camera images to outside apps, so it is the phone's: one tap
// opens the camera, the photo is shrunk here and saved with where the car
// said it was. The newest 30 are kept.
const spot = { busy: false, msg: "", msgT: 0 };
function spotAgo(iso) {
  const ms = Date.now() - new Date(iso).getTime();
  const m = Math.max(0, Math.round(ms / 60000));
  return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 48 * 60 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} d ago`;
}
function spotTime(iso) {
  const d = new Date(iso);
  return d.toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}
// The icon at the right of the status strip: the spot photo while it marks
// where the car is (tap to view), else a camera (tap to take one). Red when
// the car has been carried off its spot.
function spotIcon(d) {
  const btn = document.getElementById("spot-btn");
  if (!btn) return;
  const p = d && d.park_spot;
  if (STATIC_MODE || !d) { btn.classList.add("hidden"); return; }
  btn.classList.remove("hidden");
  btn.classList.toggle("has", !!p);
  btn.classList.toggle("moved", !!(p && p.moved));
  btn.classList.toggle("busy", spot.busy);
  if (p) {
    btn.dataset.spotOpen = p.id;
    delete btn.dataset.spotTake;
    btn.title = p.moved ? `Car ${p.away_km != null ? fmt(p.away_km, 1, true) + " km " : ""}from its spot photo, not driven`
      : `Where I parked · ${spotAgo(p.ts)}${p.place ? " · " + p.place : ""}`;
    btn.innerHTML = `<img src="${p.url}" alt="">${p.moved ? "<b>!</b>" : ""}`;
  } else {
    // No photo of where the car is now: the Where I Parked screen (a Take
    // photo button, the older photos, the Auto Spot log), not the camera
    // straight away, which left the log out of reach (25 Nov).
    btn.dataset.spotOpen = "now";
    delete btn.dataset.spotTake;
    btn.title = spot.msg || "Where I parked: no photo of the spot yet";
    btn.innerHTML = spot.busy ? "…" : "📷";
  }
  btn.setAttribute("aria-label", btn.title);
}
// Which build the phone runs, against the server's: a phone still on an
// older one has not got the latest fixes (a home-screen app keeps the
// version it started with until it is swiped away and opened again).
function spotVersionLine() {
  const mine = (typeof pageBuildSha === "string" && pageBuildSha) || window.PAGE_BUILD || "";
  const srv = window.__serverSha || "";
  if (!mine) return "";
  if (srv && srv !== mine) return `App on this phone: ${h(mine.slice(0, 7))} · newer on the server: ${h(srv.slice(0, 7))}. Swipe the app away and open it again.`;
  return `App on this phone: ${h(mine.slice(0, 7))}${srv ? " (up to date)" : ""}`;
}
function spotAutoToggle() {
  let log = [];
  try { log = JSON.parse(localStorage.getItem("spotLog") || "[]"); } catch (_) { /* private mode */ }
  const rows = log.slice().reverse().map(([t, m]) =>
    `${new Date(t).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" })}  ${h(m)}`).join("\n");
  return `<label class="spot-auto-set"><input type="checkbox" data-spot-autoset ${spotAutoOn() ? "checked" : ""}>
    <span><b>Auto Spot</b>: with the Live page open, take the photo by itself 3 s after you park in P, or once it has stood parked 20 s (sooner if you lift the phone) when its signal is gone (the phone's back camera, through the windscreen)</span></label>
    ${spotLocAsk()}
    <details class="spot-log"><summary>Auto Spot log (newest first)</summary><pre>${rows || "Nothing yet."}</pre></details>
    <p class="modal-hint spot-ver">${spotVersionLine()}</p>`;
}
document.addEventListener("change", (e) => {
  if (e.target.matches && e.target.matches("[data-spot-autoset]")) spotAutoSet(e.target.checked);
});
// The phone's location, for telling a car park (no GPS under the roof) from
// the road when only the car's signal is gone. Asked here, on a tap, never
// by itself over the mount.
function spotLocOk(v) {
  try { if (v !== undefined) localStorage.setItem("spotLocOk", v ? "1" : "0"); return localStorage.getItem("spotLocOk") === "1"; } catch (_) { return false; }
}
function spotLocAsk() {
  if (!("geolocation" in navigator)) return "";
  if (spotLocOk()) return `<p class="modal-hint spot-loc"><b class="spot-loc-ok">📍 Location allowed ✓</b>
    <span>Nothing to tap. If the iPhone asks again when you open the Live page, choose Allow.</span></p>`;
  return `<p class="modal-hint spot-loc"><button type="button" class="btn" data-spot-loc>📍 Allow location for car parks</button>
    <span data-spot-locmsg>Lets Auto Spot see a car park where your phone still has signal. Used only when the car's signal is gone.</span></p>`;
}
document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest("[data-spot-loc]");
  if (!b) return;
  const box = b.parentElement, msg = box.querySelector("[data-spot-locmsg]");
  const ok = () => { spotSky.c = null; spotLocOk(true); spotLog("phone location allowed"); box.outerHTML = spotLocAsk(); };
  navigator.geolocation.getCurrentPosition(ok,
    (er) => {
      spotSky.c = null;
      // Timed out: the 10 s run only once it is allowed, so it was, with no
      // fix here (a basement). Remembered like any other.
      if (er && er.code === 3) { ok(); return; }
      if (msg) msg.textContent = er && er.code === 1 ? "Location blocked: allow it for this site in the phone's settings." : "No location from the phone right now: try again outdoors.";
    },
    { enableHighAccuracy: true, timeout: 10000 });
});
// An iPhone can forget a home-screen app's location permission once the app is
// fully closed, and would then ask in the car park, with nobody to tap. Asked
// instead as the Live page first opens, once per opening of the app, only if it
// was allowed here before, and never with the car in gear or moving.
function spotLocEarly() {
  if (spotLocEarly.done || STATIC_MODE || !("geolocation" in navigator)) return;
  if (!spotLocOk() || !spotAutoOn() || !spotOnLive()) return;
  const L = glLiveState.data, nw = (L && L.now) || {};
  // Only once the car itself has said Park, heard this visit: a kept reading,
  // or a gear not known yet (shown as P), may be a car being driven.
  if (!glLiveState.heard || nw.gear_raw !== "ShiftStateP" || spotSpeed(nw) > 0) return;
  spotLocEarly.done = true;
  const ask = () => navigator.geolocation.getCurrentPosition(() => {},
    (e) => { if (e && e.code === 1) { spotLocOk(false); spotLog("phone location refused"); } },
    { maximumAge: 600000, timeout: 10000 });
  if (navigator.permissions && navigator.permissions.query) {
    navigator.permissions.query({ name: "geolocation" }).then((q) => { if (q.state !== "granted") ask(); }, ask);
  } else ask();
}
let spotInput = null;
function spotTake() {
  if (!spotInput) {
    spotInput = document.createElement("input");
    spotInput.type = "file";
    spotInput.accept = "image/*";
    spotInput.setAttribute("capture", "environment");
    spotInput.hidden = true;
    document.body.appendChild(spotInput);
    spotInput.addEventListener("change", () => {
      const f = spotInput.files && spotInput.files[0];
      spotInput.value = "";
      if (f) spotUpload(f);
    });
  }
  spotInput.click();
}
// Shrink to 1600 px on the long side as JPEG: about 150-300 KB.
async function spotShrink(file) {
  try {
    const bmp = await createImageBitmap(file, { imageOrientation: "from-image" });
    const k = Math.min(1, 1600 / Math.max(bmp.width, bmp.height));
    const c = document.createElement("canvas");
    c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
    c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
    const blob = await new Promise((r) => c.toBlob(r, "image/jpeg", 0.72));
    return blob || file;
  } catch (_) { return file; }
}
function spotSay(msg) {
  spot.msg = msg; spot.msgT = Date.now();
  if (lastData) { renderKpis(lastData); if (glanceVisible()) renderGlance(lastData); }
  setTimeout(() => { if (Date.now() - spot.msgT >= 5900) { spot.msg = ""; if (lastData) { renderKpis(lastData); if (glanceVisible()) renderGlance(lastData); } } }, 6000);
}
// Where and when, as the phone knows it at the moment of the photo: the car's
// last position and odometer from the live page, and the clock.
function spotMeta() {
  const nw = (glLiveState.data && glLiveState.data.now) || {};
  return { lat: nw.lat, lon: nw.lon, odo: nw.odo_km, taken: Date.now() / 1000 };
}
function spotQuery(m, kept) {
  const q = new URLSearchParams();
  if (kept) q.set("kept", "1");   // waited on the phone: its time and place decide
  if (m.lat != null && m.lon != null) { q.set("lat", m.lat); q.set("lon", m.lon); }
  if (m.odo != null) q.set("odo", m.odo);
  if (m.taken) q.set("taken", m.taken.toFixed(0));
  return q.toString() ? "?" + q : "";
}
// ---- Photos kept on the phone until there is signal (underground) ----
const spotQ = {
  // One connection for the visit: opened anew on every 30 s check, they
  // piled up unclosed.
  _db: null,
  db() {
    if (this._db) return this._db;
    this._db = new Promise((ok, no) => {
      const r = indexedDB.open("spotQueue", 1);
      r.onupgradeneeded = () => r.result.createObjectStore("q", { keyPath: "id", autoIncrement: true });
      r.onsuccess = () => { r.result.onclose = () => { spotQ._db = null; }; ok(r.result); };
      r.onerror = () => { spotQ._db = null; no(r.error); };
    });
    return this._db;
  },
  async run(mode, fn) {
    const d = await this.db();
    return new Promise((ok, no) => {
      const t = d.transaction("q", mode), st = t.objectStore("q");
      const r = fn(st);
      t.oncomplete = () => ok(r && r.result); t.onerror = () => no(t.error);
    });
  },
  // How many wait, kept in plain storage: the 30 s check opens the queue
  // only when one may be waiting.
  _n(d) { try { const n = Math.max(0, (+localStorage.getItem("spotQn") || 0) + d); localStorage.setItem("spotQn", String(n)); } catch (_) { /* private mode */ } },
  waiting() { try { return localStorage.getItem("spotQn") !== "0"; } catch (_) { return true; } },
  async add(rec) { const r = await this.run("readwrite", (st) => st.add(rec)); this._n(1); return r; },
  async all() { const r = await this.run("readonly", (st) => st.getAll()); try { localStorage.setItem("spotQn", String((r || []).length)); } catch (_) { /* private mode */ } return r; },
  async has(id) { return !!(await this.run("readonly", (st) => st.getKey(id))); },
  async del(id) { const r = await this.run("readwrite", (st) => st.delete(id)); this._n(-1); return r; },
};
// The newest photo stays on this phone, sent or not: coming back to the car
// underground, with no signal, is just when it is looked for.
// {blob, at (ms), lat, lon, odo, id (once on the server), qid}
const spotPhone = {
  async _run(mode, fn) {
    const d = await new Promise((ok, no) => {
      const r = indexedDB.open("spotNewest", 1);
      r.onupgradeneeded = () => r.result.createObjectStore("p");
      r.onsuccess = () => ok(r.result); r.onerror = () => no(r.error);
    });
    try {
      return await new Promise((ok, no) => { const t = d.transaction("p", mode), r = fn(t.objectStore("p")); t.oncomplete = () => ok(r.result); t.onerror = t.onabort = () => no(t.error); });
    } finally { d.close(); }
  },
  async get() { try { return (await this._run("readonly", (s) => s.get("last"))) || null; } catch (_) { return null; } },
  async put(v) { try { await this._run("readwrite", (s) => s.put(v, "last")); } catch (_) { /* no room, private mode */ } },
  async drop(rec) { const v = await this.get(); if (v && ((rec.id != null && v.id === rec.id) || (rec.qid != null && v.qid === rec.qid))) try { await this._run("readwrite", (s) => s.delete("last")); } catch (_) { /* gone */ } },
  // As the server lists a photo. Its time is the phone's own.
  async entry() {
    const v = await this.get();
    if (!v || !v.blob) return null;
    const d = new Date(v.at), n = (x) => String(x).padStart(2, "0");
    if (this.url) URL.revokeObjectURL(this.url);
    this.url = URL.createObjectURL(v.blob);
    return { id: v.id != null ? v.id : 0, phone: true, sent: v.id != null, url: this.url, odo_km: v.odo,
      ts: `${d.getFullYear()}-${n(d.getMonth() + 1)}-${n(d.getDate())}T${n(d.getHours())}:${n(d.getMinutes())}:${n(d.getSeconds())}`,
      ...(v.lat != null && v.lon != null ? { coords: `${v.lat}, ${v.lon}`, coords_from: "car-last" } : {}) };
  },
};
let spotFlushing = false;
async function spotFlush() {
  if (spotFlushing || STATIC_MODE || !window.indexedDB) return;
  spotFlushing = true;
  try {
    let dels = [];
    try { dels = JSON.parse(localStorage.getItem("spotDelLater") || "[]"); } catch (_) { /* private mode */ }
    for (const id of dels.slice()) {
      let r;
      try { r = await fetchIn(`/api/park-photo/${id}`, { method: "DELETE" }, 15000); } catch (_) { break; }
      if (r.ok || r.status === 404) {
        dels = dels.filter((x) => x !== id);
        try { localStorage.setItem("spotDelLater", JSON.stringify(dels)); } catch (_) { /* private mode */ }
      }
    }
    const recs = spotQ.waiting() ? await spotQ.all() : [];
    for (const r of recs || []) {
      if (spotKeeping) break;
      if (spotSending.has(r.id)) continue;
      if ((await spotSend(r.id, r.blob, r.meta, true)).went === "no") break;
    }
  } catch (_) { /* tried again later */ }
  spotFlushing = false;
}
window.addEventListener("online", () => spotFlush());
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden" && spotAuto.run && spotAuto.run.leave) spotAuto.run.leave(); });
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") spotFlush(); });
setInterval(() => spotFlush(), 30000);
setTimeout(() => spotFlush(), 5000);

// Sends a photo kept on the phone (qid; null when it could not be kept).
// went: "yes", "refused" (not a photo; dropped) or "no" (still on the phone,
// tried again by spotFlush; the server knows a photo it has had already).
const SPOT_SEND_MS = 60000, SPOT_SEND_WAIT_MS = 2000;
const spotSending = new Set();
let spotKeeping = 0;   // being put in the queue: spotUpload sends it itself
async function spotSend(qid, blob, meta, kept) {
  if (qid != null) spotSending.add(qid);
  try {
    const fd = new FormData();
    fd.append("file", blob, "spot.jpg");
    let res;
    try { res = await fetchIn(`/api/park-photo${spotQuery(meta, kept)}`, { method: "POST", body: fd }, SPOT_SEND_MS); } catch (_) { return { went: "no", why: "no signal" }; }
    if (!res.ok) {
      // Only what no later try can mend: signed out (401) keeps the photo.
      if (![400, 413, 415, 422].includes(res.status)) return { went: "no", why: `server answered ${res.status}` };
      if (qid != null) await spotQ.del(qid);
      return { went: "refused", why: res.body || res.status };
    }
    const p = JSON.parse(res.body).saved;
    if (qid != null) {
      // Deleted (or retaken) while it was being sent: not wanted there either.
      if (!(await spotQ.has(qid))) { spotRemove({ id: p.id }); return { went: "yes", saved: p, gone: true }; }
      await spotQ.del(qid);
      const ph = await spotPhone.get();
      if (ph && ph.qid === qid) await spotPhone.put({ ...ph, id: p.id, qid: null });
      // Now on the server: a short stop found later, or a Retake, deletes it there.
      const la = spotLastAuto(), run = spotAuto.run;
      if (la && la.qid === qid) spotLastAuto({ ...la, qid: null, id: p.id });
      if (run && run.qid === qid) { run.qid = null; run.id = p.id; }
    }
    // Only as the spot if it is the newest; the next refresh says for sure.
    if (lastData && !(lastData.park_spot && lastData.park_spot.ts > p.ts)) lastData.park_spot = Object.assign({ moved: false, away_km: 0 }, p);
    if (lastData && p.drive_id != null) (lastData.park_photos_by_trip ||= {})[p.drive_id] = p.id;
    if (lastData) renderKpis(lastData);
    return { went: "yes", saved: p };
  } catch (_) { return { went: "no", why: "no answer" }; } finally { if (qid != null) spotSending.delete(qid); }
}
// Kept on the phone first, then sent: with hardly any signal the sending could
// hang, the box saying "Saving…" and the photo lost if the app was closed
// (26 Dec, 8:03 pm). Answered within SPOT_SEND_WAIT_MS it is "saved", else it
// is "on the phone" and goes on being sent.
async function spotUpload(file, auto, meta) {
  spot.busy = true; spotSay("Saving…");
  // A photo taken by hand this park: no Auto Spot after it.
  if (!auto && typeof spotAuto !== "undefined") spotAuto.armed = false;
  const m = meta || spotMeta();
  const done = (say, out) => { spot.busy = false; spotSay(say); return out; };
  try {
    const blob = auto ? file : await spotShrink(file);
    let qid = null;
    spotKeeping++;
    if (window.indexedDB) {
      try { qid = await Promise.race([spotQ.add({ blob, meta: m }), new Promise((r) => setTimeout(r, 3000, null))]); } catch (_) { /* no room, private mode: sent directly */ }
    }
    await Promise.race([spotPhone.put({ blob, at: m.taken * 1000, lat: m.lat, lon: m.lon, odo: m.odo, id: null, qid }), new Promise((r) => setTimeout(r, 1500))]);
    const sent = spotSend(qid, blob, m, false);
    spotKeeping--;
    const r = qid == null ? await sent : await Promise.race([sent, new Promise((ok) => setTimeout(ok, SPOT_SEND_WAIT_MS, null))]);
    if (r && r.went === "yes") return done("Spot saved ✓", r.saved);
    if (r && (r.went === "refused" || qid == null)) return done("Photo not saved: " + String(r.why).slice(0, 60), null);
    return done("Saved on phone ✓ · uploads when online", { queued: true, qid });
  } catch (e) {
    return done("Photo not saved: " + String(e.message || e).slice(0, 60), null);
  }
}
async function spotOpen(id) {
  const m = document.getElementById("spot-modal");
  if (!m) return;
  m.classList.remove("hidden");
  const show = m.querySelector("#spot-show"), grid = m.querySelector("#spot-grid");
  show.innerHTML = '<p class="modal-sub">Loading…</p>'; grid.innerHTML = "";
  const turn = (spotOpen.n = (spotOpen.n || 0) + 1);
  const mine = await spotPhone.entry();
  let list = mine ? [mine] : [], off = false;
  m._spotShown = false;
  const draw = (pid) => {
    if (pid === "now" || !list.length) {
      show.innerHTML = `<p class="modal-sub"><b>No photo of where the car is now.</b>${list.length ? " Earlier ones below." : ""}</p>
        <div class="modal-actions" style="justify-content:flex-start"><button type="button" class="btn btn-accent" data-spot-take>📷 Take photo</button></div>
        ${spotAutoToggle()}`;
      grid.innerHTML = list.length ? `<p class="modal-hint">${list.length} of the last 30 kept · tap one to view</p><div class="spot-grid">` +
        list.map((x) => `<button type="button" class="spot-th" data-spot-pick="${x.id}"><img src="${x.url}" loading="lazy" alt=""><span>${h(spotAgo(x.ts))}</span></button>`).join("") + "</div>" : "";
      return;
    }
    const p = (pid != null && list.find((x) => x.id === +pid)) || list[0];
    const map = p.coords ? `<a class="btn" target="_blank" rel="noopener" href="https://maps.google.com/?q=${encodeURIComponent(p.coords)}">📍 Map</a>` : "";
    const from = { car: "the car's location", "car-last": "the car's last location before the signal went", phone: "the phone's location", trip: "where the last trip ended" }[p.coords_from] || "";
    show.innerHTML = `<img class="spot-big" src="${p.url}" alt="Parking spot photo">
      <p class="modal-sub"><b>${h(spotTime(p.ts))}</b>${p.place ? " · " + h(p.place) : ""}${p.drive_id != null ? ` · after trip #${p.drive_id}` : ""}<br>
      ${p.odo_km != null ? `Odometer ${fmt(p.odo_km, 1, true)} km` : ""}${p.soc != null ? ` · battery ${fmt(p.soc)}%` : ""}${from ? ` · place from ${from}` : ""}${p.phone && !p.sent ? "<br>On this phone; it uploads once there is signal." : ""}${off ? "<br>No connection: only the newest photo is on this phone." : ""}</p>
      <div class="modal-actions">${map}<button type="button" class="btn" data-spot-take>📷 New photo</button>
      <button type="button" class="btn btn-danger" data-spot-del="${p.id}">Delete</button></div>
      ${spotAutoToggle()}`;
    grid.innerHTML = list.length > 1 ? `<p class="modal-hint">${list.length} of the last 30 kept · tap one to view</p><div class="spot-grid">` +
      list.map((x) => `<button type="button" class="spot-th${x.id === p.id ? " on" : ""}" data-spot-pick="${x.id}"><img src="${x.url}" loading="lazy" alt=""><span>${h(spotAgo(x.ts))}</span></button>`).join("") + "</div>" : "";
  };
  m._spotDraw = draw;
  // The phone's own at once, when it is the one asked for or the newest.
  const first = mine && (id == null || id === "now" ? !mine.sent : +id === mine.id);
  if (first) draw(mine.id);
  else if (mine) setTimeout(() => { if (turn === spotOpen.n && !m._spotShown) { off = true; draw(mine.id); off = false; } }, 1200);
  try {
    const got = (await jsonIn("/api/park-photos", 8000)).photos || [];
    if (turn !== spotOpen.n) return;
    // Not on the server any more: deleted there or from another phone.
    if (mine && mine.sent && !got.some((x) => x.id === mine.id)) spotPhone.drop({ id: mine.id });
    list = mine && !mine.sent ? [mine, ...got] : got;
  } catch (_) { off = true; }
  if (turn !== spotOpen.n) return;
  m._spotShown = true;
  // Asked for one that is not here, or for "now" with no signal to tell: the
  // newest on the phone, better than nothing.
  draw(first ? mine.id : off && mine ? mine.id : id);
}
// ---- Auto Spot: the photo taken by itself on parking ----
// Once the car has been driven and then sits in P (P only: never a stop in
// D, however long) for SPOT_AUTO_P_MS with the
// app open, the phone's back camera (facing out through the windscreen in its
// mount) is switched on in a small box, waits for it to focus and takes one frame,
// saved like a Spot photo. Once per park; off again until the car is driven.
// A web page cannot press the camera button, but with camera permission it
// can take a frame from the camera's live picture.
// 3 s in P (a P passed through on the way to R or D opens no camera), then
// the photo as soon as the view ahead is in focus (no countdown since 6 Dec: a
// fixed 1 s could catch it still hunting), and closed (OK) 2 s after it is saved.
const SPOT_AUTO_P_MS = 3000, SPOT_AUTO_OK_S = 2;
// Focused means the view AHEAD is sharp, not only that the picture has stopped
// changing (26 Dec: a phone low in its mount locked onto the dashboard at once,
// steady after 0.7 s, with the car in front a blur). Looked at every
// SPOT_FOCUS_STEP_MS; taken from SPOT_FOCUS_MIN_MS once sharp and steady, and
// the sharpest picture seen by SPOT_FOCUS_MAX_MS otherwise.
const SPOT_FOCUS_STEP_MS = 150, SPOT_FOCUS_MIN_MS = 1500, SPOT_FOCUS_MAX_MS = 4000, SPOT_FOCUS_TOL = 0.04;
// spotAhead on that photo: 0.028 for the blurred view ahead, 0.14 for the
// dashboard in focus. Drops of rain on the glass are sharp in front of a
// blurred car and read 0.056 (26 Dec, 2:32 pm), so the limit is above that. Too
// high costs a few seconds and a look through the wide camera, no worse photo.
const SPOT_AHEAD = 0.4, SPOT_SHARP = 0.09;
const spotAuto = { _armed: false, pSince: 0, run: null,
  // Driven since the last photo. Kept on the phone for 30 min, so the app
  // reopened or reloaded underground (no signal, no fresh reading to arm
  // it again) still knows the car was being driven.
  get armed() { return this._armed; },
  set armed(v) {
    v = !!v;
    const changed = v !== this._armed;
    if (changed) spotLog(v ? "armed: car driven" : "disarmed");
    this._armed = v;
    // Set on every frame while driving: written to the phone once a minute,
    // not every second.
    if (!changed && (!v || Date.now() - (this._savedAt || 0) < 60000)) return;
    this._savedAt = Date.now();
    try { if (v) localStorage.setItem("spotArmedAt", String(Date.now())); else localStorage.removeItem("spotArmedAt"); } catch (_) { /* private mode */ }
  },
};
// What Auto Spot decided and why, newest last, kept on the phone (the last
// 40): shown under Where I Parked, so a park with no photo can be explained.
function spotLog(msg) {
  try {
    const L = JSON.parse(localStorage.getItem("spotLog") || "[]");
    L.push([Date.now(), msg]);
    localStorage.setItem("spotLog", JSON.stringify(L.slice(-40)));
  } catch (_) { /* private mode */ }
}
try {
  const at = +localStorage.getItem("spotArmedAt") || 0;
  if (at && Date.now() - at < 30 * 60000) { spotAuto._armed = true; spotAuto.drivenAt = at; spotLog("armed again after reopening"); }
} catch (_) { /* private mode */ }
function spotAutoOn() { return glPref("autoSpot", "on") !== "off"; }
// In its mount the phone is sideways. Upright, it is in a hand: parked
// already and being carried off (to the lift, out of signal), when a camera
// left to look for "the car stopping" would photograph the lift and drop the
// real spot photo. No camera then.
function spotMounted() { return window.innerWidth > window.innerHeight; }
// The Live page is on screen. Not body.glance-on: a phone turned sideways
// shows the page by a media query and never has that class (it is set only by
// the wide-screen button), so the no-signal check, which asked for it, had
// never once run on a phone (24 Dec).
function spotOnLive() { return glanceTab === "live" && glanceVisible() && document.visibilityState === "visible"; }
// The last photo Auto Spot took: {id | qid, at (ms), via "P" | "still",
// thumb (64x48 grey)}. A short stop (dropping someone off) is a P like any
// other, so: driven on within SPOT_SHORT_MS, that photo is removed; and the
// car gone quiet within SPOT_SHORT_MS of a P photo (driven on with no signal,
// so its last word was that P) opens the camera again, which takes a photo
// only if the still view is not the one already photographed.
const SPOT_SHORT_MS = 10 * 60000, SPOT_SAME_DIFF = 14;
// Read on every live frame: held in memory, the phone's copy read once.
let spotLastAutoMem;
function spotLastAuto(v) {
  if (v === undefined) {
    if (spotLastAutoMem === undefined) {
      try { spotLastAutoMem = JSON.parse(localStorage.getItem("spotLastAuto") || "null"); } catch (_) { spotLastAutoMem = null; }
    }
    return spotLastAutoMem;
  }
  spotLastAutoMem = v || null;
  try {
    if (v) localStorage.setItem("spotLastAuto", JSON.stringify(v)); else localStorage.removeItem("spotLastAuto");
  } catch (_) { /* private mode */ }
  return spotLastAutoMem;
}
// A photo to delete on the server, kept until there is signal to do it.
function spotDelLater(id) {
  try {
    const L = JSON.parse(localStorage.getItem("spotDelLater") || "[]");
    if (!L.includes(id)) L.push(id);
    localStorage.setItem("spotDelLater", JSON.stringify(L));
  } catch (_) { /* private mode */ }
}
// Delete a photo wherever it is: on the phone still (qid), or on the server
// (id; with no signal, done later by spotFlush).
async function spotRemove(rec) {
  if (!rec) return;
  await spotPhone.drop(rec);
  if (rec.qid != null) { try { await spotQ.del(rec.qid); } catch (_) { /* gone already */ } }
  if (rec.id != null) {
    try {
      const r = await fetchIn(`/api/park-photo/${rec.id}`, { method: "DELETE" }, 15000);
      if (!r.ok && r.status !== 404) spotDelLater(rec.id);
    } catch (_) { spotDelLater(rec.id); }
  }
}
function spotThumb(v) {
  const c = document.createElement("canvas"); c.width = 64; c.height = 48;
  const g = c.getContext("2d", { willReadFrequently: true });
  g.drawImage(v, 0, 0, 64, 48);
  const px = g.getImageData(0, 0, 64, 48).data, out = new Array(64 * 48);
  for (let i = 0; i < out.length; i++) out[i] = (px[i * 4] + px[i * 4 + 1] * 2 + px[i * 4 + 2]) >> 2;
  return out;
}
function spotThumbDiff(a, b) {
  if (!a || !b || a.length !== b.length) return 255;
  let d = 0;
  for (let i = 0; i < a.length; i++) d += Math.abs(a[i] - b[i]);
  return d / a.length;
}
// Driven on after a short stop: its photo goes (it is not where the car is).
async function spotShortStopCheck(nw) {
  const last = spotLastAuto();
  if (!last || !nw.ts || spotSpeed(nw) < 3) return;
  const sec = nw.ts - last.at / 1000;
  if (sec <= 5) return;                       // the stop itself
  spotLastAuto(null);
  if (sec > SPOT_SHORT_MS / 1000) return;     // a real park, left later
  await spotRemove(last);
  spotLog(`short stop: driven on after ${Math.round(sec / 60)} min, its photo removed`);
  if (lastData && lastData.park_spot && lastData.park_spot.id === last.id) { lastData.park_spot = null; renderKpis(lastData); }
}
// The car's speed as Auto Spot reads it: its newest reading invalid is the
// car coming to a stop (Tesla often sends that in place of 0, and the last
// speed it did send stays at a crawl: 30 Nov, a photo at a light in D with
// car and phone in good signal). The gauge keeps its own reading.
function spotSpeed(nw) { return nw.speed_inv ? 0 : +nw.speed_kmh || 0; }
function spotAutoTick(L) {
  if (STATIC_MODE) return;
  spotPlaces();   // refreshed on the phone every 6 h, while there is signal
  const nw = (L && L.now) || {};
  if (spotLastAuto() && !spotAuto.run) spotShortStopCheck(nw);
  const fresh = nw.age_sec == null || nw.age_sec < 90;
  // P only when the car said Park: the server's "shift" also reads an invalid
  // or not yet heard gear as P (a photo at a light in D, 24 Nov).
  const saidP = nw.gear_raw === undefined ? nw.shift === "P" : nw.gear_raw === "ShiftStateP";
  const gear = !fresh ? null : nw.shift === "P" && !saidP ? null : nw.shift;
  const moving = spotSpeed(nw) > 0;
  // Armed by the car heard driving NOW (a reading under 15 s old, newer than
  // the last camera run): the last reading resent while the car is quiet
  // (D, up to 90 s old) re-armed it, and near home the no-signal camera
  // took a photo every ~10 s (29 Nov, in test).
  const heardAt = nw.ts ? +nw.ts * 1000 : Date.now() - (+nw.age_sec || 0) * 1000;
  const heardNow = nw.age_sec != null && nw.age_sec < 15 && heardAt > (spotAuto.lastRunAt || 0);
  if (heardNow && ((gear && gear !== "P") || moving)) { spotAuto.armed = true; spotAuto.drivenAt = Date.now(); spotAuto.pSince = 0; spotAuto.retries = 0; spotAuto.retryAt = 0; }
  if (spotAuto.run) {
    // The ask box (no signal) closes once the car is heard again, driving.
    // Heard since the camera opened, not just lately.
    const heard = nw.age_sec != null && nw.age_sec < 15 && (!spotAuto.run.at || heardAt > spotAuto.run.at - 1000);
    // A photo asked for by tap (Retake, or Take photo with no signal) goes
    // ahead on the car's old gear; only the car heard driving stops it.
    // The no-signal camera also stops once the car is heard again in a
    // driving gear, moving or not: it was a gap in the signal, not a park.
    if (spotAuto.run.still && heard && gear && gear !== "P") spotAutoStop(`Cancelled: car heard again in ${gear}`);
    // Heard saying Park since the camera opened: parked, no need to wait on.
    else if (spotAuto.run.still && heard && saidP && spotAuto.run.now) spotAuto.run.now("the car said Park");
    else if (spotAuto.run.manual ? heard && moving : gear && gear !== "P") spotAutoStop("Cancelled: car in " + (gear || "motion"));
    return;
  }
  if (!gear) return;   // a frame without the gear: wait for the next
  if (!spotAuto.armed || gear !== "P" || moving) { spotAuto.pSince = 0; spotAuto.lastWhyP = null; return; }
  if (!spotAuto.pSince) spotAuto.pSince = Date.now();
  if (Date.now() - spotAuto.pSince < SPOT_AUTO_P_MS) return;
  if (Date.now() < (spotAuto.retryAt || 0)) return;   // waiting to try the camera again
  if (!spotAutoOn() || document.visibilityState !== "visible" || !spotMounted() || !(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)) {
    const r = !spotAutoOn() ? "Auto Spot is off" : document.visibilityState !== "visible" ? "app not on screen"
      : !spotMounted() ? "phone upright (not in its mount)" : "no camera in this browser";
    // Its own memory of what it last said: shared with the no-signal check,
    // the two overwrote each other and the same line was logged every second.
    if (spotAuto.lastWhyP !== r) { spotAuto.lastWhyP = r; spotLog(`in P, no camera: ${r}`); }
    return;
  }
  spotAuto.armed = false;
  spotLog("in P 3 s: camera on");
  spotAutoRun();
}
// No signal underground: the car's P never arrives. Armed (driven), last heard
// at a crawl, and nothing new from the car for SPOT_QUIET_S: the camera opens
// and takes the photo once its picture has stood still (spotStillWatch).
// 40 km/h, not a crawl: on 20 Nov the car was last heard at 20 km/h as it
// rolled into a car park with no signal, and a 15 km/h limit kept the camera
// shut. The still-picture check is what waits for the car to stop.
// The same 30 s everywhere (27 Dec, asked for): near Home it was 12 s until then.
// SPOT_SAY_S: how long before the Live page says why there will be no camera.
const SPOT_QUIET_S = 30, SPOT_SAY_S = 12, SPOT_CRAWL_KMH = 40;
// Your saved places (Home, Office...), kept on the phone so they are there
// with no signal: going quiet near one is arriving at its car park, even when
// the car was last heard stopped (the barrier before the ramp), which away
// from them reads as a light (24 Nov: no photo at home after a barrier stop).
// The phone counts as off the server with nothing from it this long (the
// live stream sends at least every 15 s).
// 0.5 km, not 0.25: the car's last word can come a few hundred metres
// before its bay, where the signal went on the way in (8 Dec).
const SPOT_PLACE_KM = 0.5, SPOT_SPOT_KM = 0.3, SPOT_PHONE_OFF_MS = 20000;
// The phone's GPS, asked at most once a minute and only when its permission
// is already given (no prompt pops up over the mount): a fix worse than
// SPOT_SKY_ACC_M, or none in 10 s, is a roof over the car.
const SPOT_SKY_ACC_M = 60;
// Last heard at this or slower, away from saved places: standing or nearly
// (a light, a queue, a pick-up bay), not rolling into a car park.
const SPOT_STOP_KMH = 5;
function spotSky() {
  const c = spotSky.c;
  // Not answered in 15 s (its own 10 s limit does not run while an iPhone's
  // permission question is on screen): unknown, not asked for ever.
  if (c && c.state === "asking" && Date.now() - c.at > 15000) c.state = "noperm";
  if (c && Date.now() - c.at < 60000) return c;
  const r = spotSky.c = { at: Date.now(), state: "asking" };
  const done = (state, acc, moving) => { if (spotSky.c === r) Object.assign(r, { state, acc: acc ? Math.round(acc) : 0, moving: !!moving }); };
  const ask = () => navigator.geolocation.getCurrentPosition(
    (p) => { const a = p.coords.accuracy || 9999, sp = p.coords.speed;
      // Where the phone is, when the fix is good enough to place it.
      if (a <= 300) Object.assign(r, { lat: p.coords.latitude, lon: p.coords.longitude });
      done(a > SPOT_SKY_ACC_M ? "roof" : "open", a, sp != null && sp > 2); },
    (e) => { if (e && e.code === 1) spotLocOk(false); done(e && e.code === 1 ? "noperm" : "roof", 0); },
    { enableHighAccuracy: true, maximumAge: 0, timeout: 10000 });
  if (!("geolocation" in navigator)) done("noperm");
  else if (navigator.permissions && navigator.permissions.query) {
    // Or "prompt" once allowed here by a tap: a home-screen app on an
    // iPhone can read "prompt" again after it is reopened.
    navigator.permissions.query({ name: "geolocation" }).then((q) => (q.state === "granted" || (q.state === "prompt" && spotLocOk()) ? ask() : done("noperm")), () => (spotLocOk() ? ask() : done("noperm")));
  } else if (spotLocOk()) ask(); else done("noperm");
  return r;
}
function spotPlaces() {
  let c = null;
  try { c = JSON.parse(localStorage.getItem("spotPlaces") || "null"); } catch (_) { /* private mode */ }
  if (!STATIC_MODE && (!c || c.v !== 3 || Date.now() - c.at > 6 * 3600000) && !spotPlaces.asking) {
    spotPlaces.asking = true;
    // Saved places and the car's usual parking spots (trip ends seen twice
    // or more in 90 days): no saved place is needed for Home.
    fetch("/api/spot-places", { credentials: "same-origin" }).then((r) => (r.ok ? r.json() : null)).then((list) => {
      if (Array.isArray(list)) try { localStorage.setItem("spotPlaces", JSON.stringify({ at: Date.now(), v: 3, list: list.map((p) => ({ name: p.name, lat: p.lat, lon: p.lon, r: p.r, n: p.n || 0 })) })); } catch (_) { /* private mode */ }
    }).catch(() => {}).finally(() => { spotPlaces.asking = false; });
  }
  return (c && c.list) || [];
}
// The car's navigation destination counts as a place: quiet within
// SPOT_NAV_KM of where it was being driven to is arriving there (9 Dec: the
// signal went at 17 km/h by the destination, the phone still online, and no
// photo after P).
const SPOT_NAV_KM = 0.5;
function spotNearNav(L, nw) {
  const nav = L && L.nav;
  if (!nav) return null;
  const name = "the navigation's destination" + (nav.name ? ` (${glNavName(nav.name) || nav.name})` : "");
  if (nav.km != null && +nav.km <= SPOT_NAV_KM) return name;
  if (nav.dest_lat != null && nav.dest_lon != null && nw.lat != null && nw.lon != null) {
    const dy = (nav.dest_lat - nw.lat) * 110.57, dx = (nav.dest_lon - nw.lon) * 111.32 * Math.cos(nw.lat * Math.PI / 180);
    if (Math.hypot(dx, dy) <= SPOT_NAV_KM) return name;
  }
  return null;
}
// What the no-signal check is doing, shown on the Live page while the car is
// quiet, so a screenshot says why there was (or was not) a photo.
function spotStatus(t) {
  t = t ? "📷 " + (t.length > 60 ? t.slice(0, 58) + "…" : t) : null;
  if (spotAuto.status === t) return;
  spotAuto.status = t;
  const el = document.querySelector(".gl-spotstat");
  if (el && t) el.textContent = t;
  else if (lastData && glanceVisible()) renderGlance(lastData);
}
function spotNearPlace(lat, lon) {
  if (lat == null || lon == null) return null;
  for (const p of spotPlaces()) {
    if (p.lat == null || p.lon == null) continue;
    const dy = (p.lat - lat) * 110.57, dx = (p.lon - lon) * 111.32 * Math.cos(lat * Math.PI / 180);
    // A usual spot (n: trips ended there) is where the car was last heard
    // on those arrivals, where its signal goes: a smaller circle, so the
    // lights near the many places a car ends up twice stay outside it.
    if (Math.hypot(dx, dy) <= Math.max(p.n ? SPOT_SPOT_KM : SPOT_PLACE_KM, +p.r || 0)) return p.name || "a saved place";
  }
  return null;
}
setInterval(() => {
  try {
    if (STATIC_MODE) return;
    // Silence counts only while the Live page has been on screen to hear the
    // car: another tab, another app or the phone upright stops the stream
    // (or this timer), and the old reading then looks like lost signal.
    const t = Date.now(), seen = spotOnLive() && spotMounted();
    if (!seen || t - (spotAuto.tickAt || 0) > 6000) spotAuto.viewSince = t;
    spotAuto.tickAt = t;
    if (!seen) spotAuto.pSince = 0;
    // A camera run that never finished (the still watch gives up on its own
    // well before this): ended, so it cannot hold Auto Spot off
    // for the rest of the visit without a word.
    if (spotAuto.run) {
      spotStatus(null);   // the camera box says it
      if (spotAuto.run.at && Date.now() - spotAuto.run.at > SPOT_STILL_GIVEUP_MS + 60000) spotAutoStop("Camera run stuck: ended");
      return;
    }
    spotLocEarly();
    const L = glLiveState.data, nw = (L && L.now) || {};
    if (nw.age_sec == null || !glLiveState.recvAt) { spotStatus(null); return; }
    const viewed = (t - spotAuto.viewSince) / 1000;
    // And only from when the newest reading reached the phone: on a weak signal
    // it can be 25 s old already as it comes in, and the camera then opened a
    // few seconds after the signal went.
    if (nw.ts !== spotAuto.tsSeen) { spotAuto.tsSeen = nw.ts; spotAuto.tsAt = glLiveState.recvAt; }
    const quiet = Math.min(+nw.age_sec + (t - glLiveState.recvAt) / 1000, seen ? viewed : Infinity,
      nw.ts ? (t - spotAuto.tsAt) / 1000 : Infinity);
    if (quiet < 6 || !spotOnLive()) spotStatus(null);
    // Past the wait but held back: say why, once per reason.
    const why = (r) => {
      if (quiet >= SPOT_SAY_S) spotStatus("no camera: " + r);
      if (quiet >= SPOT_SAY_S && spotAuto.lastWhy !== r) { spotAuto.lastWhy = r; spotLog(`no signal ${Math.round(quiet)} s, no camera: ${r}`); }
    };
    // Gone quiet soon after a P photo, last word P: maybe a short stop and
    // then driven on with no signal. Look again; the same view takes nothing.
    const la = spotLastAuto();
    const saidP = nw.gear_raw === undefined ? nw.shift === "P" : nw.gear_raw === "ShiftStateP";
    const afterShort = la && la.via === "P" && !la.followed && saidP
      && Date.now() - la.at <= SPOT_SHORT_MS;
    if (afterShort) {
      if (quiet < SPOT_QUIET_S) { if (quiet >= 6) spotStatus(`car quiet ${Math.round(quiet)} s after a P photo · looking again at ${SPOT_QUIET_S} s`); return; }
      if (!spotAutoOn() || !spotOnLive()) return;
      if (!spotMounted()) return why("phone upright (not in its mount)");
      spotLastAuto({ ...la, followed: true });
      spotLog(`no signal ${Math.round(quiet)} s within ${Math.round((Date.now() - la.at) / 60000)} min of a P photo: camera on, new photo only if the view differs`);
      spotAutoRun("still", la.thumb);
      return;
    }
    if (la && la.via === "still" && !la.followed && !spotAuto.armed && !saidP && la.thumb
      && t - la.at >= SPOT_RECHECK_MS && t - la.at <= SPOT_SHORT_MS && quiet >= SPOT_QUIET_S
      && (t - quiet * 1000) < la.at && viewed * 1000 >= t - la.at && spotAutoOn() && seen) {
      spotLastAuto({ ...la, followed: true });
      spotLog("a minute after the no-signal photo: looking once more, new photo only if the view differs");
      spotAutoRun("still", la.thumb);
      return;
    }
    if (!spotAuto.armed) return why("not armed (no driving seen since the last photo)");
    if (Date.now() < (spotAuto.retryAt || 0)) { spotStatus("camera failed: trying again shortly"); return; }
    if (!spotAutoOn()) return why("Auto Spot is off");
    if (document.visibilityState !== "visible") return why("app not on screen");
    if (!spotOnLive()) return why("not on the Live page");
    if (!spotMounted()) return why("phone upright (not in its mount)");
    // The car did say Park, but no frame came after it to count the 3 s on
    // (spotAutoTick runs per frame), or it came late, sent once the car had
    // signal again: counted here on the phone's own clock. Only soon after
    // driving, and not on a reading from before the page was on screen until
    // the stream has had time to send a newer one.
    if (saidP) {
      if (t - (spotAuto.drivenAt || 0) > 10 * 60000) return why("last heard in P, not driven for 10 min");
      if (glLiveState.recvAt < spotAuto.viewSince && viewed < 8) return;
      if (!spotAuto.pSince) spotAuto.pSince = t;
      if (t - spotAuto.pSince < SPOT_AUTO_P_MS) return;
      if (!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)) return why("no camera in this browser");
      spotAuto.armed = false;
      spotLog(`in P 3 s, nothing after it from the car: camera on`);
      spotAutoRun();
      return;
    }
    // Last heard at town speed (or stopped at the barrier), then nothing: the
    // signal went. With the full field set the car sends pack current every
    // second, standing at a light included, so a 30 s silence is lost signal,
    // not a stop. Faster than SPOT_CRAWL_KMH is a dead spot on the road.
    const v = spotSpeed(nw);
    // Last heard standing in D: a light or a queue. The car can go quiet
    // there too, and the still view then took a photo at the light (24 Nov).
    let near = spotNearPlace(nw.lat, nw.lon) || spotNearNav(L, nw);
    // The phone's own signal: underground it goes too, while on the road it
    // is only the car's that drops out (its modem is weaker), and the camera
    // then waited through the drive and photographed a light in D (29 Nov).
    // Away from saved places, only with the phone off the server as well.
    const phoneOff = navigator.onLine === false || t - Math.max(glLiveState.recvAt, spotAuto.viewSince) >= SPOT_PHONE_OFF_MS;
    if (quiet < SPOT_QUIET_S) {
      spotAuto.lastWhy = null;
      if (quiet >= 6) spotStatus(`car quiet ${Math.round(quiet)} s · camera at ${SPOT_QUIET_S} s${near ? " (near " + near + ")" : ""}`);
      return;
    }
    if (v > SPOT_CRAWL_KMH) return why(`last heard at ${Math.round(v)} km/h`);
    // Last heard standing in D, away from saved places: a light, a queue or
    // a pick-up bay, whatever the phone's signal or GPS says (30 Nov: with
    // both in strong signal, the camera opened at a light once this check
    // only ran with the phone offline).
    // With the phone's signal gone as well it is not a light on the road
    // (both lost there was never seen): the car stopping at a barrier or
    // crawling down a ramp as the signal went is the car park (8 Dec: no
    // photo arriving with no signal).
    if (v <= SPOT_STOP_KMH && !near && !phoneOff) {
      // Where the phone itself is, if its location is allowed: near a usual
      // spot is arriving, wherever the car was last heard.
      const g = spotSky();
      const gn = g.lat != null ? spotNearPlace(g.lat, g.lon) : null;
      if (gn) near = gn + " (by the phone's GPS)";
      else if (g.state !== "asking") return why(`last heard stopped in ${(nw.gear_raw || nw.shift || "gear").replace("ShiftState", "")} (a light or a queue)`);
      else { spotStatus("checking the phone's GPS"); return; }
    }
    // The phone keeps a weak signal in many car parks (30 Nov: no photo
    // after the phone-offline rule), so with the phone still online its own
    // GPS decides: none under a roof is a car park, a clear fix is the road.
    let sky = "";
    if (!phoneOff && !near) {
      const g = spotSky();
      if (g.state === "asking") { spotStatus("checking the phone's GPS"); return; }
      const gn = g.lat != null ? spotNearPlace(g.lat, g.lon) : null;
      if (gn) near = gn + " (by the phone's GPS)";
    }
    if (!phoneOff && !near) {
      const g = spotSky();
      if (g.state === "open") return why(`phone GPS clear (±${g.acc} m${g.moving ? ", moving" : ""}): on the road, only the car's signal gone`);
      // No GPS to tell a car park from the road: no camera. Waiting longer
      // than a light was not enough (lights here run past 2 min), and a car
      // park with signal for the phone is caught once location is allowed.
      if (g.state === "noperm") return why("phone online, location not allowed: car park or road unknown (allow it under Where I Parked)");
      sky = `, phone GPS ${g.acc ? "weak ±" + g.acc + " m" : "lost"} (under a roof)`;
    }
    spotAuto.lastWhy = null;
    spotLog(`no signal ${Math.round(quiet)} s, last ${Math.round(v)} km/h ${nw.shift || "?"}${near ? " near " + near : ""}${phoneOff ? ", phone offline too" : sky}: camera on, photo once parked`);
    spotAuto.armed = false;
    spotStatus("camera on: photo once parked");
    spotAutoRun("still");
  } catch (e) {
    // Never in the way of the live page, but said: a silent failure here
    // left no photo and no word why.
    const m = (e && e.message) || String(e);
    if (spotAuto.lastErr !== m) { spotAuto.lastErr = m; spotLog("no-signal check failed: " + m); }
    spotStatus("check failed: " + m);
  }
}, 2000);
function spotAutoBox() {
  let box = document.getElementById("spot-auto");
  if (!box) {
    box = document.createElement("div");
    box.id = "spot-auto";
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-label", "Auto Spot photo");
    document.body.appendChild(box);
  }
  return box;
}
async function spotAutoRun(retake, notView) {
  const box = spotAutoBox();
  const still = retake === "still";
  const run = { stream: null, timer: 0, id: null, manual: !!retake, still, notView: notView || null };
  spotAuto.run = run;
  spotAuto.lastRunAt = Date.now();
  box.className = "on";
  box.innerHTML = `<video playsinline muted autoplay></video>
    <div class="spa-bar"><b>📷 Auto Spot</b><span class="spa-msg">${still ? "No signal from the car · photo once parked" : "Starting camera…"}</span>
    ${still ? '<button type="button" data-spa="now">Take now</button>' : ""}
    <button type="button" data-spa="cancel">Cancel</button></div>`;
  run.at = Date.now();
  try {
    // Not answered in 12 s (an iPhone permission prompt left open, or the
    // camera never starting): given up, so Auto Spot is free for the next
    // park instead of waiting on it for the rest of the visit.
    const ask = navigator.mediaDevices.getUserMedia({ audio: false,
      video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } } });
    run.stream = await Promise.race([ask, new Promise((_, no) => setTimeout(() => no(Object.assign(new Error("no answer in 12 s"), { name: "Timeout" })), 12000))]);
    if (spotAuto.run !== run) { run.stream.getTracks().forEach((t) => t.stop()); return; }
  } catch (e) {
    spotLog(`camera failed: ${(e && (e.name || e.message)) || e}`);
    if (!(e && e.name === "NotAllowedError") && spotAutoRetry(run, "camera did not start")) return;
    spotAutoStop(e && e.name === "NotAllowedError" ? "Camera not allowed: tap 📷 Spot instead" : "No camera: tap 📷 Spot instead", 6000);
    return;
  }
  // The camera taken away mid-run (an iPhone system alert, a call): tried
  // again rather than a photo of a frozen or black frame.
  for (const t of run.stream.getVideoTracks()) {
    t.addEventListener("ended", () => { if (spotAuto.run === run && !run.saved) spotAutoRetry(run, "camera interrupted"); });
  }
  if (spotAuto.run !== run) { run.stream.getTracks().forEach((t) => t.stop()); return; }
  const v = box.querySelector("video");
  v.srcObject = run.stream;
  try { await v.play(); } catch (_) { /* autoplay of a muted inline stream is allowed */ }
  const msg = box.querySelector(".spa-msg");
  if (still) { spotStillWatch(run, v, msg); return; }
  spotFocusWatch(run, v, msg);
}
// With no P from the car: the camera looks out of the windscreen, and the
// picture stops changing only when the car stops. A coarse grid of the
// picture (16 x 12) is compared four times a second by its pattern, not its
// brightness (spotGridMatch), so the flicker of a car park's lights and the
// camera's exposure stepping in the dark do not read as movement; still for
// SPOT_STILL_MS, the photo is taken.
// The last seconds of frames are kept: the phone lifted out of its mount
// (stopped, leaving) saves the frame from before it was lifted, the bay;
// never still within SPOT_STILL_GIVEUP_MS, the photo is taken anyway.
// 20 s, not 3 (25 Dec: taken at a stop on the way in): a barrier, a ramp or a
// queue stands still for 3 s as well. Leaving sooner loses nothing: the phone
// lifted out, the app left or the car's own P takes it at once. Looking for a
// bay can take minutes, so it is given 10 before a photo is taken anyway.
const SPOT_STOP_MS = 3000, SPOT_STILL_MS = 20000, SPOT_STILL_GIVEUP_MS = 600000, SPOT_STILL_MATCH = 0.95;
// Looked at once more this long after a no-signal photo: a queue longer than
// 20 s and then driven on shows another view, and that photo replaces it.
const SPOT_RECHECK_MS = 60000;
// How sharp the top of the picture is (the view through the windscreen; the
// dashboard is below it), and how bright. Sharp: fine detail against coarse, so
// neither the light nor what is in view matters much, only the blur. crop: the
// middle part of the picture to look at (the wide camera), 1 for all of it.
// The middle value of 18 parts of the view, so one part full of raindrops, or
// the edge of the dashboard, does not speak for the rest.
function spotAhead(g, src, w, h, crop) {
  const k = crop || 1, W = 960, H = Math.max(8, Math.round(W * h * SPOT_AHEAD / w));
  if (g.canvas.width !== W || g.canvas.height !== H) { g.canvas.width = W; g.canvas.height = H; }
  g.drawImage(src, w * (1 - k) / 2, h * (1 - k) / 2, w * k, h * k * SPOT_AHEAD, 0, 0, W, H);
  const px = g.getImageData(0, 0, W, H).data, row = new Float32Array(W);
  const fine = new Float64Array(18), coarse = new Float64Array(18), cnt = new Float64Array(18);
  let lum = 0, n = 0;
  for (let y = 0; y < H; y += 2) {
    const band = Math.min(2, Math.floor(y * 3 / H)) * 6;
    for (let x = 0; x < W; x++) {
      const i = (y * W + x) * 4, l = (px[i] + px[i + 1] * 2 + px[i + 2]) / 4;
      row[x] = l; lum += l; n++;
      if (x > 7) {
        const t = band + Math.floor(x * 6 / W), a = l - row[x - 1], b = l - row[x - 8];
        fine[t] += a * a; coarse[t] += b * b; cnt[t]++;
      }
    }
  }
  // Nothing to focus on (a bare wall, the dark): not called blurry.
  const parts = [];
  for (let t = 0; t < 18; t++) if (coarse[t] / cnt[t] >= 4) parts.push(fine[t] / coarse[t]);
  parts.sort((a, b) => a - b);
  return { lum: lum / n, sharp: parts.length < 4 ? SPOT_SHARP : parts[parts.length >> 1] };
}
function spotFrame(src, w, h, crop, into) {
  const k = crop || 1, z = Math.min(1, 1600 / Math.max(w * k, h * k)), c = into || document.createElement("canvas");
  c.width = Math.round(w * k * z); c.height = Math.round(h * k * z);
  c.getContext("2d").drawImage(src, w * (1 - k) / 2, h * (1 - k) / 2, w * k, h * k, 0, 0, c.width, c.height);
  return c;
}
// Watches the camera until the view ahead is sharp and the picture steady, or
// until max. Resolves to the sharpest frame seen, {canvas, sharp, ms}, or null.
// stop() is asked at every look: true ends it with what there is.
function spotSharpest(run, v, crop, min, max, stop) {
  return new Promise((done) => {
    const g = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
    const t0 = Date.now();
    let prev = null, steady = 0, spare = null;
    run.best = null;
    const near = (a, b, tol) => Math.abs(a - b) <= tol * Math.max(Math.abs(b), 0.001);
    const look = () => {
      if (spotAuto.run !== run || run.saved) { done(null); return; }
      const age = Date.now() - t0;
      let cur = null;
      if (v.videoWidth && v.readyState >= 2) {
        cur = spotAhead(g, v, v.videoWidth, v.videoHeight, crop);
        const lit = prev && near(cur.lum, prev.lum, SPOT_FOCUS_TOL);
        steady = lit && near(cur.sharp, prev.sharp, SPOT_FOCUS_TOL * 3) ? steady + 1 : 0;
        // The newest of equals; only once the brightness has settled, as the
        // grain of a too dark first picture looks like detail.
        if (lit && age >= 400 && (!run.best || cur.sharp >= run.best.sharp * 0.97)) {
          const c = spotFrame(v, v.videoWidth, v.videoHeight, crop, spare);
          spare = run.best ? run.best.canvas : null;
          run.best = { canvas: c, sharp: cur.sharp, ms: age };
        }
        prev = cur;
      }
      const b = run.best;
      if ((b && age >= min && steady >= 2 && cur.sharp >= SPOT_SHARP) || age >= max || stop()) { if (b) b.ms = age; done(b); return; }
      run.timer = setTimeout(look, SPOT_FOCUS_STEP_MS);
    };
    look();
  });
}
// The main camera stayed on the dashboard, and a page cannot tell an iPhone
// where to focus. Its ultra-wide camera keeps near and far sharp at once: one
// picture from that, cut to the same view. Null when there is none, it does not
// answer, or it is no sharper; the main camera's picture is used then.
async function spotWide(run, v, main) {
  const gone = () => spotAuto.run !== run || run.saved;
  let s = null;
  try {
    const cams = await navigator.mediaDevices.enumerateDevices();
    const cam = cams.find((d) => d.kind === "videoinput" && /ultra.?wide|超广角|超廣角/i.test(d.label) && !/front|前/i.test(d.label));
    if (!cam || gone()) return null;
    run.stream.getTracks().forEach((t) => t.stop());   // an iPhone runs one at a time
    let late = false;
    const ask = navigator.mediaDevices.getUserMedia({ audio: false, video: { deviceId: { exact: cam.deviceId }, width: { ideal: 3840 }, height: { ideal: 2160 } } });
    ask.then((x) => { if (late) x.getTracks().forEach((t) => t.stop()); }).catch(() => {});
    s = await Promise.race([ask, new Promise((_, no) => setTimeout(() => { late = true; no(new Error("no answer in 3 s")); }, 3000))]);
    if (gone()) { s.getTracks().forEach((t) => t.stop()); return null; }
    run.stream = s;
    v.srcObject = s;
    try { await v.play(); } catch (_) { /* muted inline */ }
    const b = await spotSharpest(run, v, 0.5, 900, 2500, () => !spotMounted());
    run.best = main;
    if (!b || !spotMounted()) return null;
    const use = b.sharp > main.sharp * 1.2;
    spotLog(`view ahead blurry (${main.sharp.toFixed(3)}): wide camera ${b.sharp.toFixed(3)}, ${use ? "used" : "not sharper, not used"}`);
    return use ? b : null;
  } catch (e) {
    spotLog(`view ahead blurry (${main.sharp.toFixed(3)}): wide camera failed: ${(e && (e.message || e.name)) || e}`);
    return null;
  } finally { if (!gone()) run.best = main; }
}
// Saves the main camera's frame, or the wide one's when that frame is blurry.
// The small picture kept to recognise the view is always the main camera's.
async function spotSnapSharp(run, v, main, msg) {
  let use = main;
  run.leave = () => { if (!run.saved) spotAutoSnap(run, v, main.canvas); };
  if (main.sharp < SPOT_SHARP && spotMounted()) {
    if (msg) msg.textContent = "Focusing on the view ahead…";
    use = (await spotWide(run, v, main)) || main;
  }
  if (spotAuto.run !== run || run.saved) return;
  spotAutoSnap(run, v, use.canvas, main.canvas);
}
// Waits for the camera to focus on the view ahead, then takes the photo.
async function spotFocusWatch(run, v, msg) {
  // Ask for continuous focus where the camera lets a page choose; ignored
  // where it does not (iPhone focuses by itself).
  try {
    const tr = run.stream && run.stream.getVideoTracks()[0];
    const caps = tr && tr.getCapabilities ? tr.getCapabilities() : {};
    if (caps.focusMode && caps.focusMode.includes("continuous")) tr.applyConstraints({ advanced: [{ focusMode: "continuous" }] }).catch(() => {});
  } catch (_) { /* not offered */ }
  if (msg) msg.textContent = "Focusing…";
  const mounted = spotMounted();
  // The app left while it focuses: the best picture so far.
  run.leave = () => { if (!run.saved && run.best) { spotLog("app left while focusing: best photo so far"); spotAutoSnap(run, v, run.best.canvas); } };
  const b = await spotSharpest(run, v, 1, SPOT_FOCUS_MIN_MS, SPOT_FOCUS_MAX_MS, () => mounted && !spotMounted());
  if (spotAuto.run !== run || run.saved) return;
  if (!b) { spotAutoSnap(run, v); return; }     // no picture at all: tried again there
  spotLog(`photo after ${(b.ms / 1000).toFixed(1)} s (view ahead ${b.sharp >= SPOT_SHARP ? "sharp" : "blurry"}, ${b.sharp.toFixed(3)})`);
  spotSnapSharp(run, v, b, msg);
}
function spotGrid(g, v) {
  g.drawImage(v, 0, 0, 16, 12);
  const px = g.getImageData(0, 0, 16, 12).data, out = new Float32Array(192);
  let m = 0;
  for (let i = 0; i < 192; i++) { out[i] = (px[i * 4] + px[i * 4 + 1] * 2 + px[i * 4 + 2]) / 4; m += out[i]; }
  m /= 192;
  for (let i = 0; i < 192; i++) out[i] -= m;
  return out;
}
// How alike two grids are in pattern, whatever their brightness or contrast:
// 1 the same view, about 0 or below another. Measured on a simulated car
// park: lights flickering and exposure stepping 0.98-1.00, driving -0.2 to
// 0.2. A view with no pattern at all (dark) counts as the same.
function spotGridMatch(a, b) {
  let sa = 0, sb = 0, sab = 0;
  for (let i = 0; i < 192; i++) { sa += a[i] * a[i]; sb += b[i] * b[i]; sab += a[i] * b[i]; }
  if (sa / 192 < 4 && sb / 192 < 4) return 1;
  return sab / Math.sqrt(sa * sb || 1);
}
function spotStillWatch(run, v, msg) {
  const c = document.createElement("canvas"); c.width = 16; c.height = 12;
  const g = c.getContext("2d", { willReadFrequently: true });
  let prev = null, stillSince = 0, best = -Infinity, lastKeep = 0;
  const kept = [];   // [{t, canvas}], the last few seconds, one a second
  const t0 = Date.now();
  const keepFrame = () => {
    const k = Math.min(1, 960 / Math.max(v.videoWidth, v.videoHeight));
    const f = document.createElement("canvas");
    f.width = Math.round(v.videoWidth * k); f.height = Math.round(v.videoHeight * k);
    f.getContext("2d").drawImage(v, 0, 0, f.width, f.height);
    kept.push({ t: Date.now(), canvas: f });
    while (kept.length > 5) kept.shift();
  };
  const finish = (src, why) => {
    if (run.notView) {
      let th = null;
      try { th = spotThumb(src); } catch (_) { /* no thumb */ }
      if (th && spotThumbDiff(th, run.notView) < SPOT_SAME_DIFF) {
        spotAutoStop("Same view as the last photo: car not moved, none taken", 3000);
        return;
      }
    }
    spotLog(why);
    if (src !== v) { spotAutoSnap(run, v, src); return; }
    run.now = null;
    let sharp = SPOT_SHARP;
    try { sharp = spotAhead(document.createElement("canvas").getContext("2d", { willReadFrequently: true }), v, v.videoWidth, v.videoHeight).sharp; } catch (_) { /* taken as it is */ }
    spotSnapSharp(run, v, { canvas: spotFrame(v, v.videoWidth, v.videoHeight), sharp }, msg);
  };
  const stoppedFor = () => (stillSince ? Date.now() - stillSince : 0);
  // Taken now: tapped, or the car said Park.
  run.now = (why) => { if (!run.saved && v.videoWidth) { clearTimeout(run.timer); finish(v, `${why}: photo taken`); } };
  // The app left (phone locked, another app) with the car standing: parked and
  // going. The last frame, as the camera stops with the page.
  run.leave = () => {
    if (run.saved || stoppedFor() < SPOT_STOP_MS || !kept.length) return;
    clearTimeout(run.timer);
    finish(kept[kept.length - 1].canvas, `app left ${Math.round(stoppedFor() / 1000)} s after stopping: photo from then`);
  };
  const look = () => {
    if (spotAuto.run !== run) return;
    const vis = best === -Infinity ? "-" : best.toFixed(2);
    if (!spotMounted()) {
      // Lifted out of the mount: the car has stopped and you are leaving.
      // The frame from a moment before is the view through the windscreen.
      const before = kept.filter((f) => f.t <= Date.now() - 1500).pop() || kept[0];
      if (before) { finish(before.canvas, `phone lifted out of its mount: photo from ${((Date.now() - before.t) / 1000).toFixed(1)} s before (best match ${vis})`); return; }
      spotAutoStop("Phone taken out of its mount before the camera had a picture: no photo", 3000);
      return;
    }
    if (Date.now() - t0 > SPOT_STILL_GIVEUP_MS) {
      if (v.videoWidth) { finish(v, `never parked in ${SPOT_STILL_GIVEUP_MS / 60000} min (best match ${vis}, still is ${SPOT_STILL_MATCH} or more): photo taken anyway`); return; }
      spotAutoStop("Camera gave no picture: no photo. Tap 📷 Spot.", 5000);
      return;
    }
    if (v.videoWidth) {
      if (Date.now() - lastKeep >= 1000) { lastKeep = Date.now(); try { keepFrame(); } catch (_) { /* skip */ } }
      const cur = spotGrid(g, v);
      if (prev) {
        const d = spotGridMatch(cur, prev);
        if (d > best) best = d;
        if (d >= SPOT_STILL_MATCH) {
          if (!stillSince) stillSince = Date.now();
          const left = Math.ceil((SPOT_STILL_MS - (Date.now() - stillSince)) / 1000);
          msg.textContent = left > 0 ? `Stopped · photo in ${left}… or when you lift the phone` : "Stopped";
          if (Date.now() - stillSince >= SPOT_STILL_MS) { finish(v, `view still for ${SPOT_STILL_MS / 1000} s (match ${d.toFixed(2)})`); return; }
        } else {
          if (stoppedFor() >= SPOT_STOP_MS) spotLog(`stopped ${Math.round(stoppedFor() / 1000)} s, then moved on: not parked, no photo yet`);
          stillSince = 0; msg.textContent = "No signal from the car · photo once parked";
        }
      }
      prev = cur;
    }
    run.timer = setTimeout(look, 250);
  };
  look();
}
async function spotAutoSnap(run, v, frame, view) {
  // frame: a kept frame (a canvas) to save instead of the camera now. view: the
  // main camera's frame, when the one saved came from the wide camera.
  const box = spotAutoBox();
  const src = frame || v;
  const w = frame ? frame.width : v.videoWidth, hgt = frame ? frame.height : v.videoHeight;
  if (!w || !hgt) {
    if (spotAutoRetry(run, "camera gave no picture")) return;
    spotAutoStop("Camera gave no picture: tap 📷 Spot", 6000); return;
  }
  run.saved = true;          // taken: the camera's end from here is ours
  spotAuto.retries = 0;
  const k = Math.min(1, 1600 / Math.max(w, hgt));
  const c = document.createElement("canvas");
  c.width = Math.round(w * k); c.height = Math.round(hgt * k);
  c.getContext("2d").drawImage(src, 0, 0, c.width, c.height);
  let thumb = null;
  try { thumb = spotThumb(view || src); } catch (_) { /* no thumb: no same-spot check */ }
  // The photo itself in the box from now on, not the camera switched off (black).
  c.setAttribute("role", "img"); c.setAttribute("aria-label", "Spot photo just taken");
  const show = (html) => { box.innerHTML = html; box.prepend(c); };
  show('<div class="spa-bar"><b>📷 Auto Spot</b><span class="spa-msg">Saving…</span></div>');
  spotAutoRelease(run);
  const meta = spotMeta();
  const blob = await new Promise((r) => c.toBlob(r, "image/jpeg", 0.72));
  const saved = blob ? await spotUpload(blob, true, meta) : null;
  if (spotAuto.run !== run) return;
  if (!saved) { spotAutoStop("Photo not saved: tap 📷 Spot", 6000); return; }
  run.id = saved.id; run.qid = saved.qid;
  // Taken because the view differs from the P photo just before: the car
  // moved on, so that one was a short stop and goes.
  const prevShort = run.notView ? spotLastAuto() : null;
  if (prevShort && (prevShort.id != null || prevShort.qid != null)) {
    spotRemove(prevShort);   // not waited for: no signal, it is done later
    spotLog("short stop: its photo removed, the car parked further on");
  }
  spotLastAuto({ id: saved.id ?? null, qid: saved.qid ?? null, at: Date.now(), via: run.still ? "still" : "P", thumb });
  spotLog(saved.queued ? "photo kept on phone (no answer from the server yet)" : `photo saved #${saved.id}`);
  show(`<div class="spa-bar"><b>${saved.queued ? "Saved on phone ✓" : "Spot saved ✓"}</b>${saved.queued ? '<span class="spa-line">Weak or no signal: it uploads by itself</span>' : ""}
    <button type="button" data-spa="retake">Retake</button><button type="button" data-spa="delete">Delete</button>
    <button type="button" data-spa="close">OK</button></div>
    <button type="button" class="spa-off" data-spa="off">Turn Auto Spot off</button>`);
  // Saved already: with no tap in SPOT_AUTO_OK_S it closes by itself (OK),
  // the button counting down; Retake or Delete within it still work.
  let left = SPOT_AUTO_OK_S;
  const okBtn = box.querySelector('[data-spa="close"]');
  const tick = () => {
    if (spotAuto.run !== run) return;
    if (left <= 0) { spotAutoStop(); return; }
    if (okBtn) okBtn.textContent = `OK (${left})`;
    left--;
    run.timer = setTimeout(tick, 1000);
  };
  tick();
}
function spotAutoRelease(run) {
  if (run && run.stream) { run.stream.getTracks().forEach((t) => t.stop()); run.stream = null; }
  // The camera can pause the keep-awake clip on iPhone: start it again.
  try { glWakeSync(); } catch (_) { /* not on the Live page */ }
}
// Auto Spot's own camera (not one asked for by tap) failing to start, or cut
// off by the phone: tried again SPOT_RETRY_MS later, up to SPOT_RETRIES
// times. 10 Dec: the iPhone's "Could not activate cellular data network"
// alert came up as the signal went, the camera could not start under it,
// and with one try there was no photo. Returns false once out of tries.
const SPOT_RETRIES = 3, SPOT_RETRY_MS = 8000;
function spotAutoRetry(run, why) {
  const auto = run.still || !run.manual;
  const n = (spotAuto.retries || 0) + 1;
  if (!auto || n > SPOT_RETRIES) return false;
  spotAuto.retries = n;
  spotAuto.retryAt = Date.now() + SPOT_RETRY_MS;
  spotAutoStop(`${why}: trying again in ${SPOT_RETRY_MS / 1000} s (${n}/${SPOT_RETRIES})`, SPOT_RETRY_MS - 1000);
  spotAuto._armed = true;   // not the setter: its "armed: car driven" would mislead the log
  return true;
}
function spotAutoStop(note, ms) {
  const run = spotAuto.run;
  if (note) spotLog(note);
  spotAuto.run = null;
  if (run) { clearTimeout(run.timer); spotAutoRelease(run); }
  const box = document.getElementById("spot-auto");
  if (!box) return;
  if (note) {
    box.className = "on note";
    box.innerHTML = `<div class="spa-bar"><span class="spa-msg">${h(note)}</span><button type="button" data-spa="close">OK</button></div>`;
    setTimeout(() => { if (!spotAuto.run && box.classList.contains("note")) { box.className = ""; box.innerHTML = ""; } }, ms || 4000);
  } else { box.className = ""; box.innerHTML = ""; }
}
function spotAutoSet(on) {
  glSave("autoSpot", on ? "on" : "off");
  document.querySelectorAll("[data-spot-autoset]").forEach((el) => { el.checked = on; });
}

document.addEventListener("click", async (e) => {
  const spa = e.target.closest("[data-spa]");
  if (spa) {
    const what = spa.dataset.spa, run = spotAuto.run;
    if (what === "now") { if (run && run.now) run.now("tapped"); return; }
    if (what === "go") { spotAutoStop(); spotAutoRun(true); return; }
    if ((what === "retake" || what === "delete") && run && run.qid != null) {
      spotPhone.drop({ qid: run.qid });
      try { await spotQ.del(run.qid); } catch (_) { /* gone already */ }
      run.qid = null;
    }
    if (what === "retake") {
      const id = run && run.id;
      spotAutoStop();
      if (id) {
        spotRemove({ id });
        if (lastData && lastData.park_spot && lastData.park_spot.id === id) { lastData.park_spot = null; renderKpis(lastData); }
      }
      spotAutoRun(true);
    } else if (what === "delete") {
      const id = run && run.id;
      spotLastAuto(null);
      if (id) {
        spotRemove({ id });
        if (lastData && lastData.park_spot && lastData.park_spot.id === id) { lastData.park_spot = null; renderKpis(lastData); }
      }
      spotAutoStop("Spot photo deleted", 2500);
    } else if (what === "off") {
      spotAutoSet(false);
      spotAutoStop("Auto Spot off. Turn it on again under Where I Parked.", 4000);
    } else spotAutoStop(what === "cancel" ? "Auto Spot cancelled" : "", 2000);
    return;
  }
  if (e.target.closest("[data-gl-spot], [data-spot-take]")) { e.preventDefault(); spotTake(); return; }
  const op = e.target.closest("[data-spot-open]");
  if (op) { spotOpen(op.dataset.spotOpen); return; }
  const pk = e.target.closest("[data-spot-pick]");
  if (pk) { const m = document.getElementById("spot-modal"); m && m._spotDraw && m._spotDraw(pk.dataset.spotPick); return; }
  const del = e.target.closest("[data-spot-del]");
  if (del) {
    if (!confirm("Delete this spot photo?")) return;
    const id = +del.dataset.spotDel;
    if (!id) {                                     // still only on this phone
      const v = await spotPhone.get();
      if (v && v.qid != null) await spotRemove({ qid: v.qid });
    } else await spotRemove({ id });               // with no signal, done later
    if (id && lastData) {
      if (lastData.park_spot && lastData.park_spot.id === id) lastData.park_spot = null;
      const byTrip = lastData.park_photos_by_trip || {};
      Object.keys(byTrip).forEach((k) => { if (byTrip[k] === id) delete byTrip[k]; });
      renderKpis(lastData);
    }
    spotOpen(null);
  }
});
document.addEventListener("keydown", (e) => {
  if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches("[data-spot-open]")) { e.preventDefault(); spotOpen(e.target.dataset.spotOpen); }
});

function kpiCard(label, value, sub, tone) {
  return `<div class="kpi${tone ? " tone-" + tone : ""}"><div class="label">${label}</div>
    <div class="value">${value}</div><div class="sub">${sub || ""}</div></div>`;
}

// Colour band for a 0-100 driving score.
function scoreTone(s) {
  return s >= 85 ? "green" : s >= 70 ? "blue" : s >= 55 ? "amber" : "red";
}

// Semantic rail colour for an efficiency reading vs the rated figure.
// vs_rated_pct is the overshoot: <=0 means at/under rated (good, green),
// a little over is amber, well over is red. Null (unknown) stays neutral.
function effTone(vsRatedPct) {
  if (vsRatedPct == null) return "green";
  return vsRatedPct <= 2 ? "green" : vsRatedPct <= 15 ? "amber" : "red";
}

// Driving Behaviour breakdown (habit costs vs. this driver's own best
// quartile) as supporting detail under the one driving score — not a
// second competing "/100" number, which used to read as a mismatch
// against the main score above it (they grade different things: this
// window vs. rated efficiency, vs. this window's drives vs. each other).
function behaviourHtml(b) {
  if (!b || !b.available) return "";
  const rows = [
    ["Highway >110 km/h", b.speeding_share_pct, b.speeding_penalty_wh],
    ["Stop-and-go", b.stopgo_share_pct, b.stopgo_penalty_wh],
    ["Short trips <3 km", b.short_trip_share_pct, b.short_trip_penalty_wh],
    ["Peak hours", b.peak_hour_share_pct, b.peak_hour_penalty_wh],
    ["Hot weather 33°C+", b.hot_weather_share_pct, b.hot_weather_penalty_wh],
  ].filter(([, share, pen]) => share >= 5 && pen > 0)
   .map(([label, share, pen]) =>
     `<div class="bat-line">${label}: <strong>${share}%</strong> of km · +${pen} Wh/km</div>`)
   .join("");
  return `<div class="score-behaviour">
    <div class="bat-line">Typical driving vs your own best quartile
      (<strong>${Math.round(b.best_quartile_wh_per_km)} Wh/km</strong>)</div>
    ${rows || '<div class="bat-line">No costly habits detected in this window 🎉</div>'}
    ${b.potential_saving_kwh >= 1
      ? `<div class="bat-line">Potential if all drives matched your best: <strong>${b.potential_saving_kwh} kWh</strong></div>`
      : ""}
  </div>`;
}

// Prominent window driving score at the top, with an info popover explaining
// how it's computed, plus the behaviour breakdown underneath — one box, one
// score.
function renderScore(d) {
  const el = document.getElementById("score-banner");
  if (!el) return;
  const drv = d.driving || {};
  const sep = document.getElementById("sep-score");
  // Hide the score (and its separator) when efficiency is unknown (no energy
  // data) — a 0 would wrongly read as "grade E".
  if (!drv.available || drv.eco_score == null) {
    el.style.display = "none";
    if (sep) sep.style.display = "none";
    return;
  }
  el.style.display = "";
  if (sep) sep.style.display = "";
  const s = drv.eco_score, grade = drv.eco_grade;
  const rated = (d.efficiency && d.efficiency.rated_wh_per_km) || 150;
  const info = `How the driving score works:<br>` +
    `It grades this window's efficiency (<strong>${drv.avg_efficiency_wh_per_km} Wh/km</strong>) ` +
    `against your car's rated <strong>${rated} Wh/km</strong>.<br>` +
    `• ~15% under rated → 100 &nbsp; • exactly rated → 85<br>` +
    `• about −1 point per 1% over rated<br>` +
    `Grades: A ≥85 · B ≥70 · C ≥55 · D ≥40 · E below. ` +
    `Lower Wh/km (gentler speed, smoother acceleration, less climate use) lifts it.`;
  el.className = `score-banner tone-${scoreTone(s)}`;
  el.innerHTML =
    // A ring gauge, the same family as the Glance dials.
    `<div class="score-ring"><svg viewBox="0 0 100 100" aria-hidden="true">` +
    `<circle class="sr-track" cx="50" cy="50" r="42" pathLength="100"/>` +
    `<circle class="sr-ticks" cx="50" cy="50" r="48" pathLength="100"/>` +
    `<circle class="sr-fill" cx="50" cy="50" r="42" pathLength="100" stroke-dasharray="${Math.max(0, Math.min(100, s))} 100"/>` +
    `</svg><b>${s}</b><span>/100</span></div>` +
    `<div class="score-text">` +
    `<div class="score-grade">Driving score: grade ${grade}` +
    `<button class="info-btn" data-info="score-info">!</button></div>` +
    `<div class="score-sub">${drv.avg_efficiency_wh_per_km} Wh/km this ${d.window_label || "window"} · ` +
    `${drv.total_distance_km} km over ${drv.total_drives} drives</div>` +
    `<div id="score-info" class="info-pop hidden">${info}</div>` +
    behaviourHtml(drv.behaviour) +
    `</div>`;
  wireInfoButtons(el);
}

// --- Home (garage) page: pick a car, then open its dashboard --------------
function showHome() {
  document.body.classList.add("view-home");
  renderHome();
}
function showCar() {
  document.body.classList.remove("view-home");
  window.scrollTo(0, 0);
}

// Enter a car's dashboard. On the backend, set it as the active car first so the
// whole dashboard follows it; in the static demo there's only one car to show.
async function openCar(vin) {
  wantVin = vin || null;
  if (!STATIC_MODE && vin) {
    // The car opened last is the server's active one already: not waited for.
    let was = null;
    try { was = localStorage.getItem("openedVin"); localStorage.setItem("openedVin", vin); } catch (_) { /* private mode */ }
    try {
      const told = fetchIn("/api/active-vehicle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ vin }),
      }, 6000);
      if (was !== vin) await told; else told.catch(() => {});
    } catch (_) { /* ignore; load() reflects the active car anyway */ }
  }
  showCar();
  await load();
  showOrientHint();
}

// After a car is opened: a short card showing the two ways to hold the phone —
// sideways for the live dashboard, upright for the full data. Shown every time
// until "don't show again" is ticked, only when the phone is upright, and gone
// the moment it is turned sideways.
const ORIENT_KEY = "orientHintOff";
function showOrientHint() {
  let off = false;
  try { off = localStorage.getItem(ORIENT_KEY) === "1"; } catch (_) { /* private mode */ }
  if (off || glanceVisible() || document.getElementById("orient-hint")) return;
  const el = document.createElement("div");
  el.id = "orient-hint";
  el.setAttribute("role", "dialog");
  el.setAttribute("aria-label", "How to view your car");
  el.innerHTML = `<div class="oh-card">
      <div class="oh-title">Two ways to view</div>
      <div class="oh-row">
        <div class="oh-item">
          <svg class="oh-phone land" viewBox="0 0 96 60" aria-hidden="true">
            <rect x="2" y="6" width="92" height="48" rx="8" class="oh-body"/>
            <path d="M24 44a20 20 0 0 1 48 0" class="oh-arc"/><path d="M48 44l12-16" class="oh-needle"/>
            <rect x="9" y="16" width="14" height="9" rx="2" class="oh-tile"/><rect x="9" y="29" width="14" height="9" rx="2" class="oh-tile"/>
            <rect x="73" y="16" width="14" height="9" rx="2" class="oh-tile"/><rect x="73" y="29" width="14" height="9" rx="2" class="oh-tile"/>
          </svg>
          <b>Sideways</b><span>Live dashboard: speed, trip and power, updating every second</span>
        </div>
        <div class="oh-item">
          <svg class="oh-phone port" viewBox="0 0 60 96" aria-hidden="true">
            <rect x="6" y="2" width="48" height="92" rx="8" class="oh-body"/>
            <circle cx="30" cy="22" r="9" class="oh-arc"/>
            <rect x="13" y="38" width="15" height="11" rx="2" class="oh-tile"/><rect x="32" y="38" width="15" height="11" rx="2" class="oh-tile"/>
            <rect x="13" y="53" width="15" height="11" rx="2" class="oh-tile"/><rect x="32" y="53" width="15" height="11" rx="2" class="oh-tile"/>
            <rect x="13" y="68" width="34" height="18" rx="2" class="oh-tile"/>
          </svg>
          <b>Upright</b><span>Full data: score, trips, charges and charts</span>
        </div>
      </div>
      <div class="oh-actions">
        <label class="oh-never"><input type="checkbox"> Don't show again</label>
        <button type="button" class="oh-ok">Got it</button>
      </div>
      <i class="oh-timer"></i>
    </div>`;
  document.body.appendChild(el);
  const close = () => {
    const never = el.querySelector(".oh-never input");
    if (never && never.checked) { try { localStorage.setItem(ORIENT_KEY, "1"); } catch (_) { /* private mode */ } }
    el.classList.add("out");
    clearTimeout(timer);
    window.removeEventListener("resize", onTurn);
    setTimeout(() => el.remove(), 250);
  };
  const onTurn = () => { if (glanceVisible()) close(); };
  const timer = setTimeout(close, 12000);
  window.addEventListener("resize", onTurn);
  el.addEventListener("click", (e) => { if (e.target === el || e.target.closest(".oh-ok")) close(); });
}

// Tesla's own exterior paint names — vehicle.trim is seeded server-side
// from vehicle_config.exterior_color (see routes.py's link handler), so a
// real car's trim string usually contains one of these verbatim (e.g.
// "LR AWD PEARL WHITE MULTI-COAT"). Checked most-specific first; a plain
// colour word (BLACK, WHITE, ...) is the fallback for anything unmatched
// but still colour-ish. Not a VIN field — Tesla VINs don't encode paint —
// this is the actual build-spec colour, which is what a "colour matching
// the car's spec" reads as at a glance.
const PAINT_COLORS = [
  ["ULTRA RED", "#b1181a"], ["RED MULTI-COAT", "#7a2430"],
  ["SOLID BLACK", "#1c1c1e"], ["PEARL WHITE", "#eef0f2"],
  ["MIDNIGHT SILVER", "#54585d"], ["DEEP BLUE METALLIC", "#1a3a5c"],
  ["QUICKSILVER", "#a7a9ac"], ["STEALTH GREY", "#4a4d51"],
  ["BLACK", "#1c1c1e"], ["WHITE", "#eef0f2"], ["SILVER", "#c3c5c7"],
  ["GREY", "#57595d"], ["GRAY", "#57595d"], ["BLUE", "#1e4a78"],
  ["RED", "#9c1c1c"], ["GREEN", "#2f5233"],
];
const DEFAULT_PAINT = "#8b8f96"; // demo/imported cars with no known colour
function carPaintColor(trim) {
  const t = String(trim || "").toUpperCase();
  const hit = PAINT_COLORS.find(([needle]) => t.includes(needle));
  return hit ? hit[1] : DEFAULT_PAINT;
}
// Model Y/X read as an SUV/crossover silhouette; 3/S (and anything
// unrecognised) stay a sedan — the VIN-decoded/API car_type already
// resolves to "Model 3/Y/S/X" server-side (see vin.py), so this is
// literally the car's own spec, not a guess.
function carBodyType(model) {
  return /model\s*[yx]/i.test(String(model || "")) ? "suv" : "sedan";
}
// The car from the side, in its paint, to a Model 3's and a Model Y's own
// measures (length, height, wheels apart): the saloon for a 3 or S, the taller
// hatch for a Y or X. Drawn here, as Tesla gives no picture; the owner's own
// photo takes its place (carPicOpen).
function carIconSvg(color, bodyType) {
  const suv = bodyType === "suv";
  // 1 m = 23.7 units; the ground is y 43, the nose on the right.
  const T = suv ? {
    body: "M8 38.6 C5.6 37.6 4.6 35 4.6 31.5 C4.6 28 5 25.5 6.2 23.2 C6.4 20.8 7.2 18.6 9 17.2 C12 16.4 14 15.3 17 13.6 C27 7.6 39 4.5 52 4.5 C62 4.5 70 6.6 77 11 C81 13.5 84.5 16.2 88 18.7 C97 19.5 105.5 21.5 111.5 25 C114.6 27 115.8 30 115.8 33 C115.8 36.2 114.6 38 111.5 38.8 Z",
    glass: "M22.5 18.2 C24.5 14.8 29 11 35.5 9 C41 7.4 47 6.7 53 6.7 C61 6.7 68.5 8.9 74.5 12.9 C77.6 15 80.3 17.2 82.6 19.4 C64 20.3 40 20 22.5 18.2 Z",
    roof: "M17 13.6 C27 7.6 39 4.5 52 4.5 C62 4.5 70 6.6 77 11 C81 13.5 84.5 16.2 88 18.7", pillar: "M54 6.5 L55.5 20.2", rear: "M39 8 C37 11.5 36 15 36 19.6",
    tail: "M5.3 25.6 C5.7 23.6 6.6 22.2 8.2 21.5 L16.5 21.2 L15.5 22.8 L9 23.5 L7.8 26 Z", lamp: "M102.5 22.7 L111.8 26.4 L113.3 28.2 L106.5 26.6 Z",
  } : {
    body: "M8 38.7 C5.8 37.6 4.8 35.3 4.7 32 C4.6 28.3 5 25 5.9 22.2 C6 20.6 6.3 19.4 7 18.5 C10.5 18.4 14.5 17.8 18.5 16.5 C29 11.8 41 8.8 54.5 8.7 C63 8.7 70 10.6 76.5 14.3 C80.5 16.6 84.2 19 87.6 21.2 C97 21.8 106.5 23.4 112.6 26.4 C114.7 27.6 115.5 29.4 115.7 32 C115.9 35 115.8 37 114.8 38.2 C113.8 38.9 112.8 38.9 111.5 38.9 Z",
    glass: "M21.5 19.2 C29 14.9 41 11 54.5 10.9 C62 10.8 68.5 12.6 74.3 15.9 C77.3 17.7 80 19.6 82.3 21.5 C64 22.4 39 21.9 21.5 19.2 Z",
    roof: "M18.5 16.5 C29 11.8 41 8.8 54.5 8.7 C63 8.7 70 10.6 76.5 14.3 C80.5 16.6 84.2 19 87.6 21.2", pillar: "M53.5 10.7 L55 22.2", rear: "M35 14 C33.5 16.5 33 18.6 33 20.8",
    tail: "M5.2 25.4 C5.5 23.3 6.2 21.7 7.8 21 L17 20.9 L15.8 22.6 L9 23.2 L7.6 25.9 Z", lamp: "M101 23.9 L111.6 26.6 L114 28.4 L106.5 26.9 Z",
  };
  const id = "cg" + (carIconSvg.n = (carIconSvg.n || 0) + 1);
  const wheel = (x) => `<circle cx="${x}" cy="35" r="9.3" fill="#05070a"/><circle cx="${x}" cy="35" r="7.9" fill="#15181d"/><circle cx="${x}" cy="35" r="6.1" fill="#858c95"/><circle cx="${x}" cy="35" r="5.5" fill="#23272e"/>` +
    [0, 72, 144, 216, 288].map((a) => `<path d="M${x - .5} 34.500L${x - 1.7} 29.700M${x + .5} 34.500L${x + 1.7} 29.7" stroke="#a9b0b9" stroke-width="1" transform="rotate(${a} ${x} 35)"/>`).join("") + `<circle cx="${x}" cy="35" r="1.4" fill="#c9ced4"/>`;
  return `<svg viewBox="0 0 120 46" aria-hidden="true">
    <defs><linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1"><stop offset=".2" stop-color="#fff" stop-opacity=".3"/><stop offset=".48" stop-color="#fff" stop-opacity=".08"/><stop offset=".62" stop-color="#000" stop-opacity=".08"/><stop offset="1" stop-color="#000" stop-opacity=".5"/></linearGradient></defs>
    <ellipse cx="60" cy="43" rx="55" ry="1.8" fill="#000" opacity=".55"/>
    <path d="${T.body}" fill="${color}"/><path d="${T.body}" fill="url(#${id})" stroke="rgba(255,255,255,.3)" stroke-width=".5"/>
    <path d="${T.roof}" fill="none" stroke="#0a0e13" stroke-width="1.3"/>
    <path d="${T.glass}" fill="#0d141b" stroke="#05080b" stroke-width=".7"/>
    <path d="${T.pillar}" stroke="#04070a" stroke-width="1.6"/><path d="${T.rear}" fill="none" stroke="#04070a" stroke-width=".9"/>
    <path d="M12 26 C40 24.3 78 24.8 104 28" fill="none" stroke="rgba(255,255,255,.26)" stroke-width=".5"/>
    <path d="M55 22.2 C55.8 27 55.8 32 55 37.200M82 21.5 C83.5 26 83.5 31 82 35.500M33 20.8 C31.5 24 34 27.5 38 31" fill="none" stroke="rgba(0,0,0,.4)" stroke-width=".5"/>
    <path d="M40 25.800H45M62.5 26H67.5" stroke="rgba(0,0,0,.45)" stroke-width=".7"/>
    <path d="M37.5 38H86" stroke="#07090c" stroke-width="1.5"/>
    <path d="M77 21.6 C78 19.5 81 19.5 81.5 21.3 L81 22.6 L77.5 22.6 Z" fill="#0b0f14"/>
    <path d="${T.lamp}" fill="#f1f8ff"/><path d="${T.tail}" fill="#e0262d"/>
    ${wheel(27.8)}${wheel(96)}
  </svg>`;
}

// The owner's photo of the car: chosen from the phone, moved and zoomed to the
// part to show, and kept on the server whole with that part ("x,y,zoom": its
// centre as shares of the photo), so it can be framed again later.
const carCropRead = (t) => { const [x, y, z] = String(t || "").split(",").map(Number); return x >= 0 && y >= 0 && z >= 1 ? { x, y, z } : { x: 0.5, y: 0.5, z: 1 }; };
// Lays the photo in its box, never leaving a gap at an edge. In shares of the
// box, so a card that changes size keeps the same part.
function carPhotoLay(img, box, c) {
  const bw = box.clientWidth, bh = box.clientHeight, iw = img.naturalWidth, ih = img.naturalHeight;
  if (!bw || !bh || !iw || !ih) return;
  const s = Math.max(bw / iw, bh / ih) * c.z, w = iw * s, h = ih * s;
  c.x = Math.min(1 - bw / 2 / w, Math.max(bw / 2 / w, c.x));
  c.y = Math.min(1 - bh / 2 / h, Math.max(bh / 2 / h, c.y));
  Object.assign(img.style, { width: 100 * w / bw + "%", height: 100 * h / bh + "%", left: 100 * (0.5 - c.x * w / bw) + "%", top: 100 * (0.5 - c.y * h / bh) + "%" });
  return { w, h };
}
async function carPhotoSmall(file) {
  const bmp = await createImageBitmap(file, { imageOrientation: "from-image" });
  const k = Math.min(1, 1600 / Math.max(bmp.width, bmp.height)), c = document.createElement("canvas");
  c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
  c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
  return new Promise((ok, no) => c.toBlob((b) => (b ? ok(b) : no(new Error("no picture"))), "image/jpeg", 0.82));
}
const carPic = { vin: "", blob: null, url: null, crop: carCropRead(), set: false };
const CAR_ZOOM_MAX = 6;
function carPicSay(t) { document.getElementById("carpic-say").textContent = t; }
function carPicDraw() {
  const img = document.getElementById("carpic-img"), on = !!img.naturalWidth && !img.hidden;
  if (on) carPhotoLay(img, document.getElementById("carpic-stage"), carPic.crop);
  const z = document.getElementById("carpic-zoom");
  z.disabled = !on; z.value = Math.round(carPic.crop.z * 100);
  document.getElementById("carpic-save").disabled = !on;
  document.getElementById("carpic-pick").textContent = on ? "Another photo" : "Choose photo";
  document.getElementById("carpic-del").classList.toggle("hidden", !carPic.set);
}
function carPicShow(src, crop) {
  const img = document.getElementById("carpic-img");
  carPic.crop = crop;
  img.onload = () => { img.hidden = false; carPicDraw(); };
  img.onerror = () => { img.hidden = true; carPicDraw(); };
  if (src) img.src = src; else { img.hidden = true; img.removeAttribute("src"); carPicDraw(); }
}
function carPicOpen(car) {
  Object.assign(carPic, { vin: car.vin || "", blob: null, set: !!car.photo });
  carPicSay("");
  openModal("carpic-modal");
  carPicShow(car.photo, carCropRead(car.photo_crop));
}
function carPicChoose() {
  const inp = document.createElement("input");
  inp.type = "file"; inp.accept = "image/*"; inp.hidden = true;
  document.body.append(inp);
  inp.addEventListener("cancel", () => inp.remove());
  inp.addEventListener("change", async () => {
    const f = inp.files && inp.files[0];
    inp.remove();
    if (!f) return;
    carPicSay("Opening the photo…");
    try { carPic.blob = await carPhotoSmall(f); } catch (_) { carPicSay("This photo cannot be read. Try another one."); return; }
    if (carPic.url) URL.revokeObjectURL(carPic.url);
    carPic.url = URL.createObjectURL(carPic.blob);
    carPicSay("");
    carPicShow(carPic.url, carCropRead());
  });
  inp.click();
}
async function carPicSend(method, path, body) {
  const btns = [...document.querySelectorAll("#carpic-modal .btn")], was = btns.map((b) => b.disabled);
  btns.forEach((b) => { b.disabled = true; });
  try {
    const r = await fetchIn(`/api/car-photo${path}`, { method, body }, 60000);
    if (!r.ok) throw new Error();
    closeModal("carpic-modal");
    renderHome();
  } catch (_) { carPicSay("Not saved. Check your signal and try again."); }
  btns.forEach((b, i) => { b.disabled = was[i]; });
}
function carPicSave() {
  const c = carPic.crop, q = `?vin=${encodeURIComponent(carPic.vin)}&crop=${c.x.toFixed(4)},${c.y.toFixed(4)},${c.z.toFixed(3)}`;
  carPicSay("Saving…");
  if (!carPic.blob) return carPicSend("POST", "/crop" + q);
  const fd = new FormData();
  fd.append("file", carPic.blob, "car.jpg");
  return carPicSend("POST", q, fd);
}
{
  // One finger moves the photo, two pinch it, about the point between them; a
  // mouse wheel, the slider and the arrow keys do the same.
  const stage = document.getElementById("carpic-stage"), img = document.getElementById("carpic-img"), at = new Map();
  const move = (dx, dy) => { const r = carPhotoLay(img, stage, carPic.crop); if (r) { carPic.crop.x -= dx / r.w; carPic.crop.y -= dy / r.h; carPicDraw(); } };
  const zoom = (k, px, py) => {
    const b = stage.getBoundingClientRect(), c = carPic.crop, z = Math.min(CAR_ZOOM_MAX, Math.max(1, c.z * k)), f = z / c.z;
    const dx = px == null ? 0 : px - b.left - b.width / 2, dy = py == null ? 0 : py - b.top - b.height / 2;
    c.z = z; carPicDraw(); move(dx * (1 - f), dy * (1 - f));
  };
  const mid = () => { const p = [...at.values()]; return p.length < 2 ? { x: p[0].x, y: p[0].y, d: 0 } : { x: (p[0].x + p[1].x) / 2, y: (p[0].y + p[1].y) / 2, d: Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y) }; };
  stage.addEventListener("pointerdown", (e) => { if (img.hidden || at.size >= 2) return; at.set(e.pointerId, { x: e.clientX, y: e.clientY }); try { stage.setPointerCapture(e.pointerId); } catch (_) { /* gone already */ } });
  stage.addEventListener("pointermove", (e) => {
    if (!at.has(e.pointerId)) return;
    const a = mid(); at.set(e.pointerId, { x: e.clientX, y: e.clientY }); const b = mid();
    move(b.x - a.x, b.y - a.y);
    if (a.d > 0 && b.d > 0) zoom(b.d / a.d, b.x, b.y);
  });
  for (const t of ["pointerup", "pointercancel"]) stage.addEventListener(t, (e) => at.delete(e.pointerId));
  stage.addEventListener("wheel", (e) => { e.preventDefault(); if (!img.hidden) zoom(Math.exp(-e.deltaY / 400), e.clientX, e.clientY); }, { passive: false });
  stage.addEventListener("keydown", (e) => { const d = { ArrowLeft: [12, 0], ArrowRight: [-12, 0], ArrowUp: [0, 12], ArrowDown: [0, -12] }[e.key]; if (d && !img.hidden) { e.preventDefault(); move(...d); } });
  document.getElementById("carpic-zoom").addEventListener("input", (e) => zoom(e.target.value / 100 / carPic.crop.z));
  document.getElementById("carpic-pick").addEventListener("click", carPicChoose);
  document.getElementById("carpic-save").addEventListener("click", carPicSave);
  document.getElementById("carpic-del").addEventListener("click", () => {
    if (confirm("Remove your photo? The drawing comes back.")) carPicSend("DELETE", "?vin=" + encodeURIComponent(carPic.vin));
  });
  window.addEventListener("resize", () => { if (!document.getElementById("carpic-modal").classList.contains("hidden")) carPicDraw(); });
}

function carCard(car) {
  const btn = document.createElement("button");
  btn.className = "car-card";
  const ico = document.createElement("span");
  ico.className = "car-card-ico";
  const drawn = () => { ico.innerHTML = carIconSvg(carPaintColor(car.trim), carBodyType(car.model)); };
  if (car.photo) {
    const pic = document.createElement("img");
    pic.alt = "";
    pic.onerror = drawn;
    pic.onload = () => carPhotoLay(pic, ico, carCropRead(car.photo_crop));
    pic.src = car.photo;
    ico.append(pic);
  } else drawn();
  const main = document.createElement("span");
  main.className = "car-card-main";
  const name = document.createElement("span");
  name.className = "car-card-name";
  name.textContent = car.name || "My EV";
  const sub = document.createElement("span");
  sub.className = "car-card-sub";
  const realVin = car.vin && !/^(DEMO|IMPORT|LINKED)/.test(car.vin);
  sub.textContent = [car.model, realVin ? car.vin : ""]
    .filter(Boolean).join(" · ") || "Tap to view analytics";
  main.append(name, sub);
  const go = document.createElement("span");
  go.className = "car-card-go";
  go.textContent = "›";
  // What the car is doing now, filled in by homeLive() below: a dot that is
  // lit while the car is streaming, the battery as a small bar, the state.
  if (realVin) {
    btn.dataset.vin = car.vin;
    const live = document.createElement("span");
    live.className = "car-card-live";
    live.innerHTML = '<b class="cl-dot"></b><span class="cl-txt">checking…</span>' +
      '<span class="cl-bat" hidden><i></i></span>';
    main.append(live);
  }
  btn.append(ico, main, go);
  btn.addEventListener("click", () => openCar(car.vin));
  if (!realVin) return btn;
  // On the picture: a camera to add a photo, a pencil to change or frame it again.
  const wrap = document.createElement("div"), add = document.createElement("button");
  wrap.className = "car-card-wrap";
  add.type = "button";
  add.className = "car-card-add";
  add.innerHTML = `<span>${car.photo ? "✏️" : "📷"}</span>`;
  add.setAttribute("aria-label", `${car.photo ? "Change the" : "Add a"} photo of ${car.name || "your car"}`);
  add.addEventListener("click", () => { carPicOpen(car); if (!car.photo) carPicChoose(); });
  wrap.append(btn, add);
  return wrap;
}

// Populate the landing page: app version/clock (handled by the clock/build
// tickers) plus a card per car, and reveal Unlink only when a car is linked.
let homeAgain = 0;
async function renderHome() {
  const cars = document.getElementById("home-cars");
  let list = [], mode = "demo", failed = false;
  clearTimeout(homeAgain);
  if (STATIC_MODE) {
    const ds = importedDataset() || (await demoDataset());
    mode = ds.source === "imported" ? "imported" : "demo";
    list = [{ vin: "", name: mode === "imported" ? "Imported data" : "Demo car", model: "" }];
  } else {
    try {
      const [health, vs] = await Promise.all([fetchIn("/api/health", {}, 12000), jsonIn("/api/vehicles", 12000)]);
      const hb = JSON.parse(health.body);
      mode = hb.mode;
      if (!health.kept) setBuildInfo(hb.build);   // a kept copy names an older build
      const real = (vs || []).filter((v) => !/^(DEMO|IMPORT)/.test(v.vin));
      list = (mode === "live" && real.length) ? real : (vs || []);
    } catch (_) { list = []; failed = true; }
  }
  const badge = document.getElementById("home-badge");
  if (badge) { badge.textContent = mode; badge.className = "badge " + mode; }
  document.getElementById("btn-unlink")?.classList.toggle("hidden", mode !== "live");
  // Compare is only meaningful with more than one real car on the account.
  document.getElementById("btn-compare")?.classList.toggle(
    "hidden", STATIC_MODE || mode !== "live" || list.length < 2);

  // An odd number of action tiles: the last one takes the whole row.
  const tiles = [...document.querySelectorAll(".home-actions .btn:not(#btn-link):not(.hidden)")];
  tiles.forEach((b) => b.classList.remove("ha-wide"));
  if (tiles.length % 2 === 1) tiles[tiles.length - 1].classList.add("ha-wide");

  // No answer is not "no car": what is shown stays, and it is asked again.
  if (failed) {
    homeAgain = setTimeout(() => { if (document.body.classList.contains("view-home")) renderHome(); }, 5000);
    if (cars.querySelector(".car-card")) return;
  }
  cars.innerHTML = "";
  if (!list.length) {
    const p = document.createElement("p");
    p.className = "home-empty";
    p.textContent = failed ? "No connection to your server. Trying again…" : "No car yet — link your Tesla account or load a data export below to begin.";
    cars.appendChild(p);
    return;
  }
  for (const c of list) cars.appendChild(carCard(c));
  homeLive();
}

// The live line on each car card, from the same memory-only endpoint the Live
// page uses (no database read). Refreshed every few seconds while the garage
// page is showing.
let homeLiveTimer = null;
async function homeLive() {
  clearTimeout(homeLiveTimer);
  if (STATIC_MODE || !document.body.classList.contains("view-home")) return;
  for (const card of document.querySelectorAll("#home-cars .car-card[data-vin]")) {
    const txt = card.querySelector(".cl-txt"), dot = card.querySelector(".cl-dot");
    const bat = card.querySelector(".cl-bat");
    try {
      const L = await jsonIn("/api/live?vin=" + encodeURIComponent(card.dataset.vin), 8000);
      const nw = L.now;
      if (!nw) { txt.textContent = "no live data yet"; dot.className = "cl-dot"; bat.hidden = true; continue; }
      const lvl = nw.battery_level ?? nw.soc;
      const fresh = nw.age_sec != null && nw.age_sec < 120;
      const state = L.driving ? "driving" : fresh ? "parked, awake" : "asleep";
      txt.textContent = [state, lvl != null ? `${fmt(lvl, 1)}%` : "", nw.range_km != null ? `${fmt(nw.range_km)} km` : ""]
        .filter(Boolean).join(" · ");
      dot.className = "cl-dot" + (L.driving ? " drive" : fresh ? " on" : "");
      if (lvl != null) { bat.hidden = false; bat.firstElementChild.style.width = Math.max(0, Math.min(100, lvl)) + "%"; }
    } catch (_) { txt.textContent = ""; }
  }
  homeLiveTimer = setTimeout(homeLive, 4000);
}

document.getElementById("btn-home")?.addEventListener("click", showHome);

// Unlink: disconnect the current Tesla so a different account can be linked
// (the logged history is kept). Returns to the home page afterwards.
document.getElementById("btn-unlink")?.addEventListener("click", async () => {
  if (!confirm(
    "Disconnect the current Tesla account?\n\nYour logged drives and charges are " +
    "kept. You can then sign in with a different Tesla account.")) return;
  try {
    const r = await fetch("/api/unlink", { method: "POST" });
    if (!r.ok) throw new Error(await r.text());
  } catch (e) { alert("Unlink failed: " + e.message); return; }
  renderHome();
});

// Compare Cars: every real (linked) car's driving/cost/battery figures for
// the same window, side by side — button only shows with >1 real car (see
// renderHome). Rows = metrics, columns = cars, so scanning across a row
// compares the same thing rather than reading one car's whole column first.
const COMPARE_ROWS = [
  { label: "Distance", key: "distance_km", fmt: (v) => v != null ? `${fmt(v)} km` : "—" },
  { label: "Drives", key: "drives", fmt: (v) => v != null ? fmt(v) : "—" },
  { label: "Avg Efficiency", key: "avg_wh_per_km", fmt: (v) => v != null ? `${fmt(v)} Wh/km` : "—" },
  { label: "Driving Cost", key: "driving_cost",
    fmt: (v, cur) => v != null ? `${cur} ${fmt(v, 2)}` : "—" },
  { label: "Cost / km", key: "cost_per_km",
    fmt: (v, cur) => v != null ? `${cur} ${fmt(v, 3)}` : "—" },
  { label: "Energy Charged", key: "energy_charged_kwh", fmt: (v) => v != null ? `${fmt(v)} kWh` : "—" },
  { label: "Charging Cost", key: "charging_cost",
    fmt: (v, cur) => v != null ? `${cur} ${fmt(v, 2)}` : "—" },
  { label: "Battery Health", key: "health_pct", fmt: (v) => v != null ? `${fmt(v, 1)}%` : "—" },
  { label: "vs Fleet Degradation", key: "vs_fleet_pct",
    fmt: (v) => v != null ? `${v > 0 ? "+" : ""}${fmt(v, 1)}pp` : "—" },
];

async function renderCompareTable() {
  const table = document.getElementById("compare-table");
  const days = document.getElementById("compare-range").value;
  table.innerHTML = "<tr><td>Loading…</td></tr>";
  let data;
  try {
    data = await (await fetch(`/api/compare?days=${days}`)).json();
  } catch (e) {
    table.innerHTML = "<tr><td>Couldn't load — try again.</td></tr>";
    return;
  }
  const cars = data.vehicles || [];
  if (!cars.length) {
    table.innerHTML = "<tr><td>No linked cars to compare.</td></tr>";
    return;
  }
  const head = `<tr><th></th>${cars.map((c) => `<th>${h(c.name || c.model || "Car")}</th>`).join("")}</tr>`;
  const body = COMPARE_ROWS.map((row) =>
    `<tr><th>${row.label}</th>${cars.map((c) => `<td>${row.fmt(c[row.key], data.currency)}</td>`).join("")}</tr>`
  ).join("");
  table.innerHTML = head + body;
}

document.getElementById("btn-compare")?.addEventListener("click", () => {
  openModal("compare-modal");
  renderCompareTable();
});
document.getElementById("compare-range")?.addEventListener("change", renderCompareTable);

// "Your charges imply X kWh" — the charge-derived cross-check on the capacity
// constant (see battery.implied_capacity). Null when there aren't enough
// qualifying charges yet; a charge has to add ~15%+ SoC to say anything, so a
// new car can go a while without a single sample.
function capacityCheckLine(v) {
  const c = v.capacity_check;
  if (!c || !c.available || !v.usable_capacity_kwh) return null;
  const diff = c.median_kwh - v.usable_capacity_kwh;
  const pct = (diff / v.usable_capacity_kwh) * 100;
  // "Disagrees" only when the gap is bigger than the samples' own scatter —
  // a median sitting inside the spread is consistent with the figure in use,
  // however different the midpoint looks.
  const meaningful = Math.abs(diff) > Math.max(c.spread_kwh / 2, 1.0);
  const detail = `<span class="muted">(median of ${c.count} charge${
    c.count === 1 ? "" : "s"}, ${fmt(c.min_kwh, 1)}–${fmt(c.max_kwh, 1)})</span>`;
  return `Charges imply: <strong${meaningful ? ' class="warn"' : ""}>${
    fmt(c.median_kwh, 1)} kWh</strong> ${
    meaningful ? `<span class="warn">${pct > 0 ? "+" : ""}${fmt(pct, 1)}%</span> ` : ""}${detail}`;
}

// Full car-info panel (opened by the "!" after the VIN in the header).
function fillCarInfo(v) {
  const el = document.getElementById("car-info");
  if (!el || !v) return;
  const realVin = v.vin && !/^(DEMO|IMPORT|LINKED)/.test(v.vin) ? v.vin : null;
  const badge = ((v.trim || "").match(/\b(P?\d+D?)\b/) || [])[1];
  const wheel = (v.trim || "").split(/\s+/).find((t) =>
    /^(nova|photon|pinwheel|gemini|induction|crossflow|uberturbine|apollo|turbine|helix|arachnid|cyberstream|stiletto)/i.test(t));
  // Colour = trim tokens that aren't the badge or the wheel.
  const colour = (v.trim || "").split(/\s+/)
    .filter((t) => t && !/^P?\d+D?$/i.test(t) && !/(1[89]|2[012])/.test(t))
    .join(" ");
  const rows = [
    realVin ? `VIN: <strong>${realVin}</strong>` : null,
    [v.year, v.model, badge].filter(Boolean).length
      ? `Model: <strong>${[v.year, v.model, badge].filter(Boolean).join(" ")}</strong>` : null,
    colour ? `Colour: <strong>${colour}</strong>` : null,
    wheel ? `Wheels: <strong>${prettyWheel(wheel)}</strong>` : null,
    v.plant ? `Built at: <strong>Giga ${v.plant}</strong>` : null,
    // The pack size used to turn range/SoC deltas into kWh — every drive's
    // kWh scales with it, so show it (and its source) to make a wrong value
    // obvious. "measured" = learned from your charges, "variant spec" = from
    // the car's badge, "override" = set in config.
    v.usable_capacity_kwh
      ? `Usable capacity: <strong>${fmt(v.usable_capacity_kwh, 1)} kWh</strong>` +
        (v.capacity_source ? ` <span class="muted">(${v.capacity_source})</span>` : "") : null,
    // The independent cross-check, right under the figure it questions.
    // Only flagged when the two actually disagree by more than the samples'
    // own scatter can explain — a difference inside the spread is noise, and
    // saying so every time would train the eye to ignore the line that
    // matters. Capacity scales every kWh and Wh/km at once, so when it IS
    // out, everything reads off by the same quiet few percent.
    capacityCheckLine(v),
    v.tou_enabled ? `Tariff: <strong>time-of-use</strong> <span class="muted">(peak/off-peak)</span>` : null,
  ].filter(Boolean);
  el.innerHTML = rows.map((r) => `<div>${r}</div>`).join("")
    || "<div>No linked car yet.</div>";
}

// Close the car-info panel when tapping elsewhere.
document.addEventListener("click", (e) => {
  const el = document.getElementById("car-info");
  if (el && !el.classList.contains("hidden") &&
      !el.contains(e.target) && !e.target.classList.contains("info-btn")) {
    el.classList.add("hidden");
  }
});

// Wire every ".info-btn[data-info]" inside a container to toggle its popover.
function wireInfoButtons(root) {
  root.querySelectorAll(".info-btn[data-info]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const pop = document.getElementById(btn.dataset.info);
      if (pop) pop.classList.toggle("hidden");
    });
  });
}

// Tap a trip's tag chip to cycle untagged -> work -> personal -> untagged,
// persisting each step immediately.
const TAG_CYCLE = ["", "work", "personal"];
function wireTagChips(root) {
  root.querySelectorAll(".trip-tag[data-trip-id]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const id = +btn.dataset.tripId;
      const next = TAG_CYCLE[(TAG_CYCLE.indexOf(btn.dataset.tag) + 1) % TAG_CYCLE.length];
      btn.disabled = true;
      try {
        const resp = await fetch("/api/data/tag-drive", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id, tag: next }),
        });
        if (resp.ok && lastData) {
          const trip = (lastData.driving.recent_trips || []).find((t) => t.id === id);
          if (trip) trip.tag = next;
          renderLists(lastData);   // full re-render: chip label + by-tag summary
          return;
        }
      } catch (err) { /* leave the chip as-is on failure */ }
      btn.disabled = false;
    });
  });
}

// "+ cost" (blank) or ✎ (manual override already set) on a Recent Trips row
// prompts for a value and persists it as that trip's cost_override — for a
// trip the charge-layer history can't price (see
// driving_analysis.layered_trip_costs). Blank input clears an existing
// override back to automatic.
function wireTripCostButtons(root) {
  root.querySelectorAll(".trip-cost-edit[data-trip-id]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const id = +btn.dataset.tripId;
      const current = btn.dataset.cost || "";
      const raw = window.prompt(
        current
          ? `Correct this trip's cost (${lastData.currency}), or clear it to price automatically again:`
          : `No charge history covers this trip — enter its cost (${lastData.currency}):`,
        current
      );
      if (raw === null) return;   // cancelled
      const trimmed = raw.trim();
      let cost = null;
      if (trimmed !== "") {
        cost = parseFloat(trimmed);
        if (!Number.isFinite(cost) || cost < 0) {
          alert("Enter a valid non-negative number, or leave it blank to clear.");
          return;
        }
      }
      btn.disabled = true;
      try {
        const resp = await fetch("/api/data/set-drive-cost", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id, cost }),
        });
        if (resp.ok) { load(); return; }  // full refresh: layered pricing may shift other trips too
      } catch (err) { /* leave the button as-is on failure */ }
      btn.disabled = false;
    });
  });
}

// ✎ on a Recent Trips row opens the "Fix trip time" modal, pre-filled from
// that trip's own currently-logged start/end.
function wireTripEditButtons(root) {
  root.querySelectorAll(".trip-edit[data-trip-id]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openEditDriveModal(+btn.dataset.tripId, btn.dataset.start, btn.dataset.end, btn.dataset.route);
    });
  });
}

// ---- Trip deep dive -------------------------------------------------------
// One trip: its own figures, then from the Live stream's samples (kept since
// 16 Dec 2026) the time moving, waiting and parked, the averages of each, and
// a chart per measure over the drive (one axis each, a shared time axis).
// Trips from before that show their speed bands instead.
// Energy bars (validated together on the dark panel; regen always sits
// below zero, so position tells it from waiting too) and one line per row.
const DIVE_C = { moving: "#3b82f6", waiting: "#d97706", regen: "#16a34a", parked: "#4b5563",
  speed: "#93c5fd", whkm: "#a78bfa", soc: "#2dd4bf", climate: "#64748b" };
// Each dataset's nearest point by time, so one hover reads every row at
// that minute (the rows have samples and bins at different times).
if (window.Chart && !Chart.Interaction.modes.diveX) {
  Chart.Interaction.modes.diveX = (chart, e) => {
    const pos = Chart.helpers.getRelativePosition(e, chart), items = [];
    chart.data.datasets.forEach((ds, di) => {
      const meta = chart.getDatasetMeta(di);
      if (meta.hidden) return;
      let best = null, bd = Infinity;
      meta.data.forEach((el, i) => { const d = Math.abs(el.x - pos.x); if (d < bd) { bd = d; best = { element: el, datasetIndex: di, index: i }; } });
      if (best && bd < 30) items.push(best);
    });
    return items;
  };
}
const diveCrosshair = { id: "diveCrosshair", afterDatasetsDraw(chart) {
  const a = chart.tooltip && chart.tooltip.getActiveElements && chart.tooltip.getActiveElements();
  if (!a || !a.length) return;
  const x = a[0].element.x, { top, bottom } = chart.chartArea, ctx = chart.ctx;
  ctx.save(); ctx.strokeStyle = "rgba(230,233,239,.35)"; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, bottom); ctx.stroke(); ctx.restore();
} };
document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest("[data-trip-dive]");
  if (!b) return;
  e.stopPropagation();
  tripDiveOpen(+b.dataset.tripDive);
});
// The drive stretch by stretch: a table that adds up to the trip, with the
// hungriest and the easiest stretch named above it.
function diveRows(tb, cur, fold) {
  const R = (tb && tb.rows) || [];
  if (!R.length) return "";
  const n = (x, d = 0) => (x == null ? "–" : fmt(x, d, d > 0));
  const at = (r) => `${fmt(r.from)}–${fmt(r.to)}`;
  const money = tb.cost != null;
  const far = R.filter((r) => r.whkm != null && r.km >= tb.width_min / 6);   // 10 km/h or more
  const by = far.slice().sort((a, b) => a.whkm - b.whkm), lo = by[0], hi = by[by.length - 1];
  const say = (r) => `<b>${at(r)} min</b>, ${fmt(r.whkm)} Wh/km at ${fmt(r.kmh)} km/h`;
  const line = (r) => `<tr${r === hi && far.length > 2 ? ' class="hi"' : r === lo && far.length > 2 ? ' class="lo"' : ""}><td>${at(r)}</td><td>${n(r.km, 1)}</td><td>${n(r.kmh)}</td>
    <td>${r.est ? "~" : ""}${n(r.wh)}</td><td>${n(r.whkm)}</td><td>${n(r.kw, 1)}</td>${money ? `<td>${n(r.cost, 2)}</td>` : ""}</tr>`;
  const h1 = tb.min / 60;
  return fold("rows", `Every ${fmt(tb.width_min)} min`, `${fmt(R.length)} rows · km, Wh, Wh/km${money ? ", " + h(cur) : ""}`, `
    ${far.length > 2 ? `<p class="modal-hint">Most per km: ${say(hi)}.<br>Least per km: ${say(lo)}.</p>` : ""}
    <div class="dive-table-wrap"><table class="dive-table dive-rows"><thead><tr><th>Min</th><th>km</th><th>km/h</th><th>Wh</th><th>Wh/km</th><th>kW</th>${money ? `<th>${h(cur)}</th>` : ""}</tr></thead>
    <tbody>${R.map(line).join("")}</tbody>
    <tfoot><tr><td>Total</td><td>${n(tb.km, 1)}</td><td>${n(tb.km / h1)}</td><td>${n(tb.wh)}</td><td>${n(tb.km >= 0.1 ? tb.wh / tb.km : null)}</td><td>${n(tb.wh / 1000 / h1, 1)}</td>${money ? `<td>${n(tb.cost, 2)}</td>` : ""}</tr></tfoot></table></div>
    <p class="modal-hint">km/h and kW are averages over the stretch. Wh is after regen, so a downhill or braking stretch can be below 0.${R.some((r) => r.est) ? " ~ partly estimated: the car sent no power reading for some of it." : ""}</p>`);
}
let diveAsk = 0;
async function tripDiveOpen(id) {
  const body = document.getElementById("trip-dive-body");
  if (!body) return;
  const ask = ++diveAsk;   // a slower answer for a trip opened before this one is dropped
  ["dive-mix", "dive-bkm", "dive-bwh"].forEach(destroy);
  body.innerHTML = '<p class="modal-sub">Loading…</p>';
  openModal("trip-dive-modal");
  let j;
  try {
    const r = await fetch(`/api/trip-trace?drive_id=${id}`, { credentials: "same-origin" });
    if (!r.ok) throw new Error(r.status);
    j = await r.json();
    if (ask !== diveAsk) return;
  } catch (err) {
    if (ask !== diveAsk) return;
    body.innerHTML = `<p class="modal-sub">Could not load this trip (${h(String(err.message || err))}).</p>`;
    return;
  }
  const t = j.trip, tr = j.trace, sm = tr && tr.summary;
  const tile = (label, val, unit, sub) => `<div class="dive-tile"><span>${label}</span><b>${val}${unit ? `<small> ${unit}</small>` : ""}</b>${sub ? `<em>${sub}</em>` : ""}</div>`;
  const v = (x, d = 0) => (x == null ? "–" : fmt(x, d));
  const when = t.start_time ? new Date(t.start_time).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
  const socUsed = t.soc_start != null && t.soc_end != null ? t.soc_start - t.soc_end : null;
  // Against the owner's usual on this route (the middle of the other trips
  // there and that way): in words and a figure, never by colour alone.
  const us = j.usual;
  const vs = (now, was, d, word) => {
    if (!us || now == null || !was) return "";
    const p = 100 * (now - was) / was;
    return `usual ${fmt(was, d)} · ${Math.abs(p) < 3 ? "about the same" : `<i class="${p < 0 ? "good" : "bad"}">${fmt(Math.abs(p))}% ${word[p < 0 ? 0 : 1]}</i>`}`;
  };
  const less = ["less", "more"];
  const cur = t.currency || "RM";
  const m = (x, d = 2) => (x == null ? "–" : fmt(x, d, true));
  const mon = tr && tr.money;
  // Folded sections: open or shut as this phone left them.
  const fold = (key, title, sum, inner) => `<details class="dive-fold" data-dive-fold="${key}"${glPref("dive_" + key, "0") === "1" ? " open" : ""}>
    <summary><b>${title}</b><span>${sum}</span></summary>${inner}</details>`;
  let html = `<h2>📈 Trip #${t.id}</h2>
    <p class="modal-sub">${h(when)}${t.route ? " · " + h(t.route) : ""}${us ? `<br>Usual: the middle of your ${fmt(us.trips)} other trips on this route` : ""}</p>
    <div class="dive-tiles">
      ${tile("Efficiency", v(t.wh_per_km, 1), "Wh/km", vs(t.wh_per_km, us && us.wh_per_km, 0, less) || "all energy ÷ km")}
      ${tile("Energy", v(t.energy_kwh, 2), "kWh", socUsed != null ? `${fmt(socUsed, 1)}% of battery · ${fmt(t.soc_start, 1)} → ${fmt(t.soc_end, 1)}%` : "")}
      ${tile("Time", v(t.duration_min), "min", vs(t.duration_min, us && us.duration_min, 0, ["quicker", "longer"]))}
      ${t.cost != null ? tile("Cost", `${cur} ${m(t.cost)}`, "", vs(t.cost, us && us.cost, 2, less)) : ""}
      ${tile("Distance", v(t.distance_km, 1), "km", t.out_temp != null ? `${fmt(t.out_temp)}°C outside` : "")}
      ${tile("Speed", v(t.avg_kmh), "km/h avg", `top ${v(t.max_kmh)}${sm && sm.avg_moving_kmh != null ? ` · ${fmt(sm.avg_moving_kmh)} while moving` : ""}`)}
    </div>`;
  const moneyFold = t.cost == null ? "" : fold("money", "Money", `${cur} ${m(t.cost_per_km, 3)}/km`, `<div class="dive-tiles">
      ${tile("Price", `${cur} ${m(t.rate_kwh, 3)}`, "/kWh")}
      ${tile("Per km", `${cur} ${m(t.cost_per_km, 3)}`, "", t.cost_per_km != null ? `${cur} ${m(t.cost_per_km * 100)} per 100 km` : "")}
      ${mon ? tile("Driving", `${cur} ${m(mon.moving)}`, "", "energy while moving, after regen") : ""}
      ${mon ? tile("Waiting", `${cur} ${m(mon.waiting)}`, "", mon.waiting_per_hour != null ? `climate and standby · ${cur} ${m(mon.waiting_per_hour)}/h standing` : "climate and standby") : ""}
      ${mon ? tile("Regen saved", `${cur} ${m(mon.regen_saved)}`, "", "energy braking put back") : ""}
      ${mon && mon.per_hour != null ? tile("Per hour", `${cur} ${m(mon.per_hour)}`, "", "this trip's cost over its time") : ""}
    </div>`);
  if (sm) {
    const tot = (sm.moving_min || 0) + (sm.waiting_min || 0) + (sm.parked_min || 0);
    const seg = (k, m, label) => (m > 0 && tot > 0
      ? `<span class="dive-seg" style="flex:${m};background:${DIVE_C[k]}" title="${label}: ${fmt(m, 1)} min">${m / tot >= 0.14 ? `${fmt(m, 1)} min` : ""}</span>` : "");
    const lab = (k, m, label) => (m > 0 ? `<span><i style="background:${DIVE_C[k]}"></i>${label} <b>${fmt(m, 1)} min</b> · ${fmt(100 * m / tot)}%</span>` : "");
    html += `
      <h3 class="dive-h">The drive, minute by minute <small>tap or slide across to read every row at that moment</small></h3>
      <div class="dive-legend">
        <span><i style="background:${DIVE_C.moving}"></i>Energy moving</span>
        <span><i style="background:${DIVE_C.waiting}"></i>Energy waiting</span>
        <span><i style="background:${DIVE_C.regen}"></i>Regen (below 0)</span>
        <span><i class="ln" style="background:${DIVE_C.speed}"></i>Speed</span>
        <span><i class="ln" style="background:${DIVE_C.whkm}"></i>Wh/km so far</span>
        <span><i class="ln" style="background:${DIVE_C.soc}"></i>Battery</span>
        <span><i style="background:${DIVE_C.climate}"></i>Climate on</span>
        ${sm.kwh_estimated > 0.0005 ? `<span><i class="est"></i>Striped: estimated (no power reading)</span>` : ""}
      </div>
      <div class="dive-chart mix"><canvas id="dive-mix"></canvas></div>
      <p class="modal-hint">From ${fmt(tr.points)} readings the car streamed (one every few seconds)${sm.power_cover_pct != null ? `; power measured for ${fmt(Math.min(sm.power_cover_pct, 100))}% of the drive` : ""}${sm.gap_min > 0.5 ? `; ${fmt(sm.gap_min, 1)} min with no signal` : ""}.${tr.unseen_km ? ` The first or last ${fmt(tr.unseen_km, 1)} km had no signal and is filled in from the trip's own odometer.` : ""}${sm.kwh_estimated > 0.0005 ? ` Where the car sent no power reading, its energy (${fmt(sm.kwh_estimated * 1000)} Wh, striped) is estimated from this drive's own power moving and standing.` : ""}${tr.calibration && Math.abs(tr.calibration - 1) >= 0.03 ? ` The readings, taken every few seconds, came to ${fmt(100 / tr.calibration)}% of the trip's own energy (power swings between them), so the chart is scaled to the trip's: the Wh/km line ends on the trip's figure.` : ""}${tr.uncalibrated ? " The readings came to less than half or more than double the trip's energy, so the chart is left as read and does not add up to the trip." : ""} The trip's own figures above come from the trip.</p>
      ${diveRows(tr.table, cur, fold)}
      ${moneyFold}
      ${fold("moving", "Moving and waiting", `${fmt(sm.moving_min)} min moving · ${fmt(sm.waiting_min)} waiting · ${fmt(sm.stops)} stop${sm.stops === 1 ? "" : "s"}`, `
      <div class="dive-split">${seg("moving", sm.moving_min, "Moving")}${seg("waiting", sm.waiting_min, "Waiting in gear")}${seg("parked", sm.parked_min, "In P")}</div>
      <div class="dive-legend">${lab("moving", sm.moving_min, "Moving")}${lab("waiting", sm.waiting_min, "Waiting in gear")}${lab("parked", sm.parked_min, "In P")}</div>
      <div class="dive-tiles">
        ${tile("Avg moving speed", v(sm.avg_moving_kmh), "km/h", "km ÷ time moving only, waits left out")}
        ${tile("Stops", v(sm.stops), "", "came to rest, 3 s or more")}
        ${tile("Wh/km moving", v(sm.whkm_moving), "Wh/km", "energy while moving ÷ km, energy spent waiting left out")}
        ${tile("Power moving", v(sm.avg_kw_moving, 1), "kW avg")}
        ${tile("Power waiting", v(sm.avg_kw_waiting, 1), "kW avg", "climate and the car's own draw")}
        ${tile("Energy waiting", v(sm.kwh_waiting, 2), "kWh", sm.kwh_power ? `${fmt(100 * (sm.kwh_waiting || 0) / sm.kwh_power)}% of the drive's` : "")}
        ${tile("Regen", v(sm.kwh_regen, 2), "kWh", "put back by braking")}
        ${tile("Climate on", v(sm.climate_on_pct), "%", sm.climate_on_min != null ? `${fmt(sm.climate_on_min)} min` : "")}
      </div>
`)}
      ${(tr.stats || []).length ? fold("stats", "Min · average · max", "every measure", `
      <div class="dive-table-wrap"><table class="dive-table"><thead><tr><th></th><th>Min</th><th>Avg</th><th>Max</th></tr></thead><tbody>
        ${tr.stats.map((r) => `<tr><td>${h(r.name)} <small>${h(r.unit)}</small>${r.note ? `<em>${h(r.note)}</em>` : ""}</td>
          <td>${v(r.min, r.unit === "kW" || r.unit === "%" || r.unit === "°C" ? 1 : 0)}</td>
          <td>${r.name === "Battery" && sm.soc_start != null ? `${fmt(sm.soc_start, 1)} → ${fmt(sm.soc_end, 1)}` : v(r.avg, r.unit === "kW" || r.unit === "%" || r.unit === "°C" ? 1 : 0)}</td>
          <td>${v(r.max, r.unit === "kW" || r.unit === "%" || r.unit === "°C" ? 1 : 0)}</td></tr>`).join("")}
      </tbody></table></div>`) : ""}`;
  } else if (j.bands && j.bands.length) {
    html += `<h3 class="dive-h">Distance by speed <small>km</small></h3><div class="dive-chart"><canvas id="dive-bkm"></canvas></div>
      <h3 class="dive-h">Efficiency by speed <small>Wh/km</small></h3><div class="dive-chart"><canvas id="dive-bwh"></canvas></div>
      <p class="modal-hint">This trip was driven before second-by-second recording began, so it shows where its kilometres and energy went by speed. Trips from now on get the full charts.</p>`;
  } else {
    html += `<p class="modal-hint">No detailed record for this trip: it was driven before recording began, or the car's stream was not reaching the app. Trips from now on get speed, power, efficiency and battery charts here.</p>`;
  }
  if (!sm) html += moneyFold;
  body.innerHTML = html;
  body.querySelectorAll("[data-dive-fold]").forEach((d) => d.addEventListener("toggle", () => glSave("dive_" + d.dataset.diveFold, d.open ? "1" : "0")));
  const base = (yTitle) => ({
    animation: false, maintainAspectRatio: false, responsive: true,
    interaction: { mode: "index", intersect: false },
    plugins: { legend: { display: false }, tooltip: { callbacks: { title: (it) => it.length ? `${fmt(it[0].parsed.x, 1)} min` : "" } } },
    scales: { x: { type: "linear", min: 0, max: tr ? tr.series.t[tr.series.t.length - 1] : undefined, grid: { display: false }, ticks: { maxTicksLimit: 7, callback: (x) => `${fmt(x)}m` } },
      y: { grid: { color: GRID }, ticks: { maxTicksLimit: 4 }, title: { display: false, text: yTitle } } },
  });
  const line = (id, key, color, unit, extra) => {
    const s = tr.series, pts = s.t.map((x, i) => ({ x, y: s[key][i] })).filter((p) => p.y != null);
    if (!pts.length) { const c = document.getElementById(id); if (c) c.parentElement.innerHTML = '<p class="modal-hint">Not reported on this trip.</p>'; return; }
    const cfg = base(unit);
    cfg.plugins.tooltip.callbacks.label = (c) => ` ${fmt(c.parsed.y, key === "soc" ? 0 : 1)} ${unit}`;
    Object.assign(cfg.scales.y, extra || {});
    makeChart(id, { type: "line", data: { datasets: [{ data: pts, borderColor: color, borderWidth: 2, pointRadius: 0, pointHitRadius: 8,
      tension: 0.25, fill: key === "speed" ? "origin" : key === "kw" ? { target: { value: 0 } } : false,
      backgroundColor: alpha(color, 0.16), spanGaps: false }] }, options: cfg });
  };
  if (sm) {
    // One chart, one time axis, a row per measure (each row its own scale,
    // never two scales over one row): speed, energy per bin (moving and
    // waiting stacked up, regen down), running Wh/km, battery, climate.
    const sr = tr.series, bn = tr.bins || {}, last = sr.t[sr.t.length - 1],
      end = Math.max(last, (bn.t || []).length * (bn.width_min || 1));   // the last bar whole
    const pts = (k) => sr.t.map((x, i) => ({ x, y: sr[k][i] })).filter((p) => p.y != null);
    const bins = (k, f = 1000) => (bn.t || []).map((x, i) => ({ x, y: bn[k][i] == null ? null : bn[k][i] * f }));
    const lineDs = (label, data, color, axis, unit, fill) => ({ type: "line", label, data, yAxisID: axis, borderColor: color,
      backgroundColor: alpha(color, 0.14), borderWidth: 2, pointRadius: 0, pointHitRadius: 6, tension: 0.25, fill: fill ? "origin" : false, _unit: unit, order: 1 });
    // Bars as wide as their bin, less a 2 px gap (on a time axis Chart.js
    // would size them from the line samples' spacing instead).
    const plotW = Math.max(120, (document.getElementById("dive-mix").parentElement.clientWidth || 320) - 70);
    const barW = Math.max(2, Math.floor(plotW / Math.max(1, (bn.t || []).length)) - 2);
    const barDs = (label, data, color, axis, unit) => ({ type: "bar", label, data, yAxisID: axis, backgroundColor: color,
      // grouped false: else the energy and climate stacks stand side by side,
      // each half a bar off its own minute.
      grouped: false, borderRadius: 3, borderSkipped: false, barThickness: barW, stack: axis, _unit: unit, order: 2 });
    // The part of a bar the car sent no power for (estimated so the drive
    // adds up to the trip's energy) is striped, the measured part solid.
    const stripe = (color) => {
      const c = document.createElement("canvas"); c.width = c.height = 8;
      const g = c.getContext("2d");
      g.fillStyle = alpha(color, 0.28); g.fillRect(0, 0, 8, 8);
      g.strokeStyle = color; g.lineWidth = 2;
      g.beginPath(); g.moveTo(-2, 10); g.lineTo(10, -2); g.moveTo(-2, 2); g.lineTo(2, -2); g.moveTo(6, 10); g.lineTo(10, 6); g.stroke();
      return g.createPattern(c, "repeat");
    };
    const less = (k, e) => (bn.t || []).map((x, i) => ({ x, y: ((bn[k][i] || 0) - ((bn[e] && bn[e][i]) || 0)) * 1000 }));
    const hasEst = (bn.est_moving || []).some((x) => x > 0.0005) || (bn.est_waiting || []).some((x) => x > 0.0005);
    const datasets = [
      lineDs("Speed", pts("speed"), DIVE_C.speed, "ySpeed", "km/h", true),
      barDs("Energy moving", less("moving", "est_moving"), DIVE_C.moving, "yE", "Wh"),
      ...(hasEst ? [Object.assign(barDs("Moving, estimated", bins("est_moving"), stripe(DIVE_C.moving), "yE", "Wh"), { _est: true })] : []),
      barDs("Energy waiting", less("waiting", "est_waiting"), DIVE_C.waiting, "yE", "Wh"),
      ...(hasEst ? [Object.assign(barDs("Waiting, estimated", bins("est_waiting"), stripe(DIVE_C.waiting), "yE", "Wh"), { _est: true })] : []),
      barDs("Regen", bins("regen"), DIVE_C.regen, "yE", "Wh"),
      lineDs("Wh/km so far", pts("whkm"), DIVE_C.whkm, "yW", "Wh/km"),
      lineDs("Battery", pts("soc"), DIVE_C.soc, "yS", "%"),
      barDs("Climate on", bins("climate", 100), DIVE_C.climate, "yC", "% of the time"),
    ];
    // Row names are written inside each row (diveRowNames), not as rotated
    // axis titles, which crowded the narrow left edge on a phone.
    const kfmt = (v) => (Math.abs(v) >= 1000 ? `${fmt(v / 1000, 1)}k` : fmt(v));
    const minRegen = Math.min(0, ...((bn.regen || []).map((x) => (x || 0) * 1000)));
    const row = (title, weight, extra) => Object.assign({ type: "linear", position: "left", stack: "dive", stackWeight: weight, offset: true, grace: "28%",
      grid: { color: GRID }, border: { display: false }, ticks: { maxTicksLimit: 3, font: { size: 10 }, callback: kfmt },
      _rowName: title }, extra || {});
    const diveRowNames = { id: "diveRowNames", afterDraw(chart) {
      const ctx = chart.ctx;
      ctx.save(); ctx.font = "600 10px " + Chart.defaults.font.family; ctx.fillStyle = TICK; ctx.textBaseline = "top";
      Object.values(chart.scales).forEach((sc) => { if (sc.options._rowName) ctx.fillText(sc.options._rowName, chart.chartArea.left + 4, sc.top + 2); });
      ctx.restore();
    } };
    // Small value labels, selectively: the top speed and the end of each
    // line, and the bars' values (all of them when there are few, else the
    // three biggest and the biggest regen).
    const diveLabels = { id: "diveLabels", afterDatasetsDraw(chart) {
      // Small value labels along each line and across the bars, placed by
      // on-screen distance so none run into another: the important ones
      // first (top speed, each line's ends, the biggest bars), then more in
      // between wherever there is room.
      const ctx = chart.ctx, A = chart.chartArea;
      ctx.save(); ctx.font = "600 9px " + Chart.defaults.font.family; ctx.textAlign = "center";
      const placed = {};
      const fits = (row, x, w) => (placed[row] || []).every(([px, pw]) => Math.abs(px - x) >= (pw + w) / 2 + 4);
      const put = (row, el, txt, dy, color, force) => {
        if (!el || txt == null || el.x == null) return false;
        const x = Math.min(Math.max(el.x, A.left + 12), A.right - 12), w = ctx.measureText(txt).width;
        if (!force && !fits(row, x, w)) return false;
        (placed[row] = placed[row] || []).push([x, w]);
        ctx.fillStyle = color || "#cbd5e1"; ctx.fillText(txt, x, el.y + dy);
        return true;
      };
      chart.data.datasets.forEach((ds, di) => {
        const meta = chart.getDatasetMeta(di), d = ds.data;
        if (!meta || meta.hidden || !d.length) return;
        const row = ds.yAxisID;
        if (ds.type === "line") {
          const ys = d.map((p) => p.y), dec = ds.label === "Battery" ? 1 : 0, last = d.length - 1;
          const lab = (i) => fmt(ys[i], dec);
          if (ds.label === "Speed") {
            const i = ys.indexOf(Math.max(...ys));
            put(row, meta.data[i], `max ${lab(i)}`, -5, "#e6e9ef", true);
            // Then each stretch's peak: the highest point every ~50 px.
            const step = Math.max(1, Math.round(d.length * 50 / Math.max(A.right - A.left, 1)));
            for (let a = 0; a < d.length; a += step) {
              let k = a;
              for (let j = a; j < Math.min(a + step, d.length); j++) if (ys[j] > ys[k]) k = j;
              if (ys[k] > 3) put(row, meta.data[k], lab(k), -5);
            }
            // And the dips under the line: each stretch's slowest point when
            // it is well below its peak (a slow-down, or 0 at a stop).
            for (let a = 0; a < d.length; a += step) {
              let lo = a, hi = a;
              for (let j = a; j < Math.min(a + step, d.length); j++) { if (ys[j] < ys[lo]) lo = j; if (ys[j] > ys[hi]) hi = j; }
              if (ys[hi] - ys[lo] >= 15 && lo > 0 && lo < last) put(row + "-", meta.data[lo], lab(lo), 11, "#94a3b8");
            }
          } else {
            put(row, meta.data[last], lab(last), -6, "#e6e9ef", true);
            if (ds.label === "Battery") put(row, meta.data[0], lab(0), -6, "#e6e9ef", true);
            // In between: a value about every 55 px along the line.
            const step = Math.max(1, Math.round(d.length * 55 / Math.max(A.right - A.left, 1)));
            for (let i = step; i < last - step / 2; i += step) put(row, meta.data[i], lab(i), -6);
          }
          return;
        }
        if (ds.label === "Regen") {
          const vals = d.map((p) => p.y || 0);
          vals.map((x, i) => [x, i]).filter(([x]) => x < -1).sort((a, b) => a[0] - b[0])
            .forEach(([x, i]) => put("yE-", { x: meta.data[i].x, y: meta.data[i].y }, fmt(x), 11, "#86efac"));
          return;
        }
        if (ds.label === "Climate on") {
          // Only where it changes: the first bar, and each bar unlike the one before.
          d.forEach((p, i) => {
            if (p.y == null) return;
            if (i === 0 || d[i - 1].y == null || Math.abs(p.y - d[i - 1].y) >= 10) put(row, meta.data[i], `${fmt(p.y)}%`, -3);
          });
          return;
        }
        if (ds.label !== "Energy moving") return;   // one label per stack: its total, on top
        const tot = d.map((p, i) => chart.data.datasets.filter((x) => x.yAxisID === "yE" && x.label !== "Regen")
          .reduce((a, x) => a + ((x.data[i] && x.data[i].y) || 0), 0));
        const topY = (i) => Math.min(...chart.data.datasets.map((x, k) => (x.yAxisID === "yE" && x.label !== "Regen"
          ? (chart.getDatasetMeta(k).data[i] || {}).y : Infinity)).filter((y) => y != null));
        tot.map((x, i) => [x, i]).filter(([x]) => x >= 1).sort((a, b) => b[0] - a[0])
          .forEach(([x, i], n) => put(row, { x: meta.data[i].x, y: topY(i) }, fmt(x), -3, n < 1 ? "#e6e9ef" : "#cbd5e1", n < 1));
      });
      ctx.restore();
    } };
    makeChart("dive-mix", { data: { datasets }, plugins: [diveCrosshair, diveRowNames, diveLabels], options: {
      animation: false, maintainAspectRatio: false, responsive: true,
      interaction: { mode: "diveX", intersect: false },
      plugins: { legend: { display: false }, tooltip: { mode: "diveX", callbacks: {
        title: (it) => (it.length ? `${fmt(it[0].parsed.x, 1)} min` : ""),
        label: (c) => (c.parsed.y == null ? null : ` ${c.dataset.label}: ${fmt(c.parsed.y, c.dataset._unit === "Wh/km" || c.dataset._unit === "km/h" ? 0 : c.dataset._unit === "%" ? 1 : 0)} ${c.dataset._unit}`),
      } } },
      scales: {
        x: { type: "linear", min: 0, max: end, stacked: true, grid: { display: false }, ticks: { maxTicksLimit: 7, precision: 0, includeBounds: false, callback: (x) => `${fmt(x)}m` } },
        // Listed bottom row first.
        yC: row("Climate on, % of each bar's time", 1.3, { min: 0, max: 145, grace: 0, ticks: { stepSize: 100, font: { size: 10 } } }),
        yS: row("Battery %", 2),
        yW: row("Wh/km so far", 2, { beginAtZero: true }),
        yE: row(`Energy, Wh per ${bn.width_min || 1} min (regen below 0)`, 3, { stacked: true, min: minRegen < 0 ? Math.floor(minRegen * 1.4) : 0 }),
        ySpeed: row("Speed, km/h", 3, { beginAtZero: true }),
      },
    } });
  } else if (j.bands && j.bands.length) {
    const bar = (id, key, color, unit, d) => {
      const cfg = base(unit);
      cfg.scales.x = { type: "category", grid: { display: false } };
      cfg.plugins.tooltip.callbacks = { label: (c) => ` ${fmt(c.parsed.y, d)} ${unit}` };
      makeChart(id, { type: "bar", data: { labels: j.bands.map((b) => b.band), datasets: [{ data: j.bands.map((b) => b[key]),
        backgroundColor: color, borderRadius: 4, borderSkipped: "start", maxBarThickness: 22 }] }, options: cfg });
    };
    bar("dive-bkm", "km", DIVE_C.speed, "km", 2);
    bar("dive-bwh", "whkm", DIVE_C.whkm, "Wh/km", 0);
  }
}
function wireTripDiagButtons(root) {
  loadLiveViews();
  root.querySelectorAll(".trip-diag[data-trip-idx]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const t = lastRenderedTrips[+btn.dataset.tripIdx];
      if (!t) return;
      const text = tripDiagnostics(t, lastDiagContext);
      const done = await copyText(text);
      // Confirm on the button itself. Copying gives no visible feedback
      // otherwise, and on a phone there's no way to check the clipboard
      // without leaving the page and losing your place in the trip list.
      const was = btn.textContent;
      btn.textContent = done ? "✓" : "✕";
      btn.classList.toggle("copied", done);
      setTimeout(() => {
        btn.textContent = was;
        btn.classList.remove("copied");
      }, 1500);
      if (!done) {
        // Clipboard refused (an insecure origin, or a WebKit build that wants
        // a tighter gesture). Show the text so it can still be selected by
        // hand rather than silently failing.
        window.prompt("Copy this trip's diagnostics:", text);
      }
    });
  });
}

// Same button, same behaviour, for Recent Charges — see wireTripDiagButtons.
function wireChargeDiagButtons(root) {
  root.querySelectorAll(".charge-diag[data-charge-idx]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const c = lastRenderedCharges[+btn.dataset.chargeIdx];
      if (!c) return;
      const text = chargeDiagnostics(c, lastDiagContext);
      const done = await copyText(text);
      const was = btn.textContent;
      btn.textContent = done ? "✓" : "✕";
      btn.classList.toggle("copied", done);
      setTimeout(() => {
        btn.textContent = was;
        btn.classList.remove("copied");
      }, 1500);
      if (!done) {
        window.prompt("Copy this charge's diagnostics:", text);
      }
    });
  });
}

// navigator.clipboard is unavailable on non-HTTPS origins and can reject even
// inside a click on some iOS builds, so fall back to the execCommand route
// rather than losing the copy. Returns whether either path worked.
async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (err) { /* fall through to the legacy path */ }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    // Off-screen but still focusable — display:none or visibility:hidden
    // would make the selection unselectable and the copy a no-op.
    ta.setAttribute("readonly", "");
    ta.style.cssText = "position:fixed;top:-1000px;left:0;opacity:0;";
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);   // iOS needs the explicit range
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch (err) {
    return false;
  }
}

function openEditDriveModal(driveId, startTime, endTime, route) {
  const form = document.getElementById("edit-drive-form");
  form.dataset.driveId = driveId;
  document.getElementById("edit-drive-summary").textContent = route || "";
  // start/end already arrive as "YYYY-MM-DDTHH:MM" (isoformat, minute
  // precision) — exactly what <input type="datetime-local"> expects.
  document.getElementById("edit-drive-start").value = startTime || "";
  document.getElementById("edit-drive-end").value = endTime || "";
  setStatus(document.getElementById("edit-drive-status"), "", "");
  openModal("edit-drive-modal");
}

function setupEditDriveModal() {
  const form = document.getElementById("edit-drive-form");
  if (!form) return;
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const statusEl = document.getElementById("edit-drive-status");
    const start_time = document.getElementById("edit-drive-start").value;
    const end_time = document.getElementById("edit-drive-end").value;
    if (!start_time || !end_time) {
      setStatus(statusEl, "Enter both a start and end time.", "err");
      return;
    }
    if (end_time <= start_time) {
      setStatus(statusEl, "End time must be after start time.", "err");
      return;
    }
    try {
      const resp = await fetch("/api/data/edit-drive", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: +form.dataset.driveId, start_time, end_time }),
      });
      if (!resp.ok) throw new Error((await resp.json()).detail || "Failed");
      closeModal("edit-drive-modal");
      load();   // refresh so the corrected duration/avg speed show immediately
    } catch (err) {
      setStatus(statusEl, err.message, "err");
    }
  });
}

function renderKpis(d) {
  const drv = d.driving, chg = d.charging, eff = d.efficiency, cur = d.currency;
  const cards = [];
  const lt = d.live_trip;
  const bal = d.battery_balance;
  if (lt) {
    // A drive is in progress — show its live numbers first.
    cards.push(kpiCard("Current Drive", fmt(lt.distance_km, 1) + " km",
      `started ${tripWhen(lt.start_time)} · in progress`, "blue"));
    cards.push(kpiCard("Drive Time", fmt(lt.duration_min) + " min",
      `avg ${fmt(lt.avg_speed_kmh)}${lt.max_speed_kmh > lt.avg_speed_kmh ? " · max " + fmt(lt.max_speed_kmh) : ""} km/h`, "amber"));
    if (lt.wh_per_km) {
      // Colour by how this drive's efficiency compares to rated (drive-only
      // figure when idle was stripped out, else the raw one).
      const rated = (eff && eff.rated_wh_per_km) || null;
      const liveEff = lt.driving_wh_per_km != null ? lt.driving_wh_per_km : lt.wh_per_km;
      const liveVs = rated ? (liveEff - rated) / rated * 100 : null;
      cards.push(kpiCard("Efficiency", fmt(lt.wh_per_km) + " Wh/km",
        `${fmt(lt.energy_kwh, 1)} kWh this drive`, effTone(liveVs)));
    }
    // Battery use and km/1% in one box: % used as the headline, start→now
    // and the km/1% range figure on the sub-line.
    cards.push(kpiCard("Battery", fmt(lt.soc_used, 1) + "% used",
      `${fmt(lt.start_soc)}% → ${fmt(lt.soc)}%` +
      (lt.km_per_soc ? ` · ${fmt(lt.km_per_soc, 1)} km/1%` : ""), "teal"));
    // Straight-line ETA to the nearest named place not already reached, with
    // the SoC it projects to on arrival at this drive's own pace/efficiency
    // (see /api/places — needs at least one named place to show at all).
    if (lt.eta) {
      const soc = lt.eta.projected_soc;
      cards.push(kpiCard(`ETA · ${h(lt.eta.place)}`, fmt(lt.eta.eta_min) + " min",
        `${fmt(lt.eta.distance_km, 1)} km` + (soc != null ? ` · ~${fmt(soc, 1)}% on arrival` : ""),
        soc != null && soc < 15 ? "amber" : "blue"));
    }
  }
  const cb = glChargeBy(d.charge_plan);
  if (cb) cards.push(kpiCard("Charge By", cb.when, cb.sub, cb.tone));
  // Where I Parked is an icon in the status strip at the top (spotIcon).
  spotIcon(d);
  if (drv.available) {
    cards.push(kpiCard("Distance", fmt(drv.total_distance_km, 1, true) + " km",
      `${fmt(drv.total_drives)} drives · ${fmt(drv.total_duration_h)} h`, "blue"));
    // Efficiency is unknown when the drive logged no energy (range gap).
    if (eff.available && eff.avg_efficiency_wh_per_km) {
      // eff.avg_efficiency_wh_per_km comes from efficiency_analysis.analyze()
      // — its OWN drive filter (energy-bearing AND not a <40 Wh/km
      // contamination-excluded reading), computed independently of
      // driving_analysis.analyze()'s eff_drives/_trip_kwh(). bal.trip_kwh
      // (tried previously) sums a DIFFERENT set of drives with a different
      // per-trip rule, so it never quite multiplied out against this Wh/km
      // either (reported live: 13.2 kWh over 84.2 km implies 156.8 Wh/km,
      // not the 153 shown). eff.total_energy_kwh is the exact number
      // efficiency_analysis divided to get this ratio in the first place —
      // guaranteed to multiply back out exactly, by construction.
      const usedKwh = eff.total_energy_kwh;
      cards.push(kpiCard("Avg Efficiency", fmt(eff.avg_efficiency_wh_per_km, 1, true) + " Wh/km",
        `${fmt(usedKwh, 1)} kWh used · ${eff.vs_rated_pct >= 0 ? "+" : ""}${fmt(eff.vs_rated_pct, 1)}% vs rated`,
        effTone(eff.vs_rated_pct)));
    } else {
      cards.push(kpiCard("Avg Efficiency", "—",
        "waiting on range data from a synced drive", "green"));
    }
    cards.push(kpiCard("Avg Speed", fmt(drv.avg_speed_kmh) + " km/h",
      `max ${fmt(drv.max_speed_kmh)} · peak ${fmt(drv.p95_speed_kmh)} km/h`, "amber"));
    // Always present so the box never "disappears"; "—" until energy data lands.
    // Wide windows drain the pack many times over — phrase that as full
    // charges rather than a ">100%" that reads as a glitch.
    // This is deliberately the GROSS % (trip + idle, same total as Battery
    // Used above) — "real-world range" is meant to include the cost of
    // standby drain, not just driving (see driving_analysis.analyze()'s own
    // docstring on km_per_soc_pct). For a since-charge window bal.used_pct
    // is that same total anchored to the real SoC delta (see routes.py's
    // summary()), not analyze()'s own bottom-up estimate — use it so this
    // card and Battery Used are always talking about the same %, the same
    // fix already applied to Avg Efficiency (driving-only there instead).
    const socPct = bal && bal.used_pct != null ? bal.used_pct : drv.soc_used_pct;
    const kmPerSoc = socPct != null && socPct >= 0.2 && drv.total_distance_km
      ? drv.total_distance_km / socPct : null;
    const socSub = socPct == null ? "real-world range"
      : socPct <= 100 ? `${fmt(socPct, 1)}% battery used`
      : `${fmt(socPct / 100, 1)} full charges used`;
    cards.push(kmPerSoc
      ? kpiCard("km / 1% Battery", fmt(kmPerSoc, 1) + " km", socSub, "teal")
      : kpiCard("km / 1% Battery", "—", "waiting on range data from a synced drive", "teal"));
    // Battery Used: % of the full (degradation-adjusted) pack — same basis
    // as km/1% Battery's soc_used_pct and every trip's own soc_used_pct, so
    // all the %-of-battery figures on this screen are directly comparable
    // and summable with Vampire Drain's own % below. Still only shown for
    // the "since charge" window: any other window can span several
    // charge/discharge cycles with cumulative use exceeding one pack, so
    // it's just the raw kWh there. Split trip-vs-parked so the headline
    // doesn't read as "all driving" — bal.trip_kwh + bal.vampire_kwh always
    // sums to bal.used_kwh exactly (see driving_analysis.analyze()). Shown
    // even when idle is exactly 0 — that's real information too (every
    // charge-free gap this window genuinely measured no SoC movement), not
    // just "nothing to report", so hiding it would look like the two
    // numbers don't add up when they actually do.
    const split = bal
      ? ` (${fmt(bal.trip_kwh, 1)} trip + ${fmt(bal.vampire_kwh, 1)} idle)` : "";
    // "!" info popover explaining how full_charge_kwh (shared by Battery
    // Used and Vampire Drain below) accounts for degradation — see
    // _usable_capacity() in routes.py for the actual priority order.
    const battpackBtn = bal
      ? `<button class="info-btn" data-info="battpack-info" title="How is the battery pack capacity calculated?">!</button>` : "";
    // Vampire Drain gets its own info button: same pack-capacity note, plus
    // what counts as a "parked gap" in the first place — see
    // driving_analysis.VAMPIRE_MIN_GAP_HOURS / vampire_drain().
    const vampireInfoBtn = bal
      ? `<button class="info-btn" data-info="vampire-info" title="What counts as a parked gap?">!</button>` : "";
    if (bal && bal.used_kwh != null) {
      if (bal.used_pct != null) {
        cards.push(kpiCard(`Battery Used${battpackBtn}`, fmt(bal.used_pct, 1, true) + "%",
          `${fmt(bal.used_kwh, 1)} kWh${split} of ${fmt(bal.full_charge_kwh, 1)} kWh full pack`,
          "amber"));
      } else {
        cards.push(kpiCard(`Battery Used${battpackBtn}`, `${fmt(bal.used_kwh, 1)} kWh`,
          `${split ? split.trim() + " · " : ""}% not shown — window may span more than one charge`, "amber"));
      }
    }
    // Vampire Drain: standby loss in parked gaps between drives (sentry
    // mode, preconditioning, plain self-discharge) — see
    // driving_analysis.vampire_drain(). % uses the SAME denominator as
    // Battery Used (full degradation-adjusted pack, bal.full_charge_kwh) —
    // not a share of this window's total used — so the two %s are on the
    // same footing and add up (trip % + vampire % = Battery Used %). Only
    // shown when Battery Used's own % is (since-charge window); other
    // windows fall back to the raw kWh, matching Battery Used's own
    // fallback. No %/day rate — a typical gap is only a few hours, and
    // linearly projecting that to 24h overstates a full day's real drain
    // (most of a day is near-zero deep-sleep, punctuated by short bursts
    // like sentry triggers or cabin cooling — a short gap is disproportionately
    // likely to catch one of those bursts, not represent the day as a whole).
    // Card itself is always shown (like every other KPI here) rather than
    // disappearing when nothing qualified this window — a nightly-charging
    // driver legitimately sees "0" most windows (the overnight gap always
    // has a charge in it, so it's excluded), which reads as "measured,
    // found none" rather than "this feature isn't working."
    if (bal) {
      const vampirePct = bal.used_pct != null && bal.full_charge_kwh > 0
        ? bal.vampire_kwh / bal.full_charge_kwh * 100 : null;
      // vampire_gaps/_hours only count gaps >=1h (the "parked gap" narrative);
      // vampire_kwh itself sums EVERY charge-free gap, any duration — so a
      // window full of only short (<1h) stops can still show real kWh here
      // even though vampire_gaps is 0. Don't let a 0 gap count hide nonzero
      // kWh (see driving_analysis.vampire_drain()'s kWh/narrative split).
      const gapInfo = bal.vampire_gaps > 0
        ? `${bal.vampire_gaps} parked gap${bal.vampire_gaps === 1 ? "" : "s"} · ${fmt(bal.vampire_hours, 0)} h parked`
        : (bal.vampire_kwh > 0 ? "no single gap 1h+ — several shorter stops" : "no qualifying parked gap (charge-free) in this window");
      cards.push(vampirePct != null
        ? kpiCard(`Idling Drain${vampireInfoBtn}`, fmt(vampirePct, 1, true) + "%",
            `${fmt(bal.vampire_kwh, 1)} kWh of ${fmt(bal.full_charge_kwh, 1)} kWh full pack · ${gapInfo}`,
            "amber")
        : kpiCard(`Idling Drain${vampireInfoBtn}`, `${fmt(bal.vampire_kwh, 1)} kWh`, gapInfo, "amber"));
    }
    if (bal) {
      const v = d.vehicle || {};
      const packNote = `Full pack (<strong>${fmt(bal.full_charge_kwh, 1)} kWh</strong>) is the pack's usable ` +
        `capacity adjusted for real-world battery degradation` +
        `${v.capacity_source ? ` <span class="muted">(${v.capacity_source})</span>` : ""}: ` +
        `a direct measurement from your own charging sessions when there's enough history, ` +
        `otherwise your car's spec capacity reduced by its estimated degradation % — see the ` +
        `Battery Health card below for that %.`;
      cards.push(`<div id="battpack-info" class="info-pop hidden kpi-info">${packNote}<br><br>` +
        `"trip" here won't always exactly match the sum of the kWh shown per trip in Recent Trips ` +
        `below. Each trip's own listed kWh is its <strong>measured</strong> figure (from its range ` +
        `reading); "trip" in this breakdown is <strong>the true total minus idle</strong> — if any ` +
        `trip's actual whole-percent battery drop came in higher than its range-based reading ` +
        `suggested (range estimates can under-read real usage), that gap shows up here without ` +
        `changing the number shown on that trip itself. trip + idle still always sums to the ` +
        `total exactly.</div>`);
      cards.push(`<div id="vampire-info" class="info-pop hidden kpi-info">${packNote}<br><br>` +
        `Any gap between two drives with <strong>no charge</strong> in it (a charge moves SoC ` +
        `upward, so it can't be isolated as pure drain) counts toward the kWh/% shown here, no ` +
        `matter how short — even a quick errand stop drains a little. The "parked gaps · hours ` +
        `parked" note only counts gaps of <strong>at least 1 hour</strong> though, so that count ` +
        `reads as genuine idle stretches rather than every red-light stop. A gap still adds its ` +
        `kWh even if SoC happened to read unchanged — SoC is only whole-percent precision, so a ` +
        `real small loss over a short stop doesn't always cross a full point; that just means ` +
        `0 kWh is attributed to it, not that nothing happened.</div>`);
    }
    // Estimated Range: total km this charge cycle is good for — this
    // window's distance already driven, plus how far the CURRENT battery
    // balance (not this window's — the latest known SoC) still goes before
    // hitting 0%. Wh/km is this window's own measured efficiency when
    // there's enough driving to measure one, else the car's rated spec.
    if (bal && bal.current_soc_pct != null && bal.full_charge_kwh > 0) {
      const measured = eff && eff.available && eff.avg_efficiency_wh_per_km;
      const whPerKm = measured || (eff && eff.rated_wh_per_km) || 150;
      // The % the car's screen shows where the stream carries it: range to
      // 20% means 20% as the car will display it.
      const soc = bal.current_level_pct ?? bal.current_soc_pct;
      const kmAt = (pct) => Math.max(soc - pct, 0) / 100 * bal.full_charge_kwh / whPerKm * 1000;
      const totalKm = kmAt(0) + (drv.available ? drv.total_distance_km : 0);
      const thresholds = [];
      if (soc > 50) thresholds.push(`${fmt(kmAt(50), 1, true)} km to 50%`);
      if (soc > 20) thresholds.push(`${fmt(kmAt(20), 1, true)} km to 20%`);
      thresholds.push(`${fmt(kmAt(0), 1, true)} km to 0%`);
      thresholds.push(`at ${fmt(whPerKm, 1, true)} Wh/km${measured ? "" : " rated"}`);
      cards.push(kpiCard("Estimated Range", fmt(totalKm, 1, true) + " km",
        thresholds.join(" · "), "violet"));
    }
    // Longest Idle: the single biggest qualifying parked gap this window,
    // separate from Vampire Drain's aggregate — "that's when I was away for
    // the weekend" vs. day-to-day standby. Always shown alongside Vampire
    // Drain rather than only appearing once there's a gap to report.
    // vampire_longest_inducer (server-mode only — see _idle_inducer() in
    // routes.py) is a POSITIVE detection ("Sentry Mode was on") from
    // BatteryReading rows logged right before the car fell asleep, the only
    // part of the gap there's any visibility into — absent whenever there's
    // nothing to confirm, not a claim that nothing was running.
    if (bal) {
      const longestH = bal.vampire_longest_hours;
      const inducer = bal.vampire_longest_inducer ? ` · ${bal.vampire_longest_inducer}` : "";
      cards.push(longestH != null
        ? kpiCard("Longest Idle", fmt(longestH, 1, true) + " h",
            `${fmt(longestH / 24, 1, true)} days · ended ${tripWhen(bal.vampire_longest_end)}${inducer}`, "violet")
        : kpiCard("Longest Idle", "—", "no qualifying parked gap yet", "violet"));
    }
    // TCO: what this window's distance would have cost in an equivalent
    // petrol car, vs. what it actually cost to charge. Hidden entirely
    // unless both petrol inputs are configured (see PETROL_PRICE_PER_LITER /
    // PETROL_L_PER_100KM) — no assumed "average car" figure is guessed.
    const pc = d.petrol_comparison;
    if (pc && pc.savings != null) {
      cards.push(kpiCard("vs Petrol", `${cur} ${fmt(Math.abs(pc.savings), 2)}`,
        `${pc.savings >= 0 ? "saved" : "cost more"} vs ${cur} ${fmt(pc.petrol_cost, 2)} ` +
        `petrol equivalent (${fmt(pc.petrol_l_per_100km, 1)} L/100km)`,
        pc.savings >= 0 ? "green" : "red"));
    }
  }
  if (chg.available) {
    cards.push(kpiCard("Energy Charged", fmt(chg.total_energy_kwh, 1, true) + " kWh",
      `${fmt(chg.total_sessions)} sessions`, "violet"));
    // AC vs DC split — compact single-line value; sub shows the actual kWh.
    const dcShare = chg.dc_energy_share_pct;
    const acShare = Math.max(0, 100 - dcShare);
    cards.push(kpiCard("AC / DC Energy", `${fmt(acShare, 1, true)} / ${fmt(dcShare, 1, true)}%`,
      `${fmt(chg.ac_energy_kwh, 1, true)} / ${fmt(chg.dc_energy_kwh, 1, true)} kWh`, "red"));
    // Driving Cost sits immediately left of Charging Cost so the two money
    // figures for the same window are directly comparable side by side —
    // but their own per-km/per-100km figures are NOT directly comparable to
    // each other (different formulas), so each carries its own "!" pointing
    // at its own explanation, not one popover duplicated under both.
    const drivingCostInfoBtn = `<button class="info-btn" data-info="driving-cost-info" title="How is this calculated?">!</button>`;
    const chargingCostInfoBtn = `<button class="info-btn" data-info="charging-cost-info" title="How is this calculated?">!</button>`;
    const showDrivingCost = drv.available && drv.total_cost != null;
    const showChargingCost = chg.total_cost != null && chg.total_cost > 0;
    if (showDrivingCost) {
      cards.push(kpiCard(`Driving Cost${drivingCostInfoBtn}`, `${cur} ${fmt(drv.total_cost, 1, true)}`,
        drv.cost_per_km != null ? `${cur} ${fmt(drv.cost_per_km, 3)} / km` : "", "violet"));
      cards.push(`<div id="driving-cost-info" class="info-pop hidden kpi-info">` +
        `RM/km is the energy actually <strong>consumed</strong> (driving + standby drain) so far, ` +
        `priced at what you paid per kWh, divided by km driven — "what this trip has cost so far." ` +
        `Charging Cost's RM/100km uses a different formula (the whole charging session, not just ` +
        `what's been driven), so the two won't match by design.</div>`);
    }
    // What the window's charging cost, with the per-100km "fuel cost" figure
    // a petrol driver can compare directly.
    if (showChargingCost) {
      const per100 = chg.cost_per_100km != null ? ` · ${cur} ${fmt(chg.cost_per_100km, 2)}/100km` : "";
      cards.push(kpiCard(`Charging Cost${chargingCostInfoBtn}`, `${cur} ${fmt(chg.total_cost, 1, true)}`,
        `AC ${cur} ${fmt(chg.ac_cost, 2)} · DC ${cur} ${fmt(chg.dc_cost, 2)}${per100}`, "blue"));
      cards.push(`<div id="charging-cost-info" class="info-pop hidden kpi-info">` +
        `RM/100km is the cost of the <strong>whole charging session</strong> (every kWh added, even ` +
        `what hasn't been driven yet) divided by km driven so far — "what this tank of electricity ` +
        `cost, relative to how far it's taken you so far." Right after a charge that's usually ` +
        `higher, since most of the energy is still sitting in the pack; it settles down as more ` +
        `distance accrues on the same charge. Driving Cost's RM/km uses a different formula, so the ` +
        `two won't match by design.</div>`);
    }
  }
  if (!cards.length) {
    // The window is genuinely empty (e.g. "Since charge" right after charging)
    // — say so instead of leaving a hole where the KPIs were.
    const label = d.window_label === "all data" ? "yet"
      : (d.window_label || `in the last ${d.window_days} day${d.window_days > 1 ? "s" : ""}`);
    document.getElementById("kpis").innerHTML =
      `<div class="kpi kpi-empty"><div class="label">No activity ${label}</div>` +
      `<div class="sub">Your stats appear here after the next synced drive or charge — ` +
      `or pick a longer window (e.g. 7 days) above.</div></div>`;
    document.getElementById("show-more-kpis")?.classList.add("hidden");
    return;
  }
  document.getElementById("kpis").innerHTML = cards.join("");
  wireInfoButtons(document.getElementById("kpis"));
  // Collapse to the first KPI_COLLAPSED_COUNT boxes so the dashboard opens
  // on a short, scannable row instead of a wall of 10+ figures — "Show more"
  // reveals the rest in place (no reload; every box is already in the DOM).
  // kpi-info popovers (the driving/charging-cost "!" explainers) don't carry
  // the plain .kpi class, so this selector only ever touches real KPI boxes.
  const kpiEls = [...document.querySelectorAll("#kpis .kpi:not(.kpi-empty)")];
  // Stagger each tile's entrance (see .kpi's riseIn animation in style.css)
  // by its position, capped so a fully-expanded grid doesn't drag the last
  // box's appearance out.
  kpiEls.forEach((el, i) => { el.style.animationDelay = `${Math.min(i, 10) * 35}ms`; });
  const moreBtn = document.getElementById("show-more-kpis");
  if (moreBtn) {
    const hasMore = kpiEls.length > KPI_COLLAPSED_COUNT;
    moreBtn.classList.toggle("hidden", !hasMore);
    if (hasMore) {
      kpiEls.forEach((el, i) => {
        el.classList.toggle("hidden", !kpisExpanded && i >= KPI_COLLAPSED_COUNT);
      });
      moreBtn.textContent = kpisExpanded
        ? "Show fewer ▲" : `Show ${kpiEls.length - KPI_COLLAPSED_COUNT} more ▾`;
    }
  }
}

function barConfig(labels, data, label, color, unit, labelFmt) {
  unit = unit || label;
  return {
    type: "bar",
    data: { labels, datasets: [{ label, data,
      backgroundColor: (c) => vGradient(c.chart, color, 1, 0.4),
      hoverBackgroundColor: (c) => vGradient(c.chart, color, 1, 0.62),
      borderRadius: 6, borderSkipped: false, maxBarThickness: 46 }] },
    options: {
      responsive: true, maintainAspectRatio: false,
      // Headroom so a tall bar's value label isn't clipped at the top edge.
      layout: { padding: { top: labelFmt ? 16 : 0 } },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: {
          label: (c) => ` ${fmt(c.parsed.y, 1)} ${unit}`,
        } },
        // Exact value atop each bar (opt-in — a caller passes a formatter).
        barLabels: labelFmt ? { fmt: labelFmt } : undefined,
      },
      scales: {
        x: { grid: { display: false }, border: { display: false } },
        y: { beginAtZero: true, border: { display: false }, grid: { color: GRID },
          ticks: { maxTicksLimit: 6 } },
      },
    },
  };
}

// Show/hide a chart's card; destroy the chart when hidden so stale data from a
// previous dataset (e.g. demo) never lingers after importing charge-only data.
function showCard(canvasId, show) {
  const canvas = document.getElementById(canvasId);
  const card = canvas && canvas.closest(".card");
  if (card) card.style.display = show ? "" : "none";
  if (!show) destroy(canvasId);
}

// "This week vs last week" pulse: rolling 7-day windows, shown only when
// both weeks have drives (the API sends null otherwise).
function renderWeekCompare(d) {
  const el = document.getElementById("week-compare");
  if (!el) return;
  const wc = d.week_compare;
  if (!wc) { el.style.display = "none"; return; }
  const delta = (a, b, goodDown = false) => {
    if (a == null || b == null || !b) return "";
    const pct = Math.round((a - b) / b * 100);
    if (!pct) return `<span class="wk-delta flat">＝</span>`;
    const good = goodDown ? pct < 0 : pct > 0;
    return `<span class="wk-delta ${good ? "good" : "bad"}">${pct > 0 ? "+" : ""}${pct}%</span>`;
  };
  const t = wc.this, l = wc.last;
  el.innerHTML =
    `<span class="wk-title">vs last week</span>` +
    `<span>${fmt(t.distance_km)} km ${delta(t.distance_km, l.distance_km)}</span>` +
    `<span>${fmt(t.drives)} drives ${delta(t.drives, l.drives)}</span>` +
    `<span>${fmt(t.energy_kwh, 1)} kWh ${delta(t.energy_kwh, l.energy_kwh, true)}</span>` +
    (t.wh_per_km && l.wh_per_km
      ? `<span>${fmt(t.wh_per_km)} Wh/km ${delta(t.wh_per_km, l.wh_per_km, true)}</span>` : "");
  el.style.display = "";
}

// Data-driven observations mined from the window's own drives.
function renderInsights(d) {
  const card = document.getElementById("insights-card");
  const body = document.getElementById("insights-body");
  if (!card || !body) return;
  const ins = (d.driving && d.driving.insights) || [];
  card.style.display = ins.length ? "" : "none";
  body.innerHTML = ins.map((s) => `<li>💡 ${s}</li>`).join("");
}

// A short data-driven narrative for the window (see /api/summary's
// "narrative" — only present for a plain days-based window of >= 14 days,
// where a natural "period before" exists to compare against).
function renderNarrative(d) {
  const card = document.getElementById("narrative-card");
  const body = document.getElementById("narrative-body");
  if (!card || !body) return;
  const lines = d.narrative || [];
  card.style.display = lines.length ? "" : "none";
  body.textContent = lines.join(" ");
}

function renderCharts(d) {
  const eff = d.efficiency, drv = d.driving, chg = d.charging;

  showCard("effTempChart", eff.available);
  showCard("effTrendChart", eff.available);
  showCard("effDailyTrendChart", eff.available);
  showCard("speedBandChart", drv.available);
  showCard("tripsHourChart", drv.available);
  showCard("acdcChart", chg.available);

  if (eff.available) {
    // A bucket's Wh/km can be dragged around by traffic/route composition
    // (a few slow, stop-go trips, or one highland climb) just as easily as
    // by temperature — especially with few trips in it, common for the
    // colder buckets in a tropical climate. Bars backed by fewer than 3
    // trips render faded with a hatch-like lower opacity, and every bar's
    // tooltip surfaces the trip count and average speed so a low/slow bar
    // reads as "thin evidence," not a confirmed temperature effect.
    const t = eff.efficiency_by_temp;
    const tempLabels = Object.keys(t);
    const THIN_N = 3;
    makeChart("effTempChart", {
      type: "bar",
      data: { labels: tempLabels.map(k => k + "°C"), datasets: [{
        label: "Wh/km", data: tempLabels.map(k => t[k].wh_per_km),
        // A thin-evidence bucket (< 3 trips) renders faded so it reads as
        // "not much data here", not a confirmed temperature effect.
        backgroundColor: (c) => {
          const thin = t[tempLabels[c.dataIndex]].n < THIN_N;
          return vGradient(c.chart, "#3b82f6", thin ? 0.42 : 1, thin ? 0.14 : 0.4);
        },
        hoverBackgroundColor: (c) => {
          const thin = t[tempLabels[c.dataIndex]].n < THIN_N;
          return vGradient(c.chart, "#3b82f6", thin ? 0.6 : 1, thin ? 0.24 : 0.62);
        },
        borderRadius: 6, borderSkipped: false, maxBarThickness: 46 }] },
      options: {
        responsive: true, maintainAspectRatio: false,
        layout: { padding: { top: 16 } },
        plugins: {
          legend: { display: false },
          barLabels: { fmt: (v) => fmt(v, 0) },
          tooltip: { callbacks: {
            label: (c) => {
              const b = t[tempLabels[c.dataIndex]];
              return ` ${fmt(b.wh_per_km, 1)} Wh/km · ${b.n} trip${b.n === 1 ? "" : "s"} · avg ${fmt(b.avg_speed_kmh)} km/h`;
            },
            afterLabel: (c) => {
              const b = t[tempLabels[c.dataIndex]];
              return b.n < THIN_N
                ? "Only a few trips here — could reflect traffic/route, not temperature"
                : "";
            },
          } },
        },
        scales: {
          x: { grid: { display: false }, border: { display: false } },
          y: { beginAtZero: true, border: { display: false }, grid: { color: GRID },
            ticks: { maxTicksLimit: 6 } },
        },
      },
    });

    const w = eff.weekly_efficiency;
    const wd = eff.weekly_distance_km || {};
    // "2026-W16" -> "W16'26" — short enough for an axis label but keeps the
    // year visible (matters once a window spans a year boundary).
    const wLabels = Object.keys(w).map((k) => k.replace(/^(\d{2})(\d{2})-W(\d+)/, "W$3'$2"));
    const wBarVals = Object.keys(w).map(k => wd[k] ?? 0);
    const wLineVals = Object.values(w);
    const wPlan = dualAxisPlan(wBarVals, wLineVals);
    makeChart("effTrendChart", {
      data: { labels: wLabels, datasets: [
        { type: "bar", label: "Distance", data: wBarVals,
          yAxisID: "y", backgroundColor: (c) => vGradient(c.chart, "#22c55e", 1, 0.35),
          hoverBackgroundColor: (c) => vGradient(c.chart, "#22c55e", 1, 0.6),
          borderRadius: 5, borderSkipped: false, maxBarThickness: 44 },
        { type: "line", label: "Wh/km", data: wLineVals, yAxisID: "y1",
          borderColor: "#e82127", borderWidth: 2.5,
          backgroundColor: (c) => vGradient(c.chart, "#e82127", 0.24, 0), fill: true, tension: .35,
          // Mark just the latest point so the current week is easy to spot.
          pointRadius: (c) => c.dataIndex === c.dataset.data.length - 1 ? 4 : 0,
          pointHitRadius: 12, pointHoverRadius: 5,
          pointBackgroundColor: "#e82127", pointBorderColor: "#171b22", pointBorderWidth: 2 },
      ] },
      options: { responsive: true, maintainAspectRatio: false,
        // Slim headroom for the point labels (below) so one near the top of
        // a peak isn't clipped against the card edge — most of the room
        // those labels need already comes from the axis headroom below.
        layout: { padding: { top: 8 } },
        plugins: {
          legend: { display: true, position: "bottom",
            labels: { usePointStyle: true, boxWidth: 8, boxHeight: 8, padding: 10,
              font: { size: 10.5 } } },
          tooltip: { callbacks: { label: (c) =>
            c.dataset.yAxisID === "y1"
              ? ` ${fmt(c.parsed.y, 0)} Wh/km`
              : ` ${fmt(c.parsed.y, 0)} km` } },
          // Small km label above each distance bar, and every week's Wh/km
          // value right on its line point — different colours (green vs
          // red, echoing each series' own hue) so the two number sets read
          // as distinct at a glance even when a bar and a point land close
          // together vertically.
          barLabels: { datasetIndex: 0, size: 9, color: "#4ade80", fmt: (v) => fmt(v, 0) },
          allPointLabels: { datasetIndex: 1, size: 9, color: "#ff9a9e", fmt: (v) => fmt(v, 0) },
        },
        scales: {
          // Straight (no rotation) — short enough at maxTicksLimit:8 spread
          // across the plot width to never need the angled fallback, so
          // forcing it off keeps the axis row a single flat line instead of
          // a diagonal one, freeing up the vertical room that used to cost.
          x: { grid: { display: false }, border: { display: false },
            ticks: { maxTicksLimit: 8, font: { size: 8 }, maxRotation: 0, minRotation: 0 } },
          // Headroom on the distance axis, and an explicit cap on the Wh/km
          // one (see dualAxisPlan) so its lowest point never rides low
          // enough to cross a tall bar — both computed together from the
          // actual per-point data, not a fixed multiplier on each series'
          // own aggregate max alone.
          y: { beginAtZero: true, border: { display: false }, grid: { color: GRID },
            max: wPlan.barAxisMax, ticks: { count: EFF_Y_TICKS, autoSkip: false, color: "#22c55e", font: { size: 9 } } },
          // A fixed tick count (not just a ceiling), with autoSkip off so a
          // shorter mobile box can't silently thin it back down — always
          // identical to the daily chart below, regardless of how each
          // window's own Wh/km range happens to differ.
          y1: { beginAtZero: true, position: "right", border: { display: false },
            grid: { display: false }, max: wPlan.lineAxisMax,
            ticks: { count: EFF_Y_TICKS, autoSkip: false, color: "#ff9a9e", font: { size: 9 } } },
        } },
    });

    // Same shape as the weekly trend, grouped by calendar day instead —
    // finer-grained, so a single bad day (heat, traffic) doesn't get
    // smoothed away by a whole week's average.
    const dd = eff.daily_efficiency;
    const ddist = eff.daily_distance_km || {};
    // "2026-04-17" -> "17/04/26" — compact numeric day/month/year, short
    // enough for a dense axis while still telling two same-day-and-month
    // entries a year apart apart.
    const dLabels = Object.keys(dd).map((k) => {
      const [y, m, day] = k.split("-");
      return `${day}/${m}/${y.slice(2)}`;
    });
    const dBarVals = Object.keys(dd).map(k => ddist[k] ?? 0);
    const dLineVals = Object.values(dd);
    const dPlan = dualAxisPlan(dBarVals, dLineVals);
    makeChart("effDailyTrendChart", {
      data: { labels: dLabels, datasets: [
        { type: "bar", label: "Distance", data: dBarVals,
          yAxisID: "y", backgroundColor: (c) => vGradient(c.chart, "#22c55e", 1, 0.35),
          hoverBackgroundColor: (c) => vGradient(c.chart, "#22c55e", 1, 0.6),
          borderRadius: 3, borderSkipped: false, maxBarThickness: 20 },
        { type: "line", label: "Wh/km", data: dLineVals, yAxisID: "y1",
          borderColor: "#e82127", borderWidth: 2.5,
          backgroundColor: (c) => vGradient(c.chart, "#e82127", 0.24, 0), fill: true, tension: .35,
          pointRadius: (c) => c.dataIndex === c.dataset.data.length - 1 ? 4 : 0,
          pointHitRadius: 12, pointHoverRadius: 5,
          pointBackgroundColor: "#e82127", pointBorderColor: "#171b22", pointBorderWidth: 2 },
      ] },
      options: { responsive: true, maintainAspectRatio: false,
        layout: { padding: { top: 8 } },
        plugins: {
          legend: { display: true, position: "bottom",
            labels: { usePointStyle: true, boxWidth: 8, boxHeight: 8, padding: 10,
              font: { size: 10.5 } } },
          tooltip: { callbacks: { label: (c) =>
            c.dataset.yAxisID === "y1"
              ? ` ${fmt(c.parsed.y, 0)} Wh/km`
              : ` ${fmt(c.parsed.y, 0)} km` } },
          // Same as the weekly chart above — every day's distance and Wh/km
          // value labelled on its own bar/point, thinning out automatically
          // once ~90 daily entries no longer have room for all of them.
          barLabels: { datasetIndex: 0, size: 9, color: "#4ade80", fmt: (v) => fmt(v, 0) },
          allPointLabels: { datasetIndex: 1, size: 9, color: "#ff9a9e", fmt: (v) => fmt(v, 0) },
        },
        scales: {
          // Straight (no rotation) — short enough at maxTicksLimit:8 spread
          // across the plot width to never need the angled fallback, so
          // forcing it off keeps the axis row a single flat line instead of
          // a diagonal one, freeing up the vertical room that used to cost.
          x: { grid: { display: false }, border: { display: false },
            ticks: { maxTicksLimit: 8, font: { size: 8 }, maxRotation: 0, minRotation: 0 } },
          y: { beginAtZero: true, border: { display: false }, grid: { color: GRID },
            max: dPlan.barAxisMax, ticks: { count: EFF_Y_TICKS, autoSkip: false, color: "#22c55e", font: { size: 9 } } },
          // Same fixed tick count (and autoSkip off) as the weekly chart
          // above — the row gap follows it exactly rather than each chart
          // auto-picking its own "nice" step from its own (typically
          // wider/noisier) daily range.
          y1: { beginAtZero: true, position: "right", border: { display: false },
            grid: { display: false }, max: dPlan.lineAxisMax,
            ticks: { count: EFF_Y_TICKS, autoSkip: false, color: "#ff9a9e", font: { size: 9 } } },
        } },
    });
  }

  if (drv.available) {
    const sb = drv.distance_by_speed_band;
    makeChart("speedBandChart", barConfig(Object.keys(sb), Object.values(sb),
      "km", "#22c55e", "km", (v) => fmt(v, 0) + " km"));

    // Trip-count bars with an average-efficiency line overlaid on its own
    // scale — shows commute rhythm and whether particular hours (hot
    // afternoons, cold mornings) run less efficiently, in one chart.
    const th = drv.trips_by_hour;
    const eh = drv.efficiency_by_hour || {};
    const hBarVals = Object.values(th);
    const hLineVals = Object.keys(th).map(h => eh[h] ?? null);
    const hPlan = dualAxisPlan(hBarVals, hLineVals);
    makeChart("tripsHourChart", {
      data: {
        labels: Object.keys(th).map(h => h + "h"),
        datasets: [
          { type: "bar", label: "Trips", data: hBarVals, yAxisID: "y",
            backgroundColor: (c) => vGradient(c.chart, "#f59e0b", 1, 0.35),
            hoverBackgroundColor: (c) => vGradient(c.chart, "#f59e0b", 1, 0.6),
            borderRadius: 5, borderSkipped: false, maxBarThickness: 44 },
          { type: "line", label: "Wh/km", data: hLineVals,
            yAxisID: "y1", borderColor: "#e82127", borderWidth: 2.5, tension: .35,
            spanGaps: true, pointRadius: 0, pointHitRadius: 12, pointHoverRadius: 5,
            pointBackgroundColor: "#e82127", pointBorderColor: "#171b22", pointBorderWidth: 2 },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        // Headroom so a tall hour's tiny trip-count label isn't clipped.
        layout: { padding: { top: 14 } },
        plugins: {
          legend: { display: true, position: "bottom",
            labels: { usePointStyle: true, boxWidth: 8, boxHeight: 8, padding: 10,
              font: { size: 10.5 } } },
          // Tiny trip-count label above each bar — 24 of them is dense, so
          // a small size and skipping empty hours (see barLabelsPlugin)
          // keeps it readable instead of a wall of "0"s.
          barLabels: { datasetIndex: 0, size: 9, fmt: (v) => fmt(v, 0) },
          // Same tininess on the Wh/km line's own points (dataset 1) —
          // collision avoidance (see allPointLabelsPlugin) keeps neighbouring
          // hours from fighting each other; a red tint matching the line
          // itself (vs. the bar labels' neutral grey) keeps the two legible
          // as separate numbers on an hour tall/high enough for both to land
          // close together.
          allPointLabels: { datasetIndex: 1, size: 9, color: "#ff9a9e", fmt: (v) => fmt(v, 0) },
          tooltip: { callbacks: { label: (c) =>
            c.dataset.yAxisID === "y1"
              ? (c.parsed.y == null ? " No energy data" : ` ${fmt(c.parsed.y, 0)} Wh/km`)
              : ` ${fmt(c.parsed.y, 0)} trips` } },
        },
        scales: {
          // Straight (no rotation) — "0h".."23h" is short enough to never
          // need the angled fallback, so forcing it off keeps the axis row
          // flat instead of diagonal, freeing up the vertical room that
          // used to cost.
          x: { grid: { display: false }, border: { display: false },
            ticks: { maxRotation: 0, minRotation: 0 } },
          // Same fixed tick count as the weekly/daily efficiency trend
          // charts (see EFF_Y_TICKS) so this chart's gridline row gap
          // matches theirs instead of auto-picking its own step from the
          // trip-count range. autoSkip is off because the bottom legend
          // eats into this chart's plot area (unlike the legend-less
          // efficiency charts), which would otherwise thin ticks below 6.
          // precision: 0 on the trip-count axis only — a fixed 6-tick split
          // of a small integer range would otherwise land on fractional
          // values (e.g. 4.6 trips), which reads as wrong for a whole-number
          // count. Wh/km on y1 keeps normal decimal ticks. Each axis's tick
          // colour matches its own series (amber for Trips, red for Wh/km)
          // so it's obvious at a glance which scale a number belongs to.
          y: { beginAtZero: true, border: { display: false }, grid: { color: GRID },
            max: hPlan.barAxisMax,
            ticks: { count: EFF_Y_TICKS, autoSkip: false, precision: 0, color: "#f59e0b", font: { size: 9 } } },
          y1: { beginAtZero: true, position: "right", border: { display: false },
            grid: { display: false }, max: hPlan.lineAxisMax,
            ticks: { count: EFF_Y_TICKS, autoSkip: false, color: "#ff9a9e", font: { size: 9 } } },
        },
      },
    });
  }

  if (chg.available) {
    const acdcTotal = (chg.ac_energy_kwh || 0) + (chg.dc_energy_kwh || 0);
    makeChart("acdcChart", {
      type: "doughnut",
      data: { labels: ["AC (home/dest)", "DC (fast)"],
        datasets: [{ data: [chg.ac_energy_kwh, chg.dc_energy_kwh],
          backgroundColor: ["#22c55e", "#ef4444"],
          hoverBackgroundColor: ["#2dd46a", "#f45a5a"],
          borderColor: "#171b22", borderWidth: 3, borderRadius: 4, hoverOffset: 8 }] },
      options: { responsive: true, maintainAspectRatio: false, cutout: "64%",
        plugins: {
          legend: { position: "bottom",
            labels: { usePointStyle: true, boxWidth: 8, boxHeight: 8, padding: 16 } },
          tooltip: { callbacks: { label: (c) =>
            ` ${fmt(c.parsed, 0)} kWh (${acdcTotal ? Math.round(100 * c.parsed / acdcTotal) : 0}%)` } },
          // Total charged in the hole — the ring shows the split, the centre
          // the magnitude, so the two together read at a glance.
          centerText: { value: fmt(acdcTotal, 0), label: "kWh total" },
        } },
    });

    const st = chg.end_soc_targets;
    const hasSoc = Object.keys(st).some((k) => +k > 0); // exports without SoC -> all "0"
    showCard("socTargetChart", hasSoc);
    if (hasSoc) {
      makeChart("socTargetChart", barConfig(Object.keys(st).map(s => s + "%"),
        Object.values(st), "sessions", "#a78bfa", "sessions", (v) => fmt(v, 0)));
    }
  } else {
    showCard("socTargetChart", false);
  }
}

// "2026-07-03T21:15" (wall time) or "...Z" (UTC) -> "03 Jul 21:15" in MYT.
const TRIP_MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
const tripTimeFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kuala_Lumpur", day: "2-digit", month: "short",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
function tripWhen(s) {
  if (/Z$|[+-]\d\d:\d\d$/.test(s)) return tripTimeFmt.format(new Date(s)).replace(",", "");
  const m = String(s).match(/(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
  if (!m) return s;
  return `${m[3]} ${TRIP_MONTHS[+m[2] - 1]} ${m[4]}:${m[5]}`;
}
// End timestamp of a trip: just "HH:MM" when it ends the same day it started.
function tripEnd(start, end) {
  const full = tripWhen(end);
  if (String(start).slice(0, 10) === String(end).slice(0, 10)) {
    const m = full.match(/(\d{2}:\d{2})$/);
    if (m) return m[1];
  }
  return full;
}

// Plain-language reason for a trip's condition tags, from its own numbers.
function tripConditionWhy(t) {
  const avg = t.avg_speed_kmh || 0;
  const bits = [
    `Inferred from this trip's own data — average speed ${avg} km/h` +
    (t.duration_min ? `, ${t.duration_min} min over ${t.distance_km} km` : "") + ".",
  ];
  // The phrase after the bold code is now written IN that code's own words
  // rather than a separate guess — see driving_analysis._trip_conditions.
  // They used to disagree on the same trip (a brief 107 km/h in an 11.7 km
  // town hop once read "highway cruise" here while the matrix correctly
  // called it Slow City), which is worse than either verdict alone, so the
  // wording now comes from matrix_mode_why, the same explanation the
  // matrix's own "recent trips" panel gives for that code.
  if (t.matrix_mode) {
    bits.push(
      `<strong>${t.matrix_mode}</strong> is the Driving matrix's own code for ` +
      `this trip, and the words after it ARE that code` +
      `${t.matrix_mode_why ? ` — ${t.matrix_mode_why}` : ""}.`);
  } else {
    bits.push("This trip is missing a duration, distance or peak speed, so " +
      "the Driving matrix can't sort it — no condition is shown for it.");
  }
  bits.push("Peak hour (7–9am, 5–7pm) and hot (33°C+) are added afterwards " +
    "as extra context, not part of the classification.");
  if (t.efficiency_band_why) {
    bits.push(`<strong>Efficiency${t.efficiency_band ? `: ${t.efficiency_band}` : ""}</strong>` +
      ` — ${t.efficiency_band_why}. Judged only against this car's other ` +
      `${t.matrix_mode || ""} trips, so a highway trip isn't marked down for drag a city trip never pays.`);
  }
  return bits.join("<br>");
}

// The trips currently on screen, kept so the per-trip "copy diagnostics"
// button can hand back the untouched API object for one of them. The rendered
// HTML is a string, so there's nowhere to hang the object itself — the button
// carries an index into this instead.
let lastRenderedTrips = [];
let lastDiagContext = {};
// Same idea, for Recent Charges — kept separately since the two lists
// re-render independently and a charge's own index has nothing to do with
// a trip's.
let lastRenderedCharges = [];

// Everything needed to diagnose one trip's accuracy, and nothing else.
// Reading these out of /api/summary by hand means scrolling a whole window's
// analysis on a phone to find one trip; this is the same data, scoped.
//
// The context block matters as much as the trip: usable_capacity_kwh scales
// every kWh figure (so a wrong one moves every trip at once), and the build
// stamp says which deployed version produced the numbers — without it there's
// no telling whether a reading predates a fix.
// The Live page's time on screen (from /api/live/views), fetched once for
// the trip list and read synchronously when a trip is copied, so the copy
// keeps the tap's permission to write the clipboard.
let liveViews = null;
function loadLiveViews() {
  // The static demo has no server: nothing to ask (else a 404 every minute).
  if (STATIC_MODE) { liveViews = []; return; }
  fetch("/api/live/views?days=3", { credentials: "same-origin" })
    .then((r) => (r.ok ? r.json() : []))
    .then((v) => { liveViews = Array.isArray(v) ? v : []; })
    .catch(() => {});
}
// Kept fresh while the dashboard is on screen: a spell that has just ended
// (or is still running) is on the server's list, and a copy reads this one.
setInterval(() => { if (!document.hidden && liveViews) loadLiveViews(); }, 60000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && liveViews) loadLiveViews(); });
function liveViewPollPct(t) {
  if (!liveViews || !t || !t.start_time || !t.end_time) return null;
  const a = new Date(t.start_time).getTime() / 1000, b = new Date(t.end_time).getTime() / 1000 + 60;
  const vin = lastData && lastData.vehicle && lastData.vehicle.vin;
  let all = 0, poll = 0;
  for (const [v, s, e, ns, np] of liveViews) {
    if ((vin && v && v !== vin) || !(ns + np > 0)) continue;
    const o = Math.max(0, Math.min(b, e) - Math.max(a, s));
    all += o; poll += o * np / (ns + np);
  }
  return all > 0 ? Math.round(100 * poll / all) : null;
}
function liveViewMin(t) {
  if (!liveViews || !t || !t.start_time || !t.end_time) return null;
  const a = new Date(t.start_time).getTime() / 1000, b = new Date(t.end_time).getTime() / 1000 + 60;
  if (!(b > a)) return null;
  // The list covers 3 days: older trips are unknown, not zero.
  if (a < Date.now() / 1000 - 3 * 86400) return null;
  const vin = lastData && lastData.vehicle && lastData.vehicle.vin;
  let sec = 0;
  for (const [v, s, e] of liveViews) {
    if (vin && v && v !== vin) continue;
    sec += Math.max(0, Math.min(b, e) - Math.max(a, s));
  }
  return Math.round(sec / 6) / 10;
}

function tripDiagnostics(t, ctx) {
  // Same origin the dashboard was loaded from, so a copy taken on the custom
  // domain does not hand back a link to onrender.com or the other way round.
  const base = (typeof window !== 'undefined' && window.location)
    ? window.location.origin : '';
  return JSON.stringify({
    context: {
      build: ctx.build || null,
      usable_capacity_kwh: ctx.usable_capacity_kwh ?? null,
      capacity_source: ctx.capacity_source || null,
      copied_at: new Date().toISOString(),
    },
    // The two follow-ups a copied trip always leads to, built here rather
    // than retyped on a phone. The reading link carries this trip's id
    // already, because that is the part that is easy to get wrong and
    // impossible to notice: a reading filed against the wrong drive is not a
    // mistake anything downstream can detect.
    links: {
      // Fill the figures off the car's Current Drive panel. The last two are
      // optional — Driving and Climate off the same Consumption breakdown.
      add_car_reading: t.id
        ? `${base}/api/add-car-reading?readings=${t.id}:<km>:<pct>:<wh_per_km>:<driving_pct>:<climate_pct>`
        : null,
      // The Park tab on the same screen, which is PK/ID/SE measured by cause
      // at 0.1% instead of inferred from a 1% gauge. Worth grabbing whenever
      // the Energy screen is already open — it is the only thing that can tell
      // a good parked fit from a merely plausible one.
      add_park_reading:
        `${base}/api/add-park-reading?readings=<total_pct>:<sentry_pct>:<standby_pct>:<screen_pct>:<since_charge_h>`,
      // Cross-trip statistics only: the energy bias and its significance, the
      // window totals, per-trip uncertainty. Those cannot live on one trip.
      compare: `${base}/api/telemetry/compare`,
    },
    trip: {
      id: t.id, route: t.route,
      start_time: t.start_time, end_time: t.end_time,
      distance_km: t.distance_km, duration_min: t.duration_min,
      avg_speed_kmh: t.avg_speed_kmh, max_speed_kmh: t.max_speed_kmh,
      energy_kwh: t.energy_kwh, wh_per_km: t.wh_per_km,
      // Set only when the per-trip calibration to the car is in force.
      wh_per_km_measured: t.wh_per_km_measured,
      wh_per_km_calibration: t.wh_per_km_calibration,
      driving_energy_kwh: t.driving_energy_kwh,
      driving_wh_per_km: t.driving_wh_per_km,
      soc_used_pct: t.soc_used_pct, eco_score: t.eco_score,
      // The car's "X% more/less than Rated", in battery points like its own
      // Energy screen: % used minus what the distance costs at rated range.
      vs_rated_pts: t.vs_rated_pts, rated_pct: t.rated_pct,
      // The trip-boundary instrumentation — which anchor, if either, lost or
      // recovered distance. This is the part that actually settles most
      // accuracy questions, and it's invisible in the UI.
      start_lost_km: t.start_lost_km, end_lost_km: t.end_lost_km,
      // How much of the distance at the arrival end is estimated rather than
      // measured. Without it, a trip reading long against the car's own screen
      // can only be explained by re-deriving the estimate from the odometer.
      end_est_km: t.end_est_km, end_est_verified: t.end_est_verified,
      // Disambiguates a 0.0 start_lost_km: nothing to lose, or the departure
      // recovery reclaimed it. Without this the two look identical.
      start_recovered_km: t.start_recovered_km,
      // What sync.recover_sleep_gap already pulled into THIS trip's own end
      // using the next trip's opening odometer, before promotion. Null means
      // either it never fired or the trip predates this column — those two
      // cases are not distinguishable from here, which matters before
      // treating a trip's current distance as the untouched raw stream figure.
      recovered_km: t.recovered_km, recovered_kwh: t.recovered_kwh,
      // Which of recover_sleep_gap's call sites actually fired, and when —
      // "open" needs the next trip's very first telemetry record to already
      // carry an odometer value, which is not guaranteed, so a miss there
      // silently falls through to "close-live"/"close-settled" with no
      // other way to tell which one it was.
      recovered_via: t.recovered_via, recovered_at: t.recovered_at,
      // Parked minutes inside that departure gap whose standby drain was taken
      // back off this trip's energy. Nonzero means the energy is a measurement
      // minus a correction rather than a raw reading — which is exactly what an
      // audit needs to know before comparing it to the car's own figure.
      start_park_min: t.start_park_min,
      // Where the anchors sat, so the trip can be checked against the
      // odometer readings around it rather than taken on its own word.
      start_odo_km: t.start_odo_km, end_odo_km: t.end_odo_km,
      // The polling window each boundary was placed inside — how well
      // anchored this trip actually is, rather than assuming all are equal.
      start_gap_sec: t.start_gap_sec, end_gap_sec: t.end_gap_sec,
      tail_trim_sec: t.tail_trim_sec,
      p_wait_min: t.p_wait_min,
      // Minutes the Live page was on the phone's screen during this trip,
      // to set against the phone's own battery use for that drive.
      live_view_min: liveViewMin(t),
      // Share of that time the page was fed by polling instead of the stream:
      // high means the phone's stream does not hold and it asks every second.
      live_view_polling_pct: liveViewPollPct(t),
      data_quality: t.data_quality, distance_flag: t.distance_flag,
      // The parked gap before this trip: a 0.0 kWh reading over a long park
      // is itself a symptom (drain that moved into the drive).
      vampire_before: t.vampire_before,
      // What the trip was driven in, and what it ended in. The climate model
      // integrates the first; the gap between them is what its input used to
      // be wrong by. Null end temperature means a trip closed before the
      // averaging landed — unknown, not equal.
      out_temp: t.out_temp, out_temp_end: t.out_temp_end,
      // bms / exit / timeout / stream_lost. Usually the entire explanation
      // for a trip reading short against the car's own screen.
      ended_on: t.ended_on,
      conditions: t.conditions,
      matrix_mode: t.matrix_mode, matrix_mode_why: t.matrix_mode_why,
      efficiency_band: t.efficiency_band, efficiency_band_why: t.efficiency_band_why,
      cost: t.cost, cost_parts: t.cost_parts, cost_source: t.cost_source,
      start_coords: t.start_coords, end_coords: t.end_coords,
      tag: t.tag,
    },
  }, null, 2);
}

// Everything needed to diagnose one charging session's accuracy — the same
// idea as tripDiagnostics, for the other list that shares this problem: a
// session read against the car's own screen or a charger receipt, on a
// phone, without scrolling a whole window's payload to find one row.
function chargeDiagnostics(c, ctx) {
  const base = (typeof window !== 'undefined' && window.location)
    ? window.location.origin : '';
  return JSON.stringify({
    context: {
      build: ctx.build || null,
      usable_capacity_kwh: ctx.usable_capacity_kwh ?? null,
      capacity_source: ctx.capacity_source || null,
      copied_at: new Date().toISOString(),
    },
    // Cross-session statistics only — one charge can't show a bias or a
    // fleet-wide capacity trend by itself.
    links: { compare: `${base}/api/telemetry/compare` },
    charge: {
      id: c.id, location: c.location, location_raw: c.location_raw,
      charge_type: c.charge_type,
      start_time: c.start_time, end_time: c.end_time,
      duration_min: c.duration_min,
      start_soc: c.start_soc, end_soc: c.end_soc,
      energy_added_kwh: c.energy_added_kwh,
      // What the CHARGER billed, from a receipt, against what the car
      // itself logged just above — the AC-DC conversion sits between them,
      // and only a receipt can show the gap (see Charge.billed_kwh).
      billed_kwh: c.billed_kwh,
      max_power_kw: c.max_power_kw, outside_temp_c: c.outside_temp_c,
      // Which of the car's own energy counters energy_added_kwh was read
      // from — the three disagree by about 11%.
      energy_source: c.energy_source,
      // telemetry / polled / blank (legacy) — which path wrote this row,
      // and what polling had logged before telemetry corrected it, the same
      // pair a trip's own diagnostics carry.
      ingest_source: c.ingest_source, polled_kwh: c.polled_kwh,
      // This session's own implied pack capacity and how many samples that
      // rests on (see battery.capacity_from_curve) — None when the session
      // couldn't support a fit.
      implied_capacity_kwh: c.implied_capacity_kwh,
      capacity_samples: c.capacity_samples,
      cost: c.cost, is_free: c.is_free, rate_per_kwh: c.rate_per_kwh,
      source: c.source,
      // Who runs the charger, where the car said (Tesla, CCS...), and the
      // saved charger profile that tagged the session; null when neither.
      charger_network: c.charger_network ?? null,
      charger_profile: c.charger_profile ?? null,
    },
  }, null, 2);
}

function renderLists(d) {
  const rated = (d.efficiency && d.efficiency.rated_wh_per_km) || 150;
  const recent = d.driving.recent_trips || [];
  lastRenderedTrips = recent;
  lastDiagContext = {
    build: (document.getElementById("build-info") || {}).textContent || null,
    usable_capacity_kwh: d.vehicle && d.vehicle.usable_capacity_kwh,
    capacity_source: d.vehicle && d.vehicle.capacity_source,
  };
  const trips = recent
    .map((t, i) => {
      const when = t.end_time
        ? `${tripWhen(t.start_time)} → ${tripEnd(t.start_time, t.end_time)}`
        : tripWhen(t.start_time);
      // Only show "max" when a live mid-drive reading actually beat the average
      // (otherwise max is just floored to the average and reads as duplicate).
      const speed = t.avg_speed_kmh
        ? ` · avg ${t.avg_speed_kmh}${t.max_speed_kmh > t.avg_speed_kmh ? " · max " + t.max_speed_kmh : ""} km/h`
        : "";
      const score = t.eco_score != null
        ? `<span class="trip-score tone-${scoreTone(t.eco_score)}">${t.eco_score}</span>` : "";
      // The gross energy and Wh/km only. There used to be a "less
      // climate/idle" figure beside them — gross minus the overheads we
      // model — and it is not shown any more: what a trip actually cost is
      // the number that matters, and the subtraction was the least reliable
      // thing on the row. Audited against the car's own energy breakdown
      // across nine trips it ran within about +/-16% on evening and morning
      // drives but 35-45% low on hot daytime ones, where the cabin is being
      // pulled down from a soak we do not model at all. A figure that good
      // in some conditions and that wrong in others, sitting next to
      // measurements, reads as if it were one.
      //
      // driving_wh_per_km is still computed and still feeds eco_score; only
      // the display of it has gone.
      const kwh = t.energy_kwh != null ? ` · ${t.energy_kwh} kWh` : "";
      const whkm = t.wh_per_km != null ? ` · ${t.wh_per_km} Wh/km` : "";
      const soc = t.soc_used_pct != null ? ` · ${fmt(t.soc_used_pct, 1)}% battery` : "";
      // Cost blank means the charge-layer history couldn't price this trip
      // (every charge on record was already used up by earlier trips with
      // no new charge since — see driving_analysis.layered_trip_costs).
      // Self-hosted only (needs a real trip id to persist an override
      // against): offer a manual entry instead of just showing nothing.
      // A manually-priced trip keeps a tap-to-edit ✎ so it can be corrected
      // or cleared back to automatic.
      const canEditCost = t.id != null && !tripSelectMode && !STATIC_MODE;
      // Zero is a real answer, not a missing one — it means a free charge
      // supplied this trip's energy. Say "Free" the way the charge list
      // already does, so it can't be misread as an unpriced trip.
      const costFigure = t.cost === 0 ? "Free" : `${d.currency} ${fmt(t.cost, 2)}`;
      // A trip spanning the end of one charge draws from two layers, so its
      // cost is a blend of two rates. Spell that out when it happens — a
      // single number nobody can reconcile against either charge is exactly
      // what makes a cost figure untrustworthy.
      const parts = t.cost_parts || [];
      const costSplit = parts.length > 1
        ? ` <span class="cost-split" title="This trip spanned the end of one charge, so its energy was priced across both">(${
            parts.map((p) => `${fmt(p.kwh, 2)} kWh ${
              p.rate === 0 ? "free" : "@ " + d.currency + " " + fmt(p.rate, 2)}`).join(" + ")})</span>`
        : "";
      const cost = t.cost != null
        ? ` · ${costFigure}${costSplit}` +
          (t.cost_source === "manual" && canEditCost
            ? `<button class="trip-cost-edit" data-trip-id="${t.id}" data-cost="${t.cost}" title="Tap to correct or clear this manually-entered cost">✎</button>`
            : "")
        : canEditCost
        ? ` · <button class="trip-cost-edit" data-trip-id="${t.id}" data-cost="" title="No charge history covers this trip yet — tap to enter its cost">+ cost</button>`
        : "";
      // Live directions link when the trip's raw endpoints were stored.
      const mapLink = t.map_url
        ? ` <a class="trip-map" href="${t.map_url}" target="_blank" rel="noopener" title="Open route in Google Maps">🗺</a>`
        : "";
      // "Name this place" pins: turn a trip's own start/end coords into a
      // reusable geofence (self-hosted only — needs real coords + a place
      // to persist against). A route like "12 Main St, George Town → Home"
      // reads as start → end, so the two pins sit either side of the arrow.
      const routeParts = t.route ? t.route.split(" → ").map(h) : [];
      const pin = (coords) => coords && !STATIC_MODE
        ? `<button class="place-pin" data-coords="${coords}" title="Name this place">📍</button>` : "";
      const routeHtml = t.route
        ? `${routeParts[0] || ""}${pin(t.start_coords)} → ${routeParts.slice(1).join(" → ")}${pin(t.end_coords)}`
        : "";
      // Data-quality badge: silent when the trip's figures are a real
      // measurement (the expected default); a small marker only when they're
      // a fallback estimate or genuinely unavailable, so a glance at the list
      // shows which trips to trust at face value.
      const dq = t.data_quality === "estimated"
        ? `<span class="dq-badge dq-estimated" title="Idle wasn't live-tracked for this trip — Wh/km uses a speed-based estimate, not a measured stop">≈</span>`
        : t.data_quality === "incomplete"
        ? `<span class="dq-badge dq-incomplete" title="No valid energy reading for this trip (a range-reading gap) — efficiency figures are unavailable">✕</span>`
        : "";
      // Trip ID under the score, so a row can be matched to its JSON, the
      // compare output or a car screenshot without copying anything first.
      const tripId = t.id != null ? `<span class="trip-id" title="Trip ID">#${t.id}</span>` : "";
      const distFlag = t.distance_flag
        ? `<span class="dq-badge dq-warn" title="Logged distance is shorter than the straight-line distance between this trip's own start/end points — likely an odometer or GPS glitch">⚠</span>`
        : "";
      // In select mode, a checkbox precedes each trip (self-hosted only).
      const check = tripSelectMode && t.id != null
        ? `<input type="checkbox" class="trip-check" value="${t.id}" aria-label="Select trip" />` : "";
      const condId = `cond-why-${i}`;
      // The driving matrix's own code for this trip, ahead of the plain-
      // language tag: they come from two different tests (see
      // driving_analysis.drive_mode vs _trip_conditions) and can disagree,
      // so the code says which matrix row this trip's numbers landed in
      // before the sentence describes what the drive looked like.
      const modeTag = t.matrix_mode ? `<b class="trip-cond-mode">${t.matrix_mode}</b> · ` : "";
      // Wh/km against this car's own history of trips in the SAME mode — a
      // second verdict beside the mode, not part of it (see
      // driving_analysis.efficiency_band).
      const effTag = t.efficiency_band
        ? ` · <span class="trip-eff trip-eff-${t.efficiency_band}">${t.efficiency_band}</span>` : "";
      const cond = t.conditions
        ? `<span class="trip-cond">🚦 ${modeTag}${t.conditions}${effTag}` +
          `<button class="info-btn" data-info="${condId}">!</button></span>` +
          `<span id="${condId}" class="info-pop hidden">${tripConditionWhy(t)}</span>`
        : "";
      // Work/personal category: a tap cycles untagged -> work -> personal ->
      // untagged. Self-hosted only (needs a real trip id to persist against).
      const tagChip = t.id != null && !tripSelectMode
        ? `<button class="trip-tag trip-tag-${t.tag || "none"}" data-trip-id="${t.id}" data-tag="${t.tag || ""}" title="Tap to set work/personal">` +
          `${t.tag === "work" ? "💼 Work" : t.tag === "personal" ? "🏠 Personal" : "+ tag"}</button>`
        : "";
      // Fix trip time: for a no-signal park/departure the sync-time estimate
      // still got wrong (self-hosted only — needs a real trip id to persist
      // against, and a live backend to save to).
      const editBtn = t.id != null && !tripSelectMode && !STATIC_MODE
        ? `<button class="trip-edit" data-trip-id="${t.id}" data-start="${t.start_time || ""}" ` +
          `data-end="${t.end_time || ""}" data-route="${(t.route || "").replace(/"/g, "&quot;")}" ` +
          `title="Fix start/end time">✎</button>`
        : "";
      // Copy this trip's raw figures + boundary instrumentation, for checking
      // one trip against the car's own display without reading the whole
      // /api/summary payload on a phone. Index-based because the object can't
      // travel through the HTML string (see lastRenderedTrips).
      const spotId = t.id != null && lastData && lastData.park_photos_by_trip && lastData.park_photos_by_trip[t.id];
      const spotBtn = spotId && !tripSelectMode
        ? `<button class="trip-edit" data-spot-open="${spotId}" title="Photo of where the car was parked">📷</button>` : "";
      const diagBtn = !tripSelectMode
        ? `<button class="trip-diag" data-trip-idx="${i}" ` +
          `title="Copy this trip's diagnostics">⧉</button>`
        : "";
      // The trip in depth: speed, power, Wh/km, battery, moving and waiting.
      const diveBtn = t.id != null && !tripSelectMode && !STATIC_MODE
        ? `<button class="trip-dive" data-trip-dive="${t.id}" title="Deep dive: charts and averages for this trip">📈</button>` : "";
      // Parked gap right before this trip, if it was long enough and
      // charge-free to count as vampire/standby drain (see
      // driving_analysis.vampire_drain()) — its own slim row rather than
      // crowding the trip's own meta line, since it happened *before* the
      // trip, not during it.
      const vb = t.vampire_before;
      const vampireNote = vb
        ? `<li class="vampire-note">🔋 Parked ${fmt(vb.hours, 0)} h · lost ${fmt(vb.pct, 1)}% (${fmt(vb.kwh, 1)} kWh) standby</li>`
        : "";
      return `${vampireNote}<li class="trip${tripSelectMode ? " selectable" : ""}">` +
        `<span class="trip-head">${check}${score || tripId ? `<span class="trip-badge">${score}${tripId}</span>` : ""}${dq}${distFlag}<span class="trip-route">${when}${t.route ? "<br>" + routeHtml : ""}${mapLink}</span></span>` +
        `<span class="trip-meta">${t.distance_km} km · ${t.duration_min} min${speed}${kwh}${whkm}${soc}${cost}${tagChip}${editBtn}${spotBtn}${diagBtn}${diveBtn}</span>${cond}</li>`;
    })
    .join("");
  const list = document.getElementById("recentTrips");
  list.innerHTML = trips || '<li class="empty">No trips in this window</li>';
  wireInfoButtons(list);
  wireTagChips(list);
  wirePlacePins(list);
  wireTripEditButtons(list);
  wireTripDiagButtons(list);
  wireTripCostButtons(list);
  // "Show more": every window (including since-charge) caps recent_trips
  // at 5 by default now — "current drive" is the only exception, always
  // just the one trip (see driving_analysis.analyze()'s recent_trips_limit),
  // so total_drives can never exceed what's shown there.
  const showMoreBtn = document.getElementById("show-more-trips");
  if (showMoreBtn) {
    const capped = document.getElementById("range").value !== "drive";
    const hasMore = capped && d.driving.total_drives > recent.length;
    showMoreBtn.classList.toggle("hidden", !hasMore);
    if (hasMore) {
      const remaining = d.driving.total_drives - recent.length;
      showMoreBtn.textContent = `Show ${Math.min(5, remaining)} more (${remaining} left)`;
    }
  }
  // Only offer the trip tools when there's a real (self-hosted) DB behind them.
  const tools = document.getElementById("trip-tools");
  if (tools) tools.classList.toggle("hidden", STATIC_MODE || !recent.some((t) => t.id != null));
  updateDeleteSelectedLabel();

  // Per-tag totals ("work" vs "personal" vs untagged), shown only once
  // something's actually been tagged.
  const byTag = d.driving.by_tag;
  const tagSummary = document.getElementById("tag-summary");
  if (tagSummary) {
    if (byTag) {
      const label = (k) => (k === "work" ? "💼 Work" : k === "personal" ? "🏠 Personal" : "Untagged");
      tagSummary.innerHTML = Object.entries(byTag).map(([k, v]) =>
        `<span>${label(k)}: ${v.distance_km} km` +
        `${v.cost != null ? ` · ${d.currency} ${fmt(v.cost, 2)}` : ""}</span>`).join("");
      tagSummary.style.display = "";
    } else {
      tagSummary.style.display = "none";
    }
  }

  const routes = (d.driving.top_routes || [])
    .map(([r, c]) => `<li><span>${r}</span><span class="count">${c}×</span></li>`).join("");
  document.getElementById("topRoutes").innerHTML =
    routes || '<li class="empty">No repeated routes yet</li>';

  // Cost of direction. Elevation is the one line in the car's own energy
  // breakdown this app doesn't model, and the only one that reverses when you
  // drive a route backwards — so the gap between a route's two directions is
  // the handle we have on it, measured from this car rather than looked up.
  // Shown, never applied: on a commute the two directions also differ in
  // traffic, which is why each row carries both speeds and an uncontrolled
  // row is marked rather than dropped.
  const dirWrap = document.getElementById("route-direction");
  if (dirWrap) {
    const pairs = (d.driving && d.driving.route_asymmetry) || [];
    dirWrap.style.display = pairs.length ? "" : "none";
    if (pairs.length) {
      document.getElementById("routeDirection").innerHTML = pairs.map((p) => {
        // The row names whichever direction costs more, so its own count and
        // speed have to lead too — reading "Office → Home" beside the
        // Home → Office trip count would be a plain misstatement.
        const flipped = p.delta_wh_per_km < 0;
        const costlier = flipped ? p.reverse_route : p.route;
        const hi = flipped ? p.back : p.out;
        const lo = flipped ? p.out : p.back;
        const gap = Math.abs(p.delta_wh_per_km);
        const speeds = p.speed_gap_kmh != null
          ? ` · ${fmt(hi.avg_speed_kmh)} vs ${fmt(lo.avg_speed_kmh)} km/h` : "";
        return `<li class="${p.comparable ? "" : "uncontrolled"}">
          <span class="dir-route">${costlier}</span>
          <span class="dir-meta">+${fmt(gap, 1)} Wh/km vs the way back · ${
            hi.n}&times; / ${lo.n}&times;${speeds}${
            p.comparable ? "" : " · speeds differ, may be traffic"}</span></li>`;
      }).join("");
      const anyUncontrolled = pairs.some((p) => !p.comparable);
      document.getElementById("route-direction-note").textContent = anyUncontrolled
        ? "Routes driven both ways. Most of a like-for-like gap is elevation — but where the two directions were driven at different speeds, traffic can't be told apart from terrain here."
        : "Routes driven both ways. Drag, climate and accessories cost the same each way, so what's left is mostly elevation.";
    }
  }

  const chargesEl = document.getElementById("recentCharges");
  if (chargesEl) {
    const recentCharges = d.charging.recent_charges || [];
    // The window's own boundary charge (e.g. "since charge") is otherwise
    // invisible below — it ended right at the window's start, so it's
    // excluded from recent_charges by definition. Pin it atop the list
    // instead of a separate card, skipping it when the list already has it
    // anywhere (recent_charges sorts by start time, last_charge by end
    // time, so "already included" isn't guaranteed to mean "first row").
    const lc = d.last_charge;
    const pinned = lc && !recentCharges.some((c) => c.id === lc.id) ? [lc] : [];
    const allCharges = [...pinned, ...recentCharges];
    lastRenderedCharges = allCharges;
    const rows = allCharges.map((c, i) => chargeRowHtml(c, d.currency, i)).join("");
    chargesEl.innerHTML = rows || '<li class="empty">No charging sessions in this window</li>';
    wireEditRateButtons(chargesEl);
    wireChargerProfileButtons(chargesEl);
    wireRenameLocButtons(chargesEl);
    wireChargeDiagButtons(chargesEl);
    // Only offer the charge tools when there's a real (self-hosted) DB behind them.
    const chargeTools = document.getElementById("charge-tools");
    if (chargeTools) {
      chargeTools.classList.toggle("hidden", STATIC_MODE || !allCharges.some((c) => c.id != null));
    }
    updateDeleteSelectedChargesLabel();
  }
}

// TNB residential Time-of-Use, all-in per-kWh (energy + network + capacity
// charges; excludes the flat monthly retail charge and ICPT surcharge,
// which aren't assignable to one session) — weekday 2pm-10pm is peak,
// everything else (incl. all of Sat/Sun/public holidays) is off-peak, same
// shape as tariff.price_at() server-side. A quick-fill suggestion, not an
// authoritative bill calculation — Home still lets you adjust before saving.
// Cached /api/pricing-prefs response (Public/Home/Office x AC/DC rates +
// default source) — fetched once by loadPricingPrefs(), read by both the
// Recent Charges row buttons and the Rates modal. Falls back to the same
// defaults the backend seeds a fresh install with, so the buttons still
// show a sane number before the first fetch resolves.
let pricingPrefs = null;
// Saved Home charger profile ({name, kind, rate} or null) and how many past
// sessions it would tag - /api/charger-profile. Drives the "DC at Home" hint.
let chargerProfile = null;
let chargerProfilePast = 0;
const PRICING_PREFS_FALLBACK = {
  rates: { public_ac: 1.10, public_dc: 1.40, home_ac: 0.90, home_dc: 1.13, office_ac: 0.57, office_dc: 0.57 },
  default_source: "home",
  updated_at: null,
};

const DEFAULT_SOURCE_ICONS = { public: "🌐", home: "🏠", office: "🏢" };
const DEFAULT_SOURCE_ORDER = ["public", "home", "office"];

// Reflects the current default source on the quick-switch button beside the
// Recent Charges title — called after every fetch/save of pricingPrefs so
// it never drifts from what the Rates modal (or this same button) last set.
function renderDefaultSourceBtn() {
  const btn = document.getElementById("btn-default-source");
  if (!btn) return;
  const source = (pricingPrefs || PRICING_PREFS_FALLBACK).default_source || "public";
  btn.textContent = DEFAULT_SOURCE_ICONS[source];
  const label = source.charAt(0).toUpperCase() + source.slice(1);
  btn.title = `Default source for new charges: ${label} — tap to change`;
}

async function loadPricingPrefs() {
  if (STATIC_MODE) return;
  try {
    pricingPrefs = await (await fetch("/api/pricing-prefs")).json();
  } catch (e) { /* keep whatever's cached; callers fall back below */ }
  renderDefaultSourceBtn();
  await loadChargerProfile();
}

async function loadChargerProfile() {
  if (STATIC_MODE) return;
  try {
    const r = await (await fetch("/api/charger-profile")).json();
    chargerProfile = r.profile || null;
    chargerProfilePast = r.past_count || 0;
  } catch (e) { /* hint just stays off */ }
}

// Quick-switch button beside "Recent Charges": tap to cycle Public → Home →
// Office as the default source, without opening the Rates modal — same
// effect as its ★ toggles, just one tap away from where you'd notice a
// mispriced session.
function setupDefaultSourceButton() {
  const btn = document.getElementById("btn-default-source");
  if (!btn) return;
  btn.classList.remove("hidden");
  renderDefaultSourceBtn();
  btn.addEventListener("click", async () => {
    if (!pricingPrefs) await loadPricingPrefs();
    const prefs = pricingPrefs || PRICING_PREFS_FALLBACK;
    const current = prefs.default_source || "public";
    const next = DEFAULT_SOURCE_ORDER[(DEFAULT_SOURCE_ORDER.indexOf(current) + 1) % DEFAULT_SOURCE_ORDER.length];
    try {
      const resp = await fetch("/api/pricing-prefs", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rates: prefs.rates, default_source: next }),
      });
      if (!resp.ok) throw new Error((await resp.json()).detail || "Failed");
      pricingPrefs = await resp.json();
      renderDefaultSourceBtn();
    } catch (e) { /* leave the button showing the last-known source */ }
  });
}

function quickRate(source, chargeType) {
  const rates = (pricingPrefs || PRICING_PREFS_FALLBACK).rates;
  return rates[`${source}_${chargeType === "DC" ? "dc" : "ac"}`];
}

// Icon + label for each of the four things a charge can be priced as. The
// three presets (Public/Home/Office) come with a configured rate; "Others"
// covers everything else — a promo, a one-off price, or just marking the
// session Free — and replaces what used to be a separate ✎ button, folded
// into the same row of icons instead of sitting apart from them.
const SOURCE_META = {
  public: ["🌐", "Public"],
  home: ["🏠", "Home"],
  office: ["🏢", "Office"],
  other: ["🏷️", "Others"],
};

// Which of Public/Home/Office/Others this session is currently priced
// against — a read-only indicator so the row's four source buttons double
// as a "this is a Home/Office/Public/Others session" selector, not just a
// set of suggestions. Prefers the backend's persisted c.source (set when
// the charge was first priced, and updated whenever one of the four
// buttons is used to fix one) so picking a different source and saving
// moves the highlight there right away. Falls back to guessing from
// location text only for a charge that predates that column — location
// doesn't drift the way a saved rate does, so that's still better than
// comparing against today's configured numbers.
function matchedSource(c) {
  if (c.is_free) return null;
  if (c.source) return c.source;
  const loc = (c.location || "").toLowerCase();
  if (loc.includes("office")) return "office";
  if (loc.includes("home")) return "home";
  return "public";
}

// Text destined for a double-quoted HTML attribute that has to survive the
// round trip back out through dataset — & before " so an ampersand in a
// place name ("Shell & Go") doesn't come back as an entity.
function attr(text) {
  return String(text == null ? "" : text).replace(/&/g, "&amp;").replace(/"/g, "&quot;");
}

// One Recent Charges row — shared by the pinned "last charge" entry and
// every session in charging.recent_charges, so both look and behave
// identically (same buttons) instead of two different formats.
function chargeRowHtml(c, currency, idx) {
  const when = `${tripWhen(c.start_time)} → ${tripEnd(c.start_time, c.end_time)}`;
  // Stored as "Tesla" (the car's own word, and what places remember); shown
  // as SuC on DC, the owner's name for a Supercharger.
  const net = c.charge_type === "DC" && c.charger_network === "Tesla" ? "SuC" : c.charger_network;
  const kind = net ? `${c.charge_type} · ${net}` : c.charge_type;
  const loc = c.location ? `${c.location} · ${kind}` : kind;
  // A saved charger profile (the condo's chargers) keeps the place
  // label as it was and adds a tag. A DC session at Home with no profile
  // saved yet gets a one-tap hint instead.
  let locHtml = h(loc);
  if (c.charger_profile) {
    const why = c.charge_type === "DC" ? "Condo charger, priced at your Home DC rate"
      : "Condo charger, priced at your Home AC rate";
    locHtml += ` <span class="charge-profile-tag" title="${why}">` +
      `${h("🅿️ " + c.charger_profile)}</span>`;
  }
  const kwh = `${fmt(c.energy_added_kwh, 1)} kWh`;
  const soc = c.start_soc != null && c.end_soc != null
    ? ` · ${fmt(c.start_soc)}% → ${fmt(c.end_soc)}%` : "";
  const cost = c.is_free ? "Free" : `${currency} ${fmt(c.cost, 2)}`;
  const rate = !c.is_free && c.rate_per_kwh != null ? ` (${fmt(c.rate_per_kwh, 2)}/kWh)` : "";
  // The kWh it was priced on, when that differs from what the car added.
  const billedNote = !c.is_free && c.payable_kwh
    ? ` · ${c.billed_kwh ? "billed" : "est. billed"} ${fmt(c.payable_kwh, 1)} kWh` : "";
  // In select mode, a checkbox precedes each charge (self-hosted only) and
  // the pricing buttons step aside — same trade as the trip list's own
  // select mode, so a stray tap can't fire a price edit while deleting.
  const check = chargeSelectMode && c.id != null
    ? `<input type="checkbox" class="charge-check" value="${c.id}" aria-label="Select charge" />` : "";
  let buttons = "";
  // Rename this session's location — sits on the name line it edits, right
  // after "<place> · AC/DC", rather than down among the pricing buttons.
  // The geocoder that named it had no way to tell a charger from the shop
  // beside it, and names nothing at all when it can't resolve the
  // coordinates. Carries the *stored* label (location_raw) as well as the
  // displayed one, since a charge showing a name inferred from a nearby
  // trip has no label of its own to bulk-match other sessions against.
  let renameBtn = "";
  if (!STATIC_MODE && c.id != null && !chargeSelectMode) {
    const escLoc = attr(loc);
    const rawLoc = c.location_raw != null ? c.location_raw : (c.location || "");
    renameBtn = ` <button class="charge-rename-btn" data-rename-charge-id="${c.id}" ` +
      `data-loc-raw="${attr(rawLoc)}" data-loc-shown="${attr(c.location || "")}" ` +
      `title="Rename this charging location">✏️</button>`;
    // A home/office DC charger is unusual but real (an EVSE, a workplace fast
    // charger), so these apply to both types, not just AC. Whichever one
    // matches the session's current price is highlighted in bold color;
    // click any of the four to switch it (Others opens with the session's
    // own current rate and Free state, for a fully custom fix).
    const active = matchedSource(c);
    for (const source of ["public", "home", "office", "other"]) {
      const [icon, label] = SOURCE_META[source];
      const isOther = source === "other";
      const r = isOther ? (c.rate_per_kwh ?? "") : quickRate(source, c.charge_type);
      const title = isOther
        ? "Custom rate, or mark this session Free"
        : `${label} rate (${fmt(r, 2)}/kWh) — edit in Rates`;
      const sel = active === source ? " selected" : "";
      buttons += ` <button class="quick-rate-btn${sel}" data-charge-id="${c.id}" ` +
        `data-loc="${escLoc}" data-kwh="${c.energy_added_kwh}" data-quick-rate="${r}" ` +
        `data-source="${source}" data-is-free="${c.is_free}" data-start-time="${c.start_time}" ` +
        `data-billed="${c.billed_kwh || ""}" data-payable="${c.payable_kwh || ""}" data-type="${c.charge_type}" ` +
        `data-network="${c.charger_network || ""}" ` +
        `title="${title}">${icon}</button>`;
    }
  }
  let profileHint = "";
  const atHome = c.source === "home" || /\bhome\b/i.test(c.location || "");
  if (!STATIC_MODE && c.id != null && !chargeSelectMode && !chargerProfile &&
      c.charge_type === "DC" && atHome && !c.charger_profile) {
    profileHint = `<span class="charge-profile-hint">DC at Home: is this a public charger? ` +
      `<button class="charge-profile-save" data-charge-id="${c.id}">Save as condo charger</button></span>`;
  }
  // Copy this session's raw figures for checking against the car's own
  // screen or a charger receipt — same tool as a trip's own ⧉, and needs no
  // id (an old row with none still has fields worth copying).
  const diagBtn = !chargeSelectMode
    ? `<button class="charge-diag" data-charge-idx="${idx}" ` +
      `title="Copy this charge's diagnostics">⧉</button>`
    : "";
  return `<li class="charge${chargeSelectMode && c.id != null ? " selectable" : ""}">` +
    `<span class="charge-main">${check}<span class="charge-loc">${locHtml}${renameBtn}</span>` +
    `<span class="charge-when">${when}</span></span>` +
    `<span class="charge-figs">${kwh}${soc} · ${cost}${rate}${billedNote}${buttons}${diagBtn}</span>` +
    `${profileHint}</li>`;
}

// TNB residential Time-of-Use, all-in per-kWh (energy + network + capacity
// charges; excludes the flat monthly retail charge and ICPT surcharge,
// which aren't assignable to one session) — weekday 2pm-10pm is peak,
// everything else (incl. all of Sat/Sun/public holidays) is off-peak.
// Parses the year/month/day/hour directly out of the naive "local time"
// string instead of `new Date(startTimeIso)`, since the timestamp has no
// timezone offset — letting the browser interpret it in *its own* zone
// would shift which hour (and sometimes which day) counts as peak whenever
// the phone checking this isn't in Malaysia's timezone.
const TNB_TOU_PEAK_RATE = 0.46;
const TNB_TOU_OFFPEAK_RATE = 0.42;
function tnbTouRate(startTimeIso) {
  const m = String(startTimeIso).match(/(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
  if (!m) return null;
  const [, y, mo, d, h] = m;
  const day = new Date(+y, +mo - 1, +d).getDay();   // 0=Sun..6=Sat
  const isWeekday = day >= 1 && day <= 5;
  const isPeak = isWeekday && +h >= 14 && +h < 22;
  return isPeak ? TNB_TOU_PEAK_RATE : TNB_TOU_OFFPEAK_RATE;
}

function openEditChargeModal(chargeId, loc, kwh, rate, isFree, source, startTime, billed, payable, type, network) {
  const form = document.getElementById("edit-charge-form");
  form.dataset.chargeId = chargeId;
  form.dataset.network = network || "";
  const netSel = document.getElementById("edit-charge-network");
  const netOpts = type === "DC"
    ? [["", "Not set"], ["Tesla", "Tesla Supercharger (SuC)"], ["CCS", "CCS"], ["CHAdeMO", "CHAdeMO"], ["GB", "GB"]]
    : [["", "Not set"], ["TDC", "Tesla Destination Charger (TDC)"]];
  netSel.innerHTML = netOpts.map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
  netSel.value = netOpts.some(([v]) => v === (network || "")) ? (network || "") : "";
  // Compared on save against what is SHOWN, so a label this list does not
  // offer (an AC session the car itself called Tesla) is not cleared by a
  // save that never touched the select.
  form.dataset.network = netSel.value;
  document.getElementById("edit-charge-network-hint").textContent =
    `Later ${type === "DC" ? "DC" : "AC"} sessions at this place use the same label.`;
  document.getElementById("edit-charge-network-row").classList.remove("hidden");
  // Which source (public/home/office/other) this edit is attributed to, so
  // the row's selected-icon indicator follows the pick as soon as this is
  // saved, instead of only reacting to location text.
  form.dataset.source = source;
  form.dataset.startTime = startTime || "";
  const [icon, label] = SOURCE_META[source] || SOURCE_META.other;
  document.getElementById("edit-charge-title").textContent = `${icon} Fix charging cost — ${label}`;
  const freeCb = document.getElementById("edit-charge-free");
  const rateInput = document.getElementById("edit-charge-rate");
  const touRow = document.getElementById("edit-charge-tou-row");
  const touCb = document.getElementById("edit-charge-tou");
  freeCb.checked = isFree;
  rateInput.value = isFree ? "" : (rate ?? "");
  rateInput.disabled = isFree;
  touCb.checked = false;
  touRow.classList.toggle("hidden", source !== "home");
  document.getElementById("edit-charge-summary").textContent = `${loc} — ${kwh} kWh`;
  // Billed kWh: the receipt's figure when told; otherwise a hint of what
  // the estimate is (AC: the car's figure plus the loss).
  const billedInput = document.getElementById("edit-charge-billed");
  billedInput.value = billed ? String(billed) : "";
  billedInput.placeholder = payable ? String(payable) : "";
  document.getElementById("edit-charge-billed-row").classList.toggle("hidden", isFree);
  document.getElementById("edit-charge-billed-hint").textContent = billed
    ? "From your receipt."
    : (type === "DC" ? `Blank = the car's figure plus the DC loss learned from your receipts${payable ? ` (${payable} kWh)` : ""}.` : `Blank = estimate${payable ? ` (${payable} kWh)` : ""}: the car's figure plus the AC charging loss.`);
  setStatus(document.getElementById("edit-charge-status"), "", "");
  openModal("edit-charge-modal");
}

// One toggle button per source (🌐/🏠/🏢/🏷️) on a Recent Charges row opens
// the same "Fix charging cost" modal, covering both ways a session's cost
// can be wrong: mark it free (FOC, e.g. a Tesla Destination Charger) or
// supply its actual RM/kWh rate. Public/Home/Office pre-fill their
// configured rate; Others (🏷️) pre-fills the session's own current rate
// and Free state, for a fully custom fix. Ticking Free disables the rate
// field, same interaction as the Add Historical Charge form's own toggle.
function wireEditRateButtons(root) {
  root.querySelectorAll(".quick-rate-btn[data-charge-id]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const isOther = btn.dataset.source === "other";
      openEditChargeModal(btn.dataset.chargeId, btn.dataset.loc, btn.dataset.kwh,
        btn.dataset.quickRate, isOther && btn.dataset.isFree === "true", btn.dataset.source,
        btn.dataset.startTime, btn.dataset.billed, btn.dataset.payable, btn.dataset.type,
        btn.dataset.network);
    });
  });
}

// "Save as condo charger" - one tap on a DC-at-Home card. The tapped
// session supplies the default rate; every other past session is left alone
// until "Apply to past charges" (here offered right after, and in Rates).
function wireChargerProfileButtons(root) {
  root.querySelectorAll(".charge-profile-save[data-charge-id]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      btn.disabled = true;
      try {
        const resp = await fetch("/api/charger-profile", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ charge_id: +btn.dataset.chargeId }),
        });
        if (!resp.ok) throw new Error((await resp.json()).detail || "Failed");
        const r = await resp.json();
        chargerProfile = r.profile; chargerProfilePast = r.past_count || 0;
        if (chargerProfilePast > 0) await applyChargerProfileToPast();
        load();
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "Couldn't save - try again";
      }
    });
  });
}

// Previews how many past sessions would be tagged, then asks. Each is priced
// at the Home rate for its type; energy, SoC, kWh and location never change.
async function applyChargerProfileToPast() {
  const post = (confirm) => fetch("/api/charger-profile/apply-past", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ confirm }),
  });
  const pv = await (await post(false)).json();
  if (!pv.count) return { count: 0, applied: false };
  if (!window.confirm(`Tag ${pv.count} past charge${pv.count === 1 ? "" : "s"} at Home as ` +
      `"${chargerProfile.name}"?\n\nOne priced as anything other than Home (such as an earlier ` +
      `condo DC rate) is re-priced at today's Home rate for its type; the rest keep their cost.`)) {
    return { count: pv.count, applied: false };
  }
  const done = await (await post(true)).json();
  chargerProfilePast = 0;
  return { count: done.count, applied: true };
}

// The ✏️ button on a Recent Charges row. `rawLoc` is what the row stores,
// `shownLoc` what it displays — the same string for most sessions, but a
// charge with no label of its own shows one inferred from a nearby trip,
// and there's nothing to bulk-match on in that case, so the "rename every
// session here" option is only offered when a stored label exists.
function openRenameChargeModal(chargeId, rawLoc, shownLoc) {
  const form = document.getElementById("edit-charge-loc-form");
  form.dataset.chargeId = chargeId;
  const allRow = document.getElementById("edit-charge-loc-all-row");
  const allCb = document.getElementById("edit-charge-loc-all");
  document.getElementById("edit-charge-loc-name").value = rawLoc || shownLoc || "";
  document.getElementById("edit-charge-loc-summary").textContent = rawLoc
    ? `Currently: ${rawLoc}`
    : `No location recorded${shownLoc ? ` (shown as "${shownLoc}", inferred from a nearby trip)` : ""}`;
  allRow.classList.toggle("hidden", !rawLoc);
  allCb.checked = !!rawLoc;
  document.getElementById("edit-charge-loc-all-label").textContent =
    `Rename every session recorded as "${rawLoc}" too`;
  setStatus(document.getElementById("edit-charge-loc-status"), "", "");
  openModal("edit-charge-loc-modal");
}

function wireRenameLocButtons(root) {
  root.querySelectorAll("[data-rename-charge-id]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openRenameChargeModal(btn.dataset.renameChargeId, btn.dataset.locRaw,
        btn.dataset.locShown);
    });
  });
}

function setupRenameChargeModal() {
  const form = document.getElementById("edit-charge-loc-form");
  if (!form) return;
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const statusEl = document.getElementById("edit-charge-loc-status");
    const name = document.getElementById("edit-charge-loc-name").value.trim();
    if (!name) {
      setStatus(statusEl, "Enter a location name.", "err");
      return;
    }
    const allRow = document.getElementById("edit-charge-loc-all-row");
    const applyAll = !allRow.classList.contains("hidden")
      && document.getElementById("edit-charge-loc-all").checked;
    try {
      const resp = await fetch("/api/charges/edit-location", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: +form.dataset.chargeId, location: name, apply_all: applyAll }),
      });
      if (!resp.ok) throw new Error((await resp.json()).detail || "Failed");
      closeModal("edit-charge-loc-modal");
      load();   // refresh the list (and the by-location charging card) at once
    } catch (err) {
      setStatus(statusEl, err.message, "err");
    }
  });
}

function setupEditChargeModal() {
  const form = document.getElementById("edit-charge-form");
  if (!form) return;
  const freeCb = document.getElementById("edit-charge-free");
  const rateInput = document.getElementById("edit-charge-rate");
  const touCb = document.getElementById("edit-charge-tou");
  freeCb.addEventListener("change", (e) => {
    rateInput.disabled = e.target.checked;
    if (e.target.checked) {
      rateInput.value = "";
      touCb.checked = false;   // free and a computed rate are mutually exclusive
    }
  });
  // Fills the rate box from TNB's Time-of-Use tariff at this charge's own
  // start time — a suggestion like the 🌐/🏠/🏢 quick-rate buttons, not a
  // lock: the field stays editable, and unticking just leaves the number
  // as-is rather than reverting it.
  touCb.addEventListener("change", (e) => {
    if (!e.target.checked) return;
    const touRate = tnbTouRate(form.dataset.startTime);
    if (touRate == null) return;
    freeCb.checked = false;
    rateInput.disabled = false;
    rateInput.value = touRate.toFixed(2);
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const statusEl = document.getElementById("edit-charge-status");
    const isFree = freeCb.checked;
    let rate = 0;
    if (!isFree) {
      rate = parseFloat(rateInput.value);
      if (!Number.isFinite(rate) || rate < 0) {
        setStatus(statusEl, "Enter a rate of 0 or more, or tick Free.", "err");
        return;
      }
    }
    try {
      const resp = await fetch("/api/charges/edit-rate", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: +form.dataset.chargeId, price_per_kwh: rate, source: form.dataset.source || "",
          billed_kwh: document.getElementById("edit-charge-billed").value.trim(),
        }),
      });
      if (!resp.ok) throw new Error((await resp.json()).detail || "Failed");
      const network = document.getElementById("edit-charge-network").value;
      if (!document.getElementById("edit-charge-network-row").classList.contains("hidden")
          && network !== (form.dataset.network || "")) {
        const q = new URLSearchParams({ charge_id: form.dataset.chargeId, network, apply: "true" });
        const r2 = await fetch(`/api/set-charger-network?${q}`, { method: "POST" });
        if (!r2.ok) throw new Error((await r2.json()).detail || "Saving the charger failed");
      }
      closeModal("edit-charge-modal");
      load();   // refresh KPIs/lists so the corrected cost shows immediately
    } catch (err) {
      setStatus(statusEl, err.message, "err");
    }
  });
}

// "Rates" page: set Public/Home/Office AC & DC rates and the default source
// new charges fall back to when their location doesn't auto-match Home/Office.
// The driving matrix. Rendered rather than dumped, because the finding is an
// ORDERING — the per-km and per-hour columns rank the same conditions in
// opposite directions — and a reader should not have to sort two columns in
// their head to see it.
// The always-visible half: the total, and each condition as one line.
//
// Deliberately not a small copy of the table. The table's job is comparison —
// five columns, two orderings that reverse each other — and shrinking that
// gives something too dense to read at a glance and too thin to compare with.
// The summary answers one question, "where did the battery go", and leaves the
// comparing to the panel underneath.
function renderMatrixSummary(d) {
  const box = document.getElementById("matrix-summary");
  if (!box) return;
  const num = (v, dp) => (v == null ? "—" : Number(v).toFixed(dp));
  const t = d.totals || {};
  const modes = d.modes || [];
  const parked = (d.parked || []).find((p) => p.code === "PK");
  const w = d.window || {};

  // One bar per condition, widths in proportion to energy — so the row that
  // cost the most is the widest thing on screen. Parked is in here too: it is
  // a share of the same battery, and leaving it out of the picture is how it
  // stayed invisible for so long.
  const bars = [
    ...modes.filter((m) => m.pct).map((m) => ({
      code: m.code, name: m.name, pct: m.pct,
      detail: `${num(m.wh_per_km, 0)} Wh/km · ${num(m.km, 0)} km · ${num(m.kwh, 1)} kWh`,
    })),
    ...(parked && parked.pct ? [{
      code: "PK", name: parked.name, pct: parked.pct, parked: true,
      detail: `${num(parked.hours, 0)} h over ${parked.gaps} park${parked.gaps === 1 ? "" : "s"} · ${num(parked.kwh, 1)} kWh`,
    }] : []),
  ];
  const top = Math.max(...bars.map((b) => b.pct), 0.01);

  // The same split the expanded table's total block used to carry alone,
  // moved up beside the headline % so it reads without opening the
  // disclosure. "Driving" and "parking" name the two things a reader
  // actually asks about, rather than "moving" and "standing still", which
  // described the odometer rather than the point of looking.
  const kwhFoot = t.kwh != null
    ? `<div class="mx-sum-foot">${num(t.kwh, 1)} kWh — ${num(t.driving_kwh, 1)} driving,
         ${num(t.parked_kwh, 1)} parking (${num(t.parked_share_kwh_pct, 1)}% of the energy)</div>`
    : "";
  // This total is a bottom-up sum of individual trips and parked gaps;
  // Battery Used is anchored to the pack's actual current SoC reading. The
  // two normally agree closely but aren't forced to — see battery_used_pct
  // in routes.py for why not — so the gap is reported here rather than left
  // for a reader to notice as an unexplained difference between two cards.
  // Only present for a since-charge window with a real current SoC reading.
  const battFoot = t.battery_used_pct != null
    ? `<div class="mx-sum-foot">${battVsCard(t)}</div>`
    : "";
  box.innerHTML = `
    <div class="mx-sum-head">
      <span class="mx-sum-num">${num(t.pct, 1)}<span class="mx-sum-pc">%</span></span>
      <span class="mx-sum-lab">of the battery<br>over ${num(t.hours, 0)} h${
        w.days ? `, ${w.days} days` : ""}</span>
    </div>
    ${kwhFoot}
    ${battFoot}
    ${bars.length ? `<div class="mx-bars">${bars.map((b) => `
      <div class="mx-bar${b.parked ? " is-parked" : ""}">
        <span class="mx-bar-code">${/^[A-Z]{4}$/.test(b.code) ? `${b.code.slice(0, 2)}<br>${b.code.slice(2)}` : b.code}</span>
        <span class="mx-bar-track"><span class="mx-bar-fill" style="width:${Math.max(b.pct / top * 100, 2)}%"></span></span>
        <span class="mx-bar-pct">${num(b.pct, 1)}%</span>
      </div>
      <div class="mx-bar-sub">${b.name} · ${b.detail}</div>`).join("")}</div>`
      : `<p class="modal-sub">No trips in this window yet.</p>`}`;
}

// Range = capacity ÷ (baseline × road × traffic × environment × style). The
// server fits the multipliers (driving_analysis.range_model); this only lays
// out the factor table and the range grid it produced.
function renderRangeModel(m) {
  const box = document.getElementById("range-model");
  if (!box) return;
  if (!m || !m.available) {
    box.innerHTML = `<p class="modal-sub">Not enough trips yet — ${(m && m.why) || "no fit"}.</p>`;
    return;
  }
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const names = { road: "Road", traffic: "Traffic", env: "Temperature" };
  const sign = (v) => (v > 0 ? `+${v}` : `${v}`);
  const factorRows = Object.entries(m.factors).map(([k, levels]) => levels.map((l) => `
      <tr>
        <td>${names[k]} · <strong>${esc(l.level)}</strong></td>
        <td>${l.reference ? `<span class="mx-sub">reference</span>` : `${sign(l.pct)}%${l.pm_pct != null ? `<span class="mx-sub">±${l.pm_pct}</span>` : ""}`}</td>
        <td>${l.trips}</td>
      </tr>`).join("")).join("");
  const s = m.style;
  const ref = m.reference;
  const pct = (x) => sign(Math.round((x - 1) * 1000) / 10);
  const cells = m.grid.map((g) => `
      <tr>
        <td>${esc(g.road)} · ${esc(g.traffic)} · ${esc(g.env)}<span class="mx-sub">${g.wh_per_km} Wh/km</span></td>
        <td><strong>${g.range_km ?? "—"}</strong><span class="mx-sub">${g.range_inefficient_km ?? "—"}–${g.range_efficient_km ?? "—"}</span></td>
        <td>${g.trips ? `${g.trips}<span class="mx-sub">${g.measured_wh_per_km} Wh/km</span>` : `<span class="mx-sub">estimated</span>`}</td>
      </tr>`).join("");
  box.innerHTML = `
    <p class="modal-sub">Baseline (${esc(ref.road)} · ${esc(ref.traffic)} traffic · ${esc(ref.env)}):
      <strong>${m.baseline_wh_per_km} Wh/km</strong> ≈ ${m.baseline_range_km} km, fitted from ${m.trips} trips
      (±${m.fit_error_pct}% per trip).</p>
    <table class="rm-table"><thead><tr><th>Factor</th><th>Cost</th><th>Trips</th></tr></thead>
      <tbody>${factorRows}
      <tr><td>Your driving · <strong>efficient / inefficient</strong></td>
        <td>${pct(s.efficient)}% / ${pct(s.inefficient)}%</td><td><span class="mx-sub">${s.spread_pct}% spread</span></td></tr>
      </tbody></table>
    <table class="rm-table"><thead><tr><th>Conditions</th><th>Range km<span class="mx-sub">worst–best day</span></th><th>Your trips</th></tr></thead>
      <tbody>${cells}</tbody></table>`;
}

// How the window's trips reconcile with the rows: every trip is in exactly
// one row or named here as left out, so the count matches Recent Trips.
function matrixTripLine(d) {
  const inRows = (d.modes || []).reduce((n, m) => n + (m.trips || 0), 0);
  const total = d.trips_in_window ?? inRows;
  const out = [];
  if (d.no_energy_trips) out.push(`${d.no_energy_trips} with no plausible energy reading`);
  if (d.unclassified_trips) out.push(`${d.unclassified_trips} with no duration, distance or peak speed to sort by`);
  return `${total} trip(s) in this window, ${inRows} in the rows above`
    + (out.length ? ` — left out: ${out.join(", ")}.` : ".");
}

function renderMatrix(d) {
  const box = document.getElementById("matrix-body");
  if (!box) return;
  const modes = d.modes || [];
  const parked = d.parked || [];
  // Gated on whether there is ANYTHING to say, which since the parked rows
  // became a measured sum is no longer the same as whether a rate was fitted.
  // Checking p.kw here would blank the whole table on a window that has a
  // perfectly good parked percentage and no rate yet — which is every short
  // window, and exactly the state a new install is in.
  const anyParked = parked.some((p) => p.kw != null || p.pct != null);
  if (!modes.length && !anyParked) {
    box.innerHTML =
      `<p class="modal-sub">Nothing to show yet. ${matrixTripLine(d)}</p>`;
    return;
  }
  const num = (v, dp) => (v == null ? "—" : Number(v).toFixed(dp));
  // Share of the window, on every row. This is what puts driving and parked on
  // one footing: not "what does an hour of this cost" but "how much of my month
  // was this, and how much of my energy went to it".
  const share = (r) => {
    const bits = [];
    if (r.share_hours_pct != null) bits.push(`${num(r.share_hours_pct, 1)}% of hours`);
    if (r.share_kwh_pct != null) bits.push(`${num(r.share_kwh_pct, 1)}% of kWh`);
    return bits.length ? ` · ${bits.join(" · ")}` : "";
  };
  const rows = modes.map((m) => `
      <tr>
        <td class="mx-code">${m.code}</td>
        <td class="mx-name">${m.name}<span class="mx-sub">${m.trips} trip${m.trips === 1 ? "" : "s"} · ${num(m.km, 1)} km · ${num(m.hours, 1)} h · ${num(m.pct, 2)}% of the battery · avg ${num(m.avg_speed_kmh, 0)} / max ${num(m.max_speed_kmh, 0)} km/h${m.constancy != null ? ` (${num(m.constancy, 2)})` : ""} · ${num(m.idle_share_pct, 0)}% idle · ${num(m.out_temp_c, 1)}°C · ${num(m.share_km_pct, 1)}% of km, ${num(m.share_drive_kwh_pct, 1)}% of driving kWh${share(m)}</span></td>
        <td>${num(m.wh_per_km, 1)}<span class="mx-rank">#${m.rank_per_km ?? "—"}</span></td>
        <td>${num(m.kw, 2)}<span class="mx-rank">#${m.rank_per_hour ?? "—"}</span></td>
        <td>${num(m.kwh, 2)}</td>
        <td>${m.range_km ?? "—"}</td>
        <td>${num(m.km_per_pct, 1)}</td>
      </tr>`).join("");
  // A parked row's sub-line depends on what its rate IS, and the server says
  // so rather than leaving this to guess from the sign: a total gets the "5%
  // lasts" form, an increment cannot have one — it is a share of the total
  // above it, so what it owes the reader is its share, not a lifetime.
  // PK = ID + SE, so the sub-lines say what each row IS rather than repeating
  // a rate three times. basis comes from the server: a total gets the "5%
  // lasts" form, a residual cannot have one — it is a part of the row above it,
  // so what it owes the reader is its share and the hours behind it.
  const pkKw = (parked.find((p) => p.code === "PK") || {}).kw || 0;
  // Hours to whatever precision they actually have. A 6.6-minute park printed
  // as "0 h" was how a nonsense rate got to look like a reading of nothing.
  const dur = (h) => (h >= 10 ? `${num(h, 0)} h`
    : h >= 1 ? `${num(h, 1)} h`
    : `${Math.round(h * 60)} min`);
  const hrs = (p) => (p.hours ? ` · ${dur(p.hours)} over ${p.gaps} park${p.gaps === 1 ? "" : "s"}` : "");
  // Parked energy is the deep-sleep rate projected onto every parked hour, and
  // the fitted hours are a subset of those. Saying so on the row is the
  // difference between a measurement and an estimate that looks like one.
  // How much of a parked rate is the gauge's own resolution, and what the
  // six-hour deep-sleep fit says for comparison. The gap between them is the
  // awake premium — what a car draws in the first minutes of a stop over what
  // it settles to — and it only became visible once short parks were pooled.
  const proj = (p) => {
    const bits = [];
    if (p.noise_kw) bits.push(`±${num(p.noise_kw, 3)} kW from 1% gauge steps`);
    if (p.deep_sleep_kw) bits.push(`${num(p.deep_sleep_kw, 3)} kW once properly asleep`);
    return bits.length ? ` · ${bits.join(" · ")}` : "";
  };
  const parkSub = (p) => {
    // A parked row always has something to say now, because the percent is
    // measured. The old version led with why the RATE was missing, which read
    // as "nothing to report" when the actual answer was sitting right there.
    if (p.pct != null) {
      const bits = [`${num(p.pct, 2)}% of the battery over ${dur(p.hours)} in ${p.gaps} park${p.gaps === 1 ? "" : "s"}`];
      // Sentry is on or off; a park nothing recorded is a gap in what the app
      // SAW, not a third state. So it widens this row rather than getting one.
      if (p.pct_max != null && p.pct_max > p.pct) {
        bits.push(`up to ${num(p.pct_max, 2)}% if the ${num(p.unattributed_pct, 2)}% in unread parks was all this one`);
      }
      if (p.pct_noise) bits.push(`±${num(p.pct_noise, 2)}% of that is 1% gauge steps`);
      if (p.kw == null && p.measured_kw) bits.push(`${num(p.measured_kw, 3)} kW across those hours`);
      else if (p.kw == null && p.kw_noise) bits.push(`too few hours for a rate — 1% steps alone would show ±${num(p.kw_noise, 3)} kW here`);
      if (p.why && p.kw == null) bits.push(`no general rate yet — ${p.why}`);
      // Which parks could not be attributed, and what was seen near them — the
      // difference between old parks ageing out of the window and new ones
      // still going unread. Hung on PK, because that is whose hours they are.
      if (p.unread && p.unread.length) {
        // The newest few only. The whole list is in the payload for anything
        // that wants it, but a dozen of these on a phone buries the row's own
        // figures under a wall of text — and the question they answer is
        // always about the RECENT ones, which is why they arrive newest first.
        const SHOW = 3;
        const shown = p.unread.slice(0, SHOW).map((u) => {
          const n = u.nearest || {};
          const near = n.before
            ? `nearest reading ${n.before.sec < 120 ? `${n.before.sec}s` : `${Math.round(n.before.sec / 60)} min`} before`
            : "nothing recorded before it";
          return `${u.at.replace("T", " ")}, ${dur(u.hours)} (${near})`;
        });
        const more = p.unread.length - shown.length;
        bits.push(`${p.unread.length} park${p.unread.length === 1 ? "" : "s"} nothing recorded a Sentry state for — ` +
          shown.join("; ") + (more > 0 ? `; and ${more} more` : ""));
      }
      if (p.deep_sleep_kw) bits.push(`${num(p.deep_sleep_kw, 3)} kW once properly asleep`);
      return bits.join(" · ");
    }
    if (p.kw == null) {
      // The server says WHY, in the row's own terms. It used to be one dash
      // and one guess, which told a dashboard showing 1,182 parked hours that
      // it had "not enough parked history".
      const why = p.why || (p.basis === "residual"
        ? "needs parks both with and without Sentry to separate"
        : "not enough parked history to fit");
      // Which hours were ELIGIBLE for THIS row, where that is narrower than
      // the parked total. A row with 1182 parked hours and none of them in the
      // right Sentry state looks like a bug until it says that is what
      // happened. PK has no narrower set, so it says nothing extra.
      const state = p.hours_state != null && p.hours_state !== p.hours
        ? ` · ${num(p.hours_state, 0)} h of it in this state`
        : "";
      return `${why}${hrs(p)}${state}`;
    }
    if (p.basis !== "residual") {
      return `${num(p.pct_per_day, 2)}%/day · 5% lasts ${p.days_to_5pct} days${hrs(p)}${share(p)}${proj(p)}`;
    }
    // A residual can come out at or below zero, and the row still shows the
    // number — but calling that "x% of PK" would dress a failed separation up
    // as a finding.
    if (p.kw <= 0) return `armed and unarmed parks don't separate yet${hrs(p)}`;
    const ofPk = pkKw ? ` · ${num((p.kw / pkKw) * 100, 0)}% of PK` : "";
    const armed = p.armed_kw ? ` · ${num(p.armed_kw, 3)} kW per armed hour` : "";
    return `${num(p.pct_per_day, 2)}%/day${ofPk}${armed}${hrs(p)}${proj(p)}`;
  };
  // The percent IS the answer for a parked row — how much of the battery this
  // window's parking ate — so it goes where Wh/km sits on a driving row rather
  // than being buried in the sub-line. It is a measured sum, always present,
  // where the kW beside it is a fit that can refuse.
  const park = parked.map((p) => `
      <tr class="mx-parked">
        <td class="mx-code">${p.code}</td>
        <td class="mx-name">${h(p.name)}<span class="mx-sub">${parkSub(p)}</span></td>
        <td>${p.pct == null ? "—"
          : p.pct_max != null && p.pct_max > p.pct
            ? `${num(p.pct, 1)}–${num(p.pct_max, 1)}%`
            : `${num(p.pct, 1)}%${p.pct_noise ? `<span class="mx-rank">±${num(p.pct_noise, 1)}</span>` : ""}`}</td>
        <td>${num(p.kw ?? p.measured_kw, 3)}</td>
        <td>${num(p.kwh, 2)}</td>
        <td>—</td>
        <td>—</td>
      </tr>`).join("");
  // The window this answers for, which is no longer the one the page asked
  // for: the report starts where streamed history does, so a reader comparing
  // two of these needs to see which boundary bit.
  const w = d.window;
  // Phrased to follow "N days —" rather than "N days of", which read as
  // "0.8 days of since your last charge".
  const winSource = w && {
    telemetry: "streamed history, which is all there is",
    charge: "since your last charge, the same window as the cards above",
    boundary: "a boundary you drew",
    days: w && `the ${w.days_asked} requested`,
  }[w.limited_by];
  // Said out loud when the page asked to follow the dashboard and the data
  // could not reach that far back. Silence here is what made the matrix and
  // the Vampire Drain card look like they disagreed about the same trips.
  const winShort = w && w.asked_since_charge && w.limited_by !== "charge"
    ? " The charge is older than the streamed history, so this is all there is."
    : "";
  const win = w
    ? `${w.from.replace("T", " ")} to ${w.to.replace("T", " ")} — ${w.days} days,
       ${winSource}.${winShort}`
    : "";
  // Parked hours nothing could state a Sentry verdict for. They are in PK and
  // in neither ID nor the armed fit, so SE carries them — which makes SE an
  // upper bound, and that has to be visible rather than inferred.
  // Where the window went, stated once. The point of the kWh column is this
  // line: standing still is a share of the bill, and until now the table could
  // not say what share.
  const t = d.totals;
  const a = d.accounting;
  // The denominator is named, not left to be assumed: shares are of driving
  // plus parked, the two kinds of row in the table, so they sum to 100%.
  // Charging and the unmeasured edges are real hours and are reported apart
  // rather than diluted into a percentage nobody asked for.
  const aside = [];
  if (a && a.charging.hours) aside.push(`${num(a.charging.hours, 0)} h charging`);
  if (a && a.excluded.hours) aside.push(`${num(a.excluded.hours, 0)} h the odometer says the car moved through`);
  if (a && a.unbounded.hours) aside.push(`${num(a.unbounded.hours, 0)} h at the window's edges, unmeasured`);
  // What the rows do NOT add up to, said on the page. The rows hold only the
  // sortable trips, so without this line a reader who sums the kWh column gets
  // a number under the driving total with nothing to explain the difference.
  const left = [];
  if (t && t.unclassified_kwh) left.push(`${num(t.unclassified_kwh, 1)} kWh in trips that could not be sorted`);
  if (t && t.no_energy_kwh) left.push(`${num(t.no_energy_kwh, 1)} kWh in trips whose energy is not plausible per km`);
  // The headline, and it earns the room. This figure is what the whole table
  // is for — where the battery went — and it was set in the same muted footer
  // type as the baseline and the window, where it read as a footnote to the
  // rows rather than their sum.
  //
  // Built from the rows here rather than from the server's adds_up string, so
  // each term can be its own element and wrap sensibly on a phone. adds_up
  // stays in the payload for anything reading the API.
  const terms = [
    ...modes.filter((m) => m.pct).map((m) => ({ code: m.code, pct: m.pct })),
    ...(t && t.parked_pct ? [{ code: "PK", pct: t.parked_pct }] : []),
    ...(t && t.unclassified_pct ? [{ code: "unsorted", pct: t.unclassified_pct }] : []),
    ...(t && t.no_energy_pct ? [{ code: "implausible", pct: t.no_energy_pct }] : []),
  ];
  // Same gap-against-Battery-Used report as the collapsed summary card (see
  // renderMatrixSummary) — a reader who opened the full table gets the same
  // reconciliation, not just the headline.
  const battNote = t && t.battery_used_pct != null
    ? `<div class="mx-sub">${battVsCard(t)}</div>`
    : "";
  const totalBlock = t && t.pct
    ? `<div class="mx-total">
         <div class="mx-total-head">
           <span class="mx-total-num">${num(t.pct, 1)}<span class="mx-total-pc">%</span></span>
           <span class="mx-total-lab">of the battery<br>over ${num(t.hours, 0)} h</span>
         </div>
         <div class="mx-total-terms">
           ${terms.map((x, i) => `${i ? '<span class="mx-op">+</span>' : ""}
              <span class="mx-term"><b>${x.code}</b> ${num(x.pct, 2)}%</span>`).join("")}
         </div>
         ${battNote}
       </div>`
    : "";
  const tot = aside.length ? `Not priced at all: ${aside.join(", ")}.` : "";
  const ev = d.parked_evidence;
  // The unclassified parks have their own row now, so nothing here has to warn
  // that SE is an upper bound: SE is measured, and they are not inside it. What
  // is still worth saying is WHY there are any, since it is about what was
  // observed rather than about the car.
  const sh = a && a.parked && a.parked.short;
  const unknown = sh && sh.by_state && sh.by_state.unknown > 0
    ? `${num(sh.by_state.unknown, 0)} of the ${num(sh.hours, 0)} h spent in stops under ${num(sh.under_hours, 0)} h have no Sentry reading — a short stop often contains none, which is why ID and SE are shown as ranges rather than single figures.`
    : "";
  // The car's own Park tab, where one has been filed. It measures the same
  // three quantities by CAUSE and to 0.1%, so where it and the rows above
  // disagree it is the one to believe — and it was being stored with nowhere
  // to appear, which is its own kind of missing.
  const cp = d.car_park_screen;
  const carPark = cp ? `
    <div class="mx-carpark">
      <strong>The car's own Park screen</strong>
      <span class="mx-sub">since its last charge${cp.since_charge_h ? `, ${num(cp.since_charge_h, 1)} h` : ""} · read ${(cp.at || "").replace("T", " ")}</span>
      <table class="mx-table">
        <tbody>
          <tr><td class="mx-code">PK</td><td class="mx-name">Parked, all of it</td><td>${num(cp.pk_pct, 2)}%</td></tr>
          <tr><td class="mx-code">SE</td><td class="mx-name">Sentry Mode</td><td>${num(cp.se_pct, 2)}%</td></tr>
          <tr><td class="mx-code">ID</td><td class="mx-name">Everything else parked</td><td>${num(cp.id_pct, 2)}%</td></tr>
        </tbody>
      </table>
      <span class="mx-sub">${cp.implied_kw ? `${num(cp.implied_kw, 3)} kW across those hours. ` : ""}Measured by cause at 0.1%, where the rows above infer it from a 1% gauge across whole gaps — so this is the one to believe where they differ. It also splits SE better: the car charges Sentry with what Sentry drew, while a gap can only show the total drop.</span>
    </div>` : "";
  box.innerHTML = `
    ${totalBlock}
    <div class="mx-scroll">
      <table class="mx-table">
        <thead><tr>
          <th></th><th>Condition</th><th>Wh/km<br><span class="mx-sub">%batt parked</span></th><th>kW</th><th>kWh</th><th>Range</th><th>km/1%</th>
        </tr></thead>
        <tbody>${rows}${park}</tbody>
      </table>
    </div>
    ${carPark}
    <p class="modal-sub mx-foot">
      ${tot}
      ${win}
      Baseline ${d.baseline_range_km ?? "—"} km at the car's rated consumption.
      ${matrixTripLine(d)}
      ${d.context ? `${d.context.climate}, ${d.context.region}.` : ""}
      ${unknown}
    </p>`;
}

// One row per trip: the same classification the aggregate table ran, kept
// visible per journey rather than only summed. The aggregate answers "what
// does Heavy City cost overall" — this answers "why was THIS trip Heavy
// City", which is the question a reader actually holds a memory to check
// against. Newest first, as the endpoint already orders them.
function renderMatrixTrips(d) {
  const box = document.getElementById("matrix-trips");
  if (!box) return;
  const rows = d && d.rows || [];
  if (!rows.length) {
    box.innerHTML = `<p class="modal-sub">No trips in this window yet.</p>`;
    return;
  }
  const num = (v, dp) => (v == null ? "—" : Number(v).toFixed(dp));
  const splitLine = (r) => {
    const codes = Object.keys(r.split || {});
    if (codes.length < 2) return "";
    const parts = codes.map((c) => {
      const s = r.split[c];
      return `${c} ${num(s.km, 1)} km @ ${s.wh_per_km != null ? num(s.wh_per_km, 0) : "—"} Wh/km`;
    });
    return ` · split across the trip: ${parts.join(", ")}`;
  };
  const html = rows.map((r) => `
      <tr${r.counted === false ? ' class="mx-parked"' : ""}>
        <td class="mx-code">${r.mode ?? "—"}</td>
        <td class="mx-name">${(r.at || "").replace("T", " ")} — ${h(r.route || "?")}
          <span class="mx-sub">${num(r.km, 1)} km · ${num(r.min, 0)} min ·
            avg ${num(r.avg_kmh, 0)} / max ${num(r.max_kmh, 0)} km/h${
              r.constancy != null ? ` (${num(r.constancy, 2)})` : ""} ·
            idle ${r.idle_share != null ? `${Math.round(r.idle_share * 100)}%` : "—"}${
              r.stops ? ` over ${r.stops} stop${r.stops === 1 ? "" : "s"}` : ""}
            ${r.why ? ` · ${r.why}` : ""}${splitLine(r)}
            ${r.counted === false ? " · not counted in the totals above" : ""}
            ${r.profiled === false ? " · no speed profile — pre-telemetry or a poll" : ""}
          </span></td>
        <td>${num(r.wh_per_km, 0)}</td>
      </tr>`).join("");
  box.innerHTML = `
    <div class="mx-scroll">
      <table class="mx-table">
        <thead><tr><th></th><th>Trip</th><th>Wh/km</th></tr></thead>
        <tbody>${html}</tbody>
      </table>
    </div>
    <p class="modal-sub mx-foot">${rows.length} trip${rows.length === 1 ? "" : "s"} in this window, newest first.</p>`;
}

// The glossary the report carries with it. Rendered from the payload rather
// than written into the page, so a code and its meaning cannot drift apart.
function renderGlossary(defs) {
  const box = document.getElementById("matrix-glossary");
  if (!box) return;
  if (!defs) { box.innerHTML = ""; return; }
  const modes = (defs.modes || []).map((m) => `
      <dt><span class="mx-code">${m.code}</span> ${m.name}</dt>
      <dd>${m.means}</dd>`).join("");
  const cols = (defs.columns || []).map((c) => `
      <dt>${c.name}</dt><dd>${c.means}</dd>`).join("");
  box.innerHTML = `
    <details class="matrix-gloss">
      <summary>What these names mean</summary>
      ${defs.constancy ? `<p class="modal-sub">${defs.constancy}</p>` : ""}
      <p class="modal-sub">${defs.how_sorted || ""}</p>
      <dl class="mx-defs">${modes}</dl>
      <dl class="mx-defs">${cols}</dl>
      ${defs.adds_up ? `<p class="modal-sub">${defs.adds_up}</p>` : ""}
    </details>`;
}

// The matrix lives on the dashboard now rather than behind a button. It
// answers "where did my battery go", which is the question this page exists
// for — so a summary is always on screen and the full table is one tap away.
//
// The name stays setupMatrixModal because the thing it wires up did not change
// when the markup moved: the same element IDs, the same three forms, the same
// render. Only where it is mounted and when it loads are different.
// The dashboard's window as query parameters. One reader for the selector, so
// the matrix asks for the same stretch the cards above it are answering for —
// they used to differ silently, and both report a parked figure in percent of
// the same pack, which is not a difference a reader can see.
//
// "Current drive" is deliberately not passed down. A matrix over one trip has
// one driving row and no parked ones at all (the parked rows need 24 hours of
// six-hour-plus parks before they will report anything), so narrowing to it
// empties the card rather than answering a narrower question.
function matrixWindowQuery() {
  const raw = document.getElementById("range");
  const v = raw ? raw.value : "charge";
  if (v === "charge") return "days=90&since_charge=1";
  if (v === "drive" || v === "custom") return "days=90";
  const days = +v;
  return isFinite(days) && days >= 1 ? `days=${days}` : "days=90";
}

// The matrix total against the Battery Used figure the card on this page is
// actually showing, not a copy of it the matrix worked out for itself, which
// agreed by construction and so could never catch the two drifting apart.
let cardUsedPct = null;
function battVsCard(t) {
  const num = (v, dp) => (v == null ? "—" : Number(v).toFixed(dp));
  const card = cardUsedPct != null ? cardUsedPct : t.battery_used_pct;
  const gap = t.pct != null ? Math.round((t.pct - card) * 10) / 10 : t.battery_used_gap_pct;
  return `Battery Used card: ${num(card, 1)}% — ${
    Math.abs(gap) < 0.05 ? "matches this total"
      : `this total reads ${num(Math.abs(gap), 1)} pts ${gap > 0 ? "higher" : "lower"}`}`;
}

function setupMatrixModal() {
  const card = document.getElementById("matrix-card");
  const form = document.getElementById("matrix-form");
  if (!card || !form) return;
  const msg = document.getElementById("matrix-msg");
  const fields = {
    constant_ratio_min: document.getElementById("cut-constant"),
    slow_ratio_min: document.getElementById("cut-slow"),
    heavy_idle_share_max: document.getElementById("cut-heavyidle"),
    highway_max_kmh: document.getElementById("cut-hwmax"),
    highway_avg_kmh: document.getElementById("cut-hwavg"),
    fast_max_kmh: document.getElementById("cut-fastmax"),
    fast_avg_kmh: document.getElementById("cut-fastavg"),
    efficiency_weight: document.getElementById("cut-effweight"),
    heat_pct_per_c: document.getElementById("cut-heatpct"),
    sh_min_stops: document.getElementById("cut-shstops"),
    sh_crawl_share: document.getElementById("cut-shcrawl"),
    sh_idle_min: document.getElementById("cut-shidle"),
  };
  // Which days the table is showing. Held here rather than re-fetched per tab:
  // all three splits arrive in one payload, computed against one set of
  // thresholds, which is the point of computing them together.
  let latest = null;
  let split = "overall";

  function show(d) {
    latest = d;
    draw();
    renderMatrixSummary(d);
    renderRangeModel(d.range_model);
    renderGlossary(d.definitions);
    const t = d.thresholds || {};
    Object.entries(fields).forEach(([k, el]) => {
      if (el && t[k] != null) el.value = t[k];
    });
    // Show the boundary that is actually in force, so a narrowed report is
    // never a mystery — and so widening it back does not need remembering.
    const b = (d.window || {}).boundary;
    if (winTrips) winTrips.value = b && b.kind === "last_trips" ? winTrips.value : "";
    if (winFrom) winFrom.value = b && b.kind === "from" ? b.at.slice(0, 10) : "";
  }

  function draw() {
    if (!latest) return;
    // The splits carry only their own modes; everything else — thresholds,
    // baseline, parked rates, context — belongs to the whole report.
    const part = split === "overall" ? latest : (latest[split] || {});
    renderMatrix({ ...latest, ...part });
  }

  document.querySelectorAll(".mx-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      split = tab.dataset.split;
      document.querySelectorAll(".mx-tab").forEach(
        (t) => t.classList.toggle("is-on", t === tab));
      draw();
    });
  });

  // The per-trip table asks for exactly the window the aggregate did,
  // since_charge included, so it lists the same trips the rows are built from.
  async function reloadTrips() {
    const box = document.getElementById("matrix-trips");
    try {
      const r = await fetch(`/api/driving-matrix/trips?${matrixWindowQuery()}`);
      if (!r.ok) throw new Error("load failed");
      renderMatrixTrips(await r.json());
    } catch (e) {
      if (box) box.innerHTML = `<p class="modal-sub">Could not load recent trips.</p>`;
    }
  }
  // Loaded once with the dashboard rather than on a click. The summary is
  // visible without any interaction, so the fetch cannot wait for one — and
  // the card stays hidden until it succeeds, since an empty panel with a
  // heading reads as a broken feature rather than as one still loading.
  async function reload() {
    try {
      const r = await fetch(`/api/driving-matrix?${matrixWindowQuery()}`);
      if (!r.ok) throw new Error("load failed");
      show(await r.json());
      card.style.display = "";
      reloadTrips();
    } catch (e) {
      // Left hidden. Everything else on the page is independent of this, and
      // a failure here should cost this card and nothing else.
    }
  }
  // Re-read whenever the page's window changes, so the card never sits there
  // answering for a stretch the rest of the page has moved off.
  document.addEventListener("ta:window-changed", reload);
  // And after each summary load that saw different trips. Loading in parallel
  // with the summary read the trips a moment before the summary saved one
  // that ended out of signal: measured 10 Oct, trip 3188 (0.76 kWh) was on
  // the Battery Used card and missing from the matrix, 19.3% against 18.1%,
  // until the page was reloaded with another window.
  let summarySig = null;
  document.addEventListener("ta:summary-loaded", (e) => {
    const sig = e.detail && e.detail.sig;
    if (sig === summarySig) return;
    summarySig = sig;
    reload();
  });

  // How far back the report reaches. Its own form because it is a different
  // kind of change from the cut-points: those re-sort the same trips, this
  // changes which trips there are.
  const winForm = document.getElementById("matrix-window-form");
  const winMsg = document.getElementById("matrix-window-msg");
  const winTrips = document.getElementById("mw-trips");
  const winFrom = document.getElementById("mw-from");
  async function setWindow(body) {
    if (winMsg) winMsg.textContent = "Redrawing…";
    try {
      const r = await fetch("/api/driving-matrix/window", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const d = await r.json();
      if (!r.ok) {
        if (winMsg) winMsg.textContent = (d && d.detail) || "That didn't apply.";
        return;
      }
      show(d);
      reloadTrips();
      const w = d.window || {};
      // Said plainly, because a narrow window is what takes the parked rows
      // blank and that should not look like a bug.
      const park = (d.parked || []).some((p) => p.kw != null)
        ? ""
        : " The parked rows need 24 h of 6 h-plus parks, which this window may not carry.";
      if (winMsg) {
        winMsg.textContent = `Showing ${w.days} days, from ${(w.from || "").replace("T", " ")}.${park}`;
      }
    } catch (err) {
      if (winMsg) winMsg.textContent = "That didn't apply. Try again in a moment.";
    }
  }
  if (winForm) {
    winForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const body = {};
      if (winTrips && winTrips.value !== "") body.last_trips = Number(winTrips.value);
      else if (winFrom && winFrom.value !== "") body.from = winFrom.value;
      setWindow(body);
    });
  }
  const winClear = document.getElementById("mw-clear");
  if (winClear) {
    winClear.addEventListener("click", () => {
      if (winTrips) winTrips.value = "";
      if (winFrom) winFrom.value = "";
      setWindow({});
    });
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (msg) msg.textContent = "Redrawing…";
    const body = {};
    Object.entries(fields).forEach(([k, el]) => {
      if (el && el.value !== "") body[k] = Number(el.value);
    });
    try {
      const r = await fetch("/api/driving-matrix/thresholds", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const d = await r.json();
      if (!r.ok) {
        // The endpoint refuses with a reason — show the reason, not "failed".
        if (msg) msg.textContent = (d && d.detail) || "That didn't save.";
        return;
      }
      show(d);
      reloadTrips();
      if (msg) msg.textContent = "Saved. The table above is redrawn from the same trips.";
    } catch (err) {
      if (msg) msg.textContent = "That didn't save. Check the numbers and try again.";
    }
  });
}

function setupRatesModal() {
  const btn = document.getElementById("btn-rates");
  const form = document.getElementById("rates-form");
  if (!btn || !form) return;
  btn.classList.remove("hidden");

  const fields = {
    public_ac: document.getElementById("rate-public-ac"),
    public_dc: document.getElementById("rate-public-dc"),
    home_ac: document.getElementById("rate-home-ac"),
    home_dc: document.getElementById("rate-home-dc"),
    office_ac: document.getElementById("rate-office-ac"),
    office_dc: document.getElementById("rate-office-dc"),
  };
  const sourceInput = document.getElementById("rate-default-source");
  const starBtns = form.querySelectorAll(".default-star-btn");
  const statusEl = document.getElementById("rates-status");

  function setDefaultSource(source) {
    sourceInput.value = source;
    starBtns.forEach((s) => {
      const active = s.dataset.source === source;
      s.classList.toggle("selected", active);
      s.textContent = active ? "★" : "☆";
    });
  }
  starBtns.forEach((s) => s.addEventListener("click", () => setDefaultSource(s.dataset.source)));

  // No live TNB/public-charger rate feed exists to auto-refresh from (see
  // the link below the rates form), so this is a manual-review reminder
  // instead: when the numbers were last saved, standing in for a freshness
  // check the app can't actually perform on its own.
  function renderUpdatedNote(prefs) {
    const note = document.getElementById("rates-updated-note");
    if (!note) return;
    note.textContent = prefs.updated_at
      ? `Rates last updated: ${prefs.updated_at}`
      : "Rates have never been saved — showing built-in defaults.";
  }

  function populate() {
    const prefs = pricingPrefs || PRICING_PREFS_FALLBACK;
    for (const key in fields) fields[key].value = prefs.rates[key] ?? "";
    setDefaultSource(prefs.default_source || "public");
    renderUpdatedNote(prefs);
  }

  const cpInfo = document.getElementById("cp-info");
  const cpApply = document.getElementById("cp-apply");
  const cpRemove = document.getElementById("cp-remove");
  function renderProfile() {
    if (!cpInfo) return;
    if (!chargerProfile) {
      cpInfo.textContent = "None saved. Tap \u201cSave as condo charger\u201d on a DC charge at Home.";
    } else {
      cpInfo.textContent = `${chargerProfile.name} \u00b7 priced at your Home AC and DC rates. ` +
        `${chargerProfilePast} past charge${chargerProfilePast === 1 ? "" : "s"} to tag or re-price.`;
    }
    cpApply?.classList.toggle("hidden", !chargerProfile);
    cpRemove?.classList.toggle("hidden", !chargerProfile);
  }
  cpApply?.addEventListener("click", async () => {
    const res = await applyChargerProfileToPast();
    await loadChargerProfile();
    renderProfile();
    setStatus(statusEl, res.applied ? `Tagged ${res.count}.` : (res.count ? "" : "Nothing to tag."), "ok");
    if (res.applied) load();
  });
  cpRemove?.addEventListener("click", async () => {
    if (!window.confirm("Remove the charger profile? Sessions already tagged keep their tag.")) return;
    await fetch("/api/charger-profile", { method: "DELETE" });
    await loadChargerProfile();
    renderProfile();
    load();
  });

  btn.addEventListener("click", async () => {
    setStatus(statusEl, "", "");
    if (!pricingPrefs) await loadPricingPrefs();
    await loadChargerProfile();
    populate();
    renderProfile();
    openModal("rates-modal");
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const rates = {};
    for (const key in fields) {
      const v = parseFloat(fields[key].value);
      if (!Number.isFinite(v) || v < 0) {
        setStatus(statusEl, "Enter a rate of 0 or more for every field.", "err");
        return;
      }
      rates[key] = v;
    }
    try {
      const resp = await fetch("/api/pricing-prefs", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rates, default_source: sourceInput.value }),
      });
      if (!resp.ok) throw new Error((await resp.json()).detail || "Failed");
      pricingPrefs = await resp.json();
      renderDefaultSourceBtn();
      renderUpdatedNote(pricingPrefs);
      setStatus(statusEl, "Saved.", "ok");
      load();   // refresh Recent Charges so 🌐/🏠/🏢 suggestions reflect the new rates
    } catch (err) {
      setStatus(statusEl, err.message, "err");
    }
  });
}

// Degradation forecast line under the battery health figures. Shows a
// horizon to the 80%/70% milestones when a real decline is measurable;
// otherwise a plain reassuring note (holding steady / too early).
function forecastHtml(f) {
  if (!f) return "";
  if (!f.available) {
    return f.note ? `<div class="bat-line bat-forecast muted">🔮 ${f.note}</div>` : "";
  }
  const yr = (y) => y == null ? "—"
    : y <= 0 ? "already there"
    : y >= 40 ? "40+ yr"
    : `~${y} yr`;
  const rate = f.loss_pct_per_year != null ? ` (~${f.loss_pct_per_year}%/yr)` : "";
  return `<div class="bat-line bat-forecast">🔮 At the current trend${rate}:
    <strong>${yr(f.years_to_health_milestone)}</strong> to ${f.health_milestone_pct}% health,
    <strong>${yr(f.years_to_warranty_floor)}</strong> to the ${f.warranty_floor_pct}% warranty floor.
    <span class="muted">${f.note}</span></div>`;
}

// Pre-trip range planner. Pure client-side what-if using this car's own
// recent Wh/km, usable pack capacity and current SoC (all already in the
// payload). Kept in module scope so the input handlers can recompute.
let plannerCtx = null;
// Google's traffic prediction from the last destination lookup, keyed to the
// route+departure it was fetched for so a later edit of either discards it
// rather than pricing a different trip off a stale figure.
let plannerTraffic = null;
// The measured cost of the exact direction just looked up, when this route has
// been driven enough times. Held apart from plannerTraffic because it survives
// a change of departure time: traffic is about when, this is about where.
let plannerRoute = null;

// Your own measured Wh/km averaged over the hours a drive leaving at
// `departHHMM` would actually span — so a 5pm departure is priced from what
// peak-hour traffic really costs you, not a generic multiplier. Duration is
// estimated from your own average speed. Returns null when the departure is
// blank or none of the spanned hours have enough history to be meaningful.
function departureWhPerKm(departHHMM, km) {
  const ctx = plannerCtx || {};
  const byHour = ctx.efficiencyByHour || {};
  if (!departHHMM || !km) return null;
  const [h, m] = departHHMM.split(":").map(Number);
  if (!isFinite(h)) return null;
  const speed = ctx.avgSpeedKmh > 5 ? ctx.avgSpeedKmh : 40;
  const hours = Math.max(km / speed, 0.01);
  const start = h + (isFinite(m) ? m / 60 : 0);
  const samples = [];
  // Sample each clock hour the drive touches, wrapping past midnight.
  for (let t = Math.floor(start); t <= Math.floor(start + hours); t++) {
    const v = byHour[String(((t % 24) + 24) % 24)];
    if (v != null && isFinite(v) && v > 0) samples.push(v);
  }
  if (!samples.length) return null;
  const mean = samples.reduce((a, b) => a + b, 0) / samples.length;
  return { whPerKm: mean, hours: samples.length };
}

// Your own measured Wh/km for the speed regime a predicted traffic speed
// falls into. A lookup rather than a projection on purpose — consumption vs
// speed is U-shaped (stop-go and highway both cost more than a moderate
// cruise), so a linear slope extrapolated to a crawl points the wrong way.
// Null when that band has no energy-bearing trips to learn from.
function speedBandWhPerKm(kmh) {
  const bands = (plannerCtx && plannerCtx.efficiencyBySpeedBand) || {};
  const band = kmh < 30 ? "City (<30)"
    : kmh < 60 ? "Urban (30-60)"
    : kmh < 90 ? "Rural (60-90)" : "Highway (90+)";
  const v = bands[band];
  return v != null && isFinite(v) && v > 0 ? { whPerKm: v, band } : null;
}

function computePlan() {
  const out = document.getElementById("plan-result");
  if (!out || !plannerCtx) return;
  const { whPerKm, whPerKmMeasured, capacityKwh, currency, costPerKwh } = plannerCtx;
  const km = parseFloat(document.getElementById("plan-km").value);
  const soc = parseFloat(document.getElementById("plan-soc").value);
  const cond = parseFloat(document.getElementById("plan-cond").value) || 1.0;
  const manualWh = parseFloat(document.getElementById("plan-wh")?.value);
  const depart = document.getElementById("plan-depart")?.value || "";
  if (!isFinite(km) || km <= 0 || !isFinite(soc)) {
    out.innerHTML = `<div class="plan-hint">Enter a distance and starting charge to plan a drive.</div>`;
    return;
  }
  // Exactly ONE basis is ever used — they are alternatives, never combined,
  // because each already contains what the others would add:
  //
  //   entered Wh/km  you stated the figure outright
  //   traffic speed  your measured Wh/km for the speed Google predicts on
  //                  THIS route at this hour
  //   departure hour your measured Wh/km at that time of day, which already
  //                  contains that hour's typical traffic (those trips were
  //                  driven in it) — so stacking it on the traffic basis
  //                  would count the same jam twice
  //   overall        your lifetime average
  //
  // And the Conditions multiplier only ever modifies an *estimated average*.
  // It is a speed-character adjustment, so applying it to an entered figure
  // or to a speed-measured band would re-state something already in the
  // number. Rule: conditions adjusts a rough base, never an explicit or
  // speed-specific one.
  const byHour = departureWhPerKm(depart, km);
  const traffic = (plannerTraffic && plannerTraffic.depart === depart
    && Math.abs(plannerTraffic.km - km) < 0.6) ? plannerTraffic : null;
  // A traffic figure fetched for a different departure/route must not price
  // this one — but say so, or the estimate silently drops back to an average
  // and looks the same as one that never had traffic at all.
  const staleTraffic = !!plannerTraffic && !traffic;
  const bandWh = traffic ? speedBandWhPerKm(traffic.kmh) : null;
  // Same staleness rule as traffic: a figure fetched for a different route
  // must not price this one. Distance is the handle on "different route".
  const routeEff = (plannerRoute && Math.abs(plannerRoute.km - km) < 0.6)
    ? plannerRoute : null;
  let baseWh = whPerKm;
  // "approx" marks a basis averaged over routes that aren't this one — the
  // figure is a reasonable guess, not a measurement of this drive.
  let basis = whPerKmMeasured
    ? "your overall average across all routes"
    : "this car's rated figure — no measured drives in this window yet";
  let approx = true;
  let condApplies = true;
  if (isFinite(manualWh) && manualWh > 0) {
    baseWh = manualWh;
    basis = "the Wh/km you entered";
    approx = false;
    condApplies = false;   // you gave the number; don't silently scale it
  } else if (bandWh) {
    // Deliberately a measured lookup, not a slope projection: speed vs Wh/km
    // is U-shaped, so extrapolating a straight line down to a crawl predicts
    // *less* consumption when a jam actually costs more.
    baseWh = bandWh.whPerKm;
    // The Conditions options are speed-character adjustments ("Highway /
    // brisk", "Gentle / city") — exactly what this band already measures, so
    // applying them on top would count the same effect twice. Suppressed
    // here rather than silently multiplied; the Wh/km field is the escape
    // hatch for something genuinely extra like a heat wave.
    condApplies = false;
    approx = false;   // speed-specific to this route, not a route average
    basis = `traffic ~${Math.round(traffic.kmh)} km/h at ${depart} — your measured ${bandWh.band} figure`;
  } else if (routeEff) {
    // Below the traffic band, which knows what today looks like, but above
    // the departure-hour average, which knows the hour and not the road.
    // This is the only basis measured on the actual route in the actual
    // direction — and so the only one that carries its elevation, which
    // cancels out of anything pooling both ways.
    baseWh = routeEff.whPerKm;
    approx = false;
    basis = `this run to ${routeEff.label} — your measured figure over ${routeEff.n} trips`;
  } else if (byHour) {
    baseWh = byHour.whPerKm;
    basis = `your ${depart} driving (${byHour.hours} h of history, your usual routes)`;
  }
  const effWh = baseWh * (condApplies ? cond : 1.0);
  // Grey the selector out when it isn't being applied, so a stale "+15%" on
  // screen can't be read as part of the figure.
  const condEl = document.getElementById("plan-cond");
  if (condEl) {
    condEl.disabled = !condApplies;
    condEl.title = condApplies ? ""
      : "Not applied — the traffic-speed basis already measures this.";
  }
  const energyNeeded = km * effWh / 1000;                 // kWh
  const socNeeded = capacityKwh > 0 ? energyNeeded / capacityKwh * 100 : 0;
  const arrival = soc - socNeeded;
  // Usable range from the entered SoC at this efficiency.
  const rangeAvail = effWh > 0 ? (soc / 100 * capacityKwh) / effWh * 1000 : 0;
  const cost = costPerKwh ? energyNeeded * costPerKwh : null;

  // A 10-point arrival buffer is the "comfortable" line; below 0 you don't
  // make it at all.
  const cls = arrival < 0 ? "bad" : arrival < 10 ? "warn" : "good";
  const verdict = arrival < 0
    ? `Won't make it — about <strong>${fmt(km - rangeAvail, 0)} km short</strong>. Charge first.`
    : arrival < 10
    ? `Tight — you'd arrive on about <strong>${fmt(arrival, 0)}%</strong>. Leave a bigger buffer if you can.`
    : `You'd arrive with about <strong>${fmt(arrival, 0)}%</strong> to spare.`;

  out.innerHTML = `
    <div class="plan-verdict ${cls}">${verdict}</div>
    <div class="plan-grid">
      <div><span class="k">Needs</span><span class="v">${fmt(socNeeded, 0)}%${cost != null ? ` · ${currency} ${fmt(cost, 2)}` : ""}</span></div>
      <div><span class="k">Energy</span><span class="v">${fmt(energyNeeded, 1)} kWh</span></div>
      <div><span class="k">At</span><span class="v">${fmt(effWh, 0)} Wh/km</span></div>
      <div><span class="k">Range now</span><span class="v">~${fmt(rangeAvail, 0)} km</span></div>
    </div>
    <div class="plan-basis${approx ? " approx" : ""}">Based on ${basis}${
      condApplies && cond !== 1.0 ? ` × conditions` : ""}.${
      !condApplies && cond !== 1.0
        ? ` Conditions not applied — already in that figure.` : ""}${
      approx ? ` Averaged over other routes, so treat it as a rough guide.` : ""}${
      staleTraffic ? ` Departure changed — look the destination up again for traffic.` : ""}</div>`;
}

function renderPlanner(d) {
  const card = document.getElementById("planner-card");
  if (!card) return;
  const eff = d.efficiency || {};
  // Measured first, the car's rated figure as fallback — the window can be
  // legitimately empty (right after a charge, before the next drive) without
  // the planner being unusable. Which one is in play has to travel with it,
  // because the result line names its basis and "your overall average" would
  // be a plain untruth about a rated number.
  const measuredWh = eff.avg_efficiency_wh_per_km || 0;
  const whPerKm = measuredWh || eff.rated_wh_per_km || 0;
  const capacityKwh = (d.vehicle && d.vehicle.usable_capacity_kwh) || 0;
  // Can't plan without a personal efficiency basis and a pack size.
  if (!whPerKm || !capacityKwh) { card.style.display = "none"; return; }
  card.style.display = "";
  const bal = d.battery_balance || {};
  const lastCharge = d.last_charge || {};
  const costPerKwh = lastCharge.rate_per_kwh
    || (bal.charged_kwh && lastCharge.cost ? lastCharge.cost / lastCharge.charged_kwh : null);
  // efficiency_by_hour / avg speed feed the departure-time projection — your
  // own measured Wh/km per hour of day, rather than a generic traffic model.
  plannerCtx = {
    whPerKm, whPerKmMeasured: !!measuredWh,
    capacityKwh, currency: d.currency || "", costPerKwh,
    efficiencyByHour: (d.driving && d.driving.efficiency_by_hour) || {},
    avgSpeedKmh: (d.driving && d.driving.avg_speed_kmh) || 0,
    // Measured Wh/km per speed regime — what a predicted traffic speed is
    // priced against. NB deliberately not speed_efficiency_slope_wh_per_kmh:
    // that linear fit inverts when extrapolated to a crawl (see
    // speedBandWhPerKm).
    efficiencyBySpeedBand: (d.driving && d.driving.efficiency_by_speed_band) || {},
  };

  const socInput = document.getElementById("plan-soc");
  // Prefill start SoC with the current reading when known, but only if the
  // user hasn't already typed their own — recompute-on-reload shouldn't
  // clobber an in-progress what-if.
  if (socInput && !socInput.value && bal.current_soc_pct != null) {
    socInput.value = Math.round(bal.current_level_pct ?? bal.current_soc_pct);
  }
  computePlan();
}

// Wire the inputs once; computePlan reads live values each time.
document.addEventListener("input", (e) => {
  if (e.target && ["plan-km", "plan-soc", "plan-cond", "plan-wh", "plan-depart"].includes(e.target.id)) computePlan();
});
document.addEventListener("change", (e) => {
  if (e.target && ["plan-cond", "plan-depart"].includes(e.target.id)) computePlan();
});

// Destination lookup: geocode a typed place and fill the distance field from
// the driving distance (or a straight-line estimate) between the car's last
// parked spot and there.
async function lookupPlanDest() {
  const input = document.getElementById("plan-dest");
  const note = document.getElementById("plan-dest-note");
  const go = document.getElementById("plan-dest-go");
  const q = (input.value || "").trim();
  if (!q) { note.textContent = ""; return; }
  go.disabled = true; note.className = "plan-dest-note"; note.textContent = "Looking up…";
  try {
    // Pass the departure so Google can price traffic for this route at that
    // time — the one thing our own history can't know, since it averages over
    // every route driven at a given hour.
    const depart = document.getElementById("plan-depart")?.value || "";
    const res = await fetch(
      `/api/plan/route?to=${encodeURIComponent(q)}` +
      (depart ? `&depart=${encodeURIComponent(depart)}` : ""));
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail || "Couldn't look that up.");
    const kmField = document.getElementById("plan-km");
    kmField.value = body.km;
    // Keyed to this route+departure: a later edit of either invalidates it.
    plannerTraffic = body.traffic_kmh
      ? { kmh: body.traffic_kmh, depart, km: body.km } : null;
    // Keyed to the distance only, not the departure — what this direction
    // costs is a property of the road, not of when you leave.
    plannerRoute = body.route_wh_per_km
      ? { whPerKm: body.route_wh_per_km, n: body.route_trips,
          label: h(body.dest_label), km: body.km }
      : null;
    computePlan();
    const est = body.method === "driving" ? "driving distance" : "straight-line estimate";
    const traffic = plannerTraffic
      ? ` · traffic ~${Math.round(plannerTraffic.kmh)} km/h at ${depart}` : "";
    note.textContent =
      `${body.origin_label} → ${body.dest_label}: ${body.km} km (${est})${traffic}`;
  } catch (e) {
    note.className = "plan-dest-note err";
    note.textContent = "⚠️ " + e.message;
  } finally {
    go.disabled = false;
  }
}
document.addEventListener("click", (e) => {
  if (e.target && e.target.closest && e.target.closest("#plan-dest-go")) lookupPlanDest();
});
document.addEventListener("keydown", (e) => {
  if (e.target && e.target.id === "plan-dest" && e.key === "Enter") { e.preventDefault(); lookupPlanDest(); }
});

// Measured usable kWh against the same pack when new (VIN spec): a second
// reading of health beside the rated-range one, in kWh rather than km.
function capHtml(c) {
  if (!c) return "";
  return `<div class="bat-line">Capacity <strong>${fmt(c.measured_kwh, 1)} kWh</strong> ` +
    `of ${fmt(c.new_kwh, 1)} kWh when new: <strong>${fmt(c.health_pct, 1)}%</strong> ` +
    `(${fmt(c.degradation_pct, 1)}% degradation, ${c.source})</div>`;
}

function renderBattery(d) {
  const card = document.getElementById("battery-card");
  const body = document.getElementById("battery-body");
  if (!card || !body) return;
  const b = d.battery;
  const chg = d.charging || {};
  if (!b || (!b.available && !(b.n_readings > 0))) { card.style.display = "none"; return; }
  card.style.display = "";
  if (!b.available) {
    body.innerHTML = `<p class="bat-note">${b.note}</p>`;
    return;
  }
  const habits = chg.available
    ? `<div class="bat-line">Charging habits: avg target ${chg.avg_end_soc}% · ` +
      `${chg.full_charge_share_pct}% to 100% · DC ${chg.dc_energy_share_pct}% of energy</div>`
    : "";
  // Fleet benchmark: how this car's degradation compares to a typical pack
  // at the same mileage (rough aggregate-data yardstick, not per-VIN
  // precision — see fleet_degradation_pct's docstring). Hidden until an
  // odometer reading exists to anchor the comparison to.
  const fleet = b.vs_fleet_pct != null
    ? `<div class="bat-line">vs. typical pack at ${fmt(b.current_odo_km)} km ` +
      `(~${fmt(b.fleet_degradation_pct, 1)}% degradation): ` +
      `<strong class="${b.vs_fleet_pct <= 0 ? "tone-good" : "tone-bad"}">` +
      `${b.vs_fleet_pct > 0 ? "+" : ""}${fmt(b.vs_fleet_pct, 1)}pp` +
      `${b.vs_fleet_pct <= 0 ? " (better than typical)" : " (faster than typical)"}</strong></div>`
    : "";
  const healthCls = b.health_pct >= 90 ? "" : b.health_pct >= 80 ? " warn" : " bad";
  const ref = b.reference === "factory spec"
    ? `when-new spec ${b.reference_km} km`
    : `best seen ${b.baseline_full_range_km} km`;
  body.innerHTML = `
    <div class="bat-health${healthCls}">${b.health_pct}%
      <button id="batt-info-btn" class="info-btn"
        title="How is the 100% reference chosen?">!</button></div>
    <div id="batt-info" class="bat-info hidden">${battInfoHtml(d)}</div>
    <div class="bat-line">Estimated full range <strong>${b.est_full_range_km} km</strong>
      vs ${ref} (${b.degradation_pct}% degradation)</div>
    <div class="bat-line">Based on ${b.n_readings} readings · avg SoC ${b.avg_soc}% · lowest seen ${b.min_soc_seen}%</div>
    ${capHtml(b.capacity_health)}
    ${fleet}
    ${forecastHtml(b.forecast)}
    ${habits}`;
  const btn = document.getElementById("batt-info-btn");
  if (btn) btn.addEventListener("click", () =>
    document.getElementById("batt-info").classList.toggle("hidden"));

  // Health as a curve: monthly median projected full range. Needs at least
  // two plottable months to be a trend; hidden until then.
  const trendEl = document.getElementById("battTrendChart");
  const trend = b.trend || [];
  if (trendEl) {
    trendEl.style.display = trend.length >= 2 ? "" : "none";
    if (trend.length >= 2) {
      makeChart("battTrendChart", {
        type: "line",
        data: { labels: trend.map((p) => p.month), datasets: [{
          label: "km", data: trend.map((p) => p.full_range_km),
          borderColor: "#2dd4bf", borderWidth: 2.5, tension: .3,
          backgroundColor: (c) => vGradient(c.chart, "#2dd4bf", 0.22, 0), fill: true,
          pointRadius: (c) => c.dataIndex === c.dataset.data.length - 1 ? 4 : 2,
          pointBackgroundColor: "#2dd4bf", pointBorderColor: "#171b22", pointBorderWidth: 2 }] },
        options: { responsive: true, maintainAspectRatio: false,
          // Headroom for the point labels (below) so one near the top of a
          // peak isn't clipped against the card edge.
          layout: { padding: { top: 16 } },
          plugins: { legend: { display: false },
            tooltip: { callbacks: { label: (c) => ` ${fmt(c.parsed.y)} km projected full range` } },
            // Every month's own value labelled right on its point — same
            // treatment as the efficiency trend charts, teal to match the
            // line itself.
            allPointLabels: { color: "#7fe9de", fmt: (v) => fmt(v, 0) } },
          scales: {
            x: { grid: { display: false }, border: { display: false } },
            y: { border: { display: false }, grid: { color: GRID }, ticks: { maxTicksLimit: 5 } },
          } },
      });
    } else {
      destroy("battTrendChart");
    }
  }
}

// Tesla's API reports wheels by internal engineering names; show the
// marketing name people actually know (Helix19 -> "Nova 19″").
const WHEEL_MARKETING = {
  HELIX: "Nova", NOVA: "Nova", PHOTON: "Photon", PINWHEEL: "Photon",
  GEMINI: "Gemini", INDUCTION: "Induction", CROSSFLOW: "Crossflow",
  APOLLO: "Apollo", UBERTURBINE: "Überturbine", STILETTO: "Stiletto",
};
function prettyWheel(tok) {
  const m = String(tok || "").toUpperCase().match(/^([A-Z]+)(1[89]|2[012])/);
  if (!m) return tok;
  const name = WHEEL_MARKETING[m[1]]
    || m[1].charAt(0) + m[1].slice(1).toLowerCase();
  return `${name} ${m[2]}″`;
}

// The "!" popover: which car config the 100% reference was derived from.
function battInfoHtml(d) {
  const b = d.battery, v = d.vehicle || {};
  const realVin = v.vin && !/^(DEMO|IMPORT|LINKED)/.test(v.vin) ? v.vin : null;
  const badge = ((v.trim || "").match(/\b(P?\d+D?)\b/) || [])[1];
  const wheel = (v.trim || "").split(/\s+/).find((t) =>
    /^(nova|photon|pinwheel|gemini|induction|crossflow|uberturbine|apollo|turbine|helix|arachnid|cyberstream)/i.test(t));
  const carLine = [v.year, v.model, badge && `(${badge})`].filter(Boolean).join(" ");
  const wheelTxt = wheel
    ? `${prettyWheel(wheel)} <span style="opacity:.7">(reported as ${wheel})</span>`
    : "not reported yet — tap Sync while the car is awake";
  const rows = [
    realVin ? `VIN: <strong>${realVin}</strong>` : null,
    carLine ? `Car: <strong>${carLine}</strong>` : null,
    `Wheels: <strong>${wheelTxt}</strong>`,
    b.new_range_km
      ? `When-new 100% range for this config: <strong>${b.new_range_km} km</strong> (EPA)`
      : "When-new range unknown for this variant — using your best readings instead",
  ];
  // Step-by-step computation of the estimate and health.
  const band = b.est_soc_band ? ` (SoC ${b.est_soc_band}${b.reliable_band ? "" : ", low-SoC fallback"})` : "";
  const comp = [
    `<strong>How it's computed</strong>`,
    `1. Each sync projects full range = <strong>rated range ÷ (SoC ÷ 100)</strong>.`,
    `2. Estimated full range = <strong>median of the last ${b.est_from_n || 0} projections</strong>${band} = <strong>${b.est_full_range_km} km</strong>.`,
    `3. 100% reference = ${b.reference === "factory spec"
      ? `factory when-new <strong>${b.reference_km} km</strong>`
      : `your best-seen <strong>${b.baseline_full_range_km} km</strong>`}.`,
    `4. Health = ${b.est_full_range_km} ÷ ${b.reference_km} = <strong>${b.health_pct}%</strong> (${b.degradation_pct}% degradation).`,
  ];
  return [...rows.filter(Boolean), `<div class="bat-comp">${comp.join("<br>")}</div>`]
    .map((r) => (r.startsWith("<div") ? r : `<div>${r}</div>`)).join("");
}

// Fold the flat recommendation list into a few themed groups, each with a
// one-line summary, so the section reads as a short assessment rather than a
// pile of loosely-related cards. Every rec's category maps to exactly one
// group; the group's recoverable figure reuses the same non-double-counted
// buckets the scorecard total does (driving lever + charging), so the two
// group figures add up to the headline number.
const REC_GROUPS = [
  {
    key: "driving",
    title: "Driving & efficiency",
    icon: "🚗",
    cats: new Set(["Driving behaviour", "Driving", "Efficiency", "Usage"]),
    // The single non-overlapping driving figure (see recommendations.py).
    saving: (rs) => (rs.find((r) => r.bucket === "driving_lever" && r.saving_cost) || {}).saving_cost || 0,
  },
  {
    key: "charging",
    title: "Charging & battery",
    icon: "🔋",
    cats: new Set(["Battery health", "Cost", "Standby"]),
    // Charging savings are independent -> safe to add.
    saving: (rs) => rs.filter((r) => r.bucket === "charging").reduce((a, r) => a + (r.saving_cost || 0), 0),
  },
  { key: "other", title: "Other", icon: "•", cats: null, saving: () => 0 },
];

function renderRecommendations(recs, currency) {
  const card = (r) => `
    <div class="rec ${r.priority}">
      <span class="pri">${r.priority}</span>
      <div class="body">
        <span class="cat">${r.category}</span>
        <h3>${r.title}</h3>
        <p>${r.detail}</p>
        ${r.estimated_saving ? `<div class="saving">⤳ ${r.estimated_saving}</div>` : ""}
      </div>
    </div>`;

  const cur = currency || (lastData && lastData.currency) || "";
  const groupFor = (r) =>
    REC_GROUPS.find((g) => g.cats && g.cats.has(r.category)) ||
    REC_GROUPS[REC_GROUPS.length - 1];

  const html = REC_GROUPS.map((g) => {
    const rs = recs.filter((r) => groupFor(r) === g);
    if (!rs.length) return "";
    // A lone "everything looks efficient" fallback needs no group chrome.
    if (recs.length === 1 && rs[0].category === "Overall") return card(rs[0]);
    const save = g.saving(rs);
    const summary = save > 0
      ? `<span class="rec-group-save">~${cur} ${save.toFixed(2)} recoverable</span>`
      : "";
    return `
      <div class="rec-group">
        <h4><span class="rec-group-ico">${g.icon}</span>${g.title}
          <span class="rec-count">${rs.length} tip${rs.length > 1 ? "s" : ""}</span>
          ${summary}</h4>
        <div class="rec-group-body">${rs.map(card).join("")}</div>
      </div>`;
  }).join("");
  document.getElementById("recommendations").innerHTML = html;
}

// The scorecard that leads the tips section: overall grade + verdict, the
// money genuinely recoverable this window, a strengths strip, and the
// vs-last-period trend. Absent (older payloads / not enough data) -> hides
// itself and the flat list below still renders on its own.
function renderAssessment(a, currency) {
  const el = document.getElementById("assessment-scorecard");
  if (!el) return;
  if (!a) { el.innerHTML = ""; return; }
  const cur = a.addressable_saving?.currency || currency || "";

  const gradeTone = a.score == null ? "na"
    : a.score >= 85 ? "good" : a.score >= 70 ? "ok" : "bad";
  const gradeBadge = a.grade != null
    ? `<div class="asmt-grade tone-${gradeTone}"><span class="g">${a.grade}</span>`
      + `<span class="s">${a.score}/100</span></div>`
    : "";

  const save = a.addressable_saving || {};
  const savingBlock = save.cost > 0
    ? `<div class="asmt-saving"><span class="amt">${cur} ${save.cost.toFixed(2)}</span>`
      + `<span class="lbl">recoverable this window${save.kwh
          ? ` · ~${save.kwh.toFixed(1)} kWh` : ""}</span></div>`
    : "";

  const confBadge = a.confidence && a.confidence !== "high"
    ? `<span class="asmt-conf ${a.confidence}" title="Based on how much driving is in `
      + `this window — treat figures as ${a.confidence === "low" ? "indicative"
          : "provisional"}.">${a.confidence} confidence</span>`
    : "";

  const arrow = { better: "↓", worse: "↑", flat: "→" };
  const trendChip = (label, t, unit) => {
    if (!t) return "";
    const cls = t.dir === "better" ? "good" : t.dir === "worse" ? "bad" : "flat";
    const sign = t.delta_pct > 0 ? "+" : "";
    return `<span class="asmt-trend ${cls}" title="${label}: ${t.now}${unit} now vs `
      + `${t.prev}${unit} the period before">${arrow[t.dir]} ${label} `
      + `${sign}${t.delta_pct}%</span>`;
  };
  const trend = a.trend
    ? `<div class="asmt-trends">${trendChip("Wh/km", a.trend.wh_per_km, "")}`
      + `${trendChip(`${cur}/km`, a.trend.cost_per_km, "")}</div>`
    : "";

  const strengths = (a.strengths || []).length
    ? `<div class="asmt-strengths"><h4>✔ What you're doing well</h4><ul>`
      + a.strengths.map(s => `<li><strong>${s.title}</strong> — ${s.detail}</li>`).join("")
      + `</ul></div>`
    : "";

  el.innerHTML = `
    <div class="asmt-head">
      ${gradeBadge}
      <div class="asmt-verdict">
        <p>${a.verdict}${confBadge ? " " + confBadge : ""}</p>
        ${trend}
      </div>
      ${savingBlock}
    </div>
    ${strengths}`;
}

// Static/PWA mode computes everything in-browser with no backend (TA.buildSummary);
// the self-hosted app uses the REST API. window.TA_STATIC is set by the static
// index.html (window.SUMMARY_URL kept for backward compatibility).
const STATIC_MODE = window.TA_STATIC === true || typeof window.SUMMARY_URL === "function";
const DEMO_URL = window.DEMO_URL || "data/demo.json";
const STORE_KEY = "ta_dataset";
let demoCache = null;
// How many trips Recent Trips shows, for any window — the "Show more"
// button bumps this and reloads; the window-change handler resets it back
// to 5 so switching windows always starts collapsed again. Meaningless for
// "current drive" (always just the one trip — see driving_analysis.
// analyze()'s recent_trips_limit), so left at its default there; unused.
let recentTripsLimit = 5;
// Whether the KPI grid is showing every box or just the first
// KPI_COLLAPSED_COUNT — a pure client-side toggle (unlike recentTripsLimit,
// every KPI is already in the payload, so "show more" just reveals DOM
// already on the page instead of reloading). Reset to collapsed alongside
// recentTripsLimit whenever the window changes.
let kpisExpanded = false;
const KPI_COLLAPSED_COUNT = 8;
// When load() last ran (or was last asked to), regardless of who called it —
// read by refreshOnResume() below to decide whether a resume is worth another
// fetch. Stamped at the top of load() itself rather than at each call site,
// so every existing caller (Sync, a window change, a correction) keeps the
// clock current for free.
let lastLoadAt = 0;

function importedDataset() {
  try { return JSON.parse(localStorage.getItem(STORE_KEY)); } catch (_) { return null; }
}
async function demoDataset() {
  if (!demoCache) demoCache = await (await fetch(DEMO_URL)).json();
  return demoCache;
}

// Which load is the newest: a slower, older answer (30 days picked, then 365)
// came back last and was shown under the newer choice.
let loadSeq = 0;
// The window the figures on screen are for: what the selector goes back to
// when a change could not be loaded.
let shownRange = null;
// The car asked for (openCar): another car's figures are never kept for it.
let wantVin = null;
const LOAD_TIMEOUT_MS = 90_000;   // a sleeping host takes up to a minute to wake
function loadNote(msg, retry) {
  const el = document.getElementById("load-note");
  if (!el) return;
  el.classList.toggle("hidden", !msg);
  el.classList.toggle("quiet", !!msg && !retry);
  el.querySelector("span").textContent = msg || "";
  el.querySelector("button").classList.toggle("hidden", !retry);
}
document.querySelector("#load-note button")?.addEventListener("click", () => load());
// The service worker gave the kept figures because the answer was slow: it says
// when the answer has come (drawn at once, no second wait) or will not.
let loadWeak = null, lateSeen = 0;
if ("serviceWorker" in navigator) navigator.serviceWorker.addEventListener("message", (e) => {
  const m = e.data || {};
  if (m.path !== "/api/summary") return;
  if (m.type === "ev-late") lateSeen = Date.now();      // may come while the kept ones are being drawn
  if (!loadWeak || document.body.classList.contains("view-home")) return;
  if (m.type === "ev-late") { loadWeak = null; load(); }
  else if (m.type === "ev-none") loadWeak();
});
window.addEventListener("online", () => {
  const b = document.querySelector("#load-note:not(.hidden) button:not(.hidden)");
  if (b && !document.body.classList.contains("view-home")) load();
});
// Why a load failed, in words: never the server's own error page.
function loadWhy(e) {
  if (e && e.name === "AbortError") return "The server did not answer";
  if (navigator.onLine === false || (e instanceof TypeError && /fetch|load failed|network/i.test(e.message))) return "No connection";
  return e && e.status ? `The server is not ready (${e.status})` : "Could not load";
}
async function load() {
  loadHealth();
  const seq = ++loadSeq;
  lastLoadAt = Date.now();
  const rawRange = document.getElementById("range").value;
  const sinceCharge = rawRange === "charge";
  const currentDrive = rawRange === "drive";
  const days = sinceCharge || currentDrive ? 90 : +rawRange;
  // The figures on screen stay, dimmed, until the new ones are here: cleared
  // first, a failed refresh left the page without any.
  const kpiEl = document.getElementById("kpis");
  if (!lastData || !kpiEl.querySelector(".kpi")) kpiEl.innerHTML = '<div class="loading">Loading…</div>';
  document.body.classList.toggle("reloading", !!lastData);
  const slow = setTimeout(() => { if (seq === loadSeq) loadNote("Loading…"); }, 700);
  const ctl = new AbortController(), limit = setTimeout(() => ctl.abort(), LOAD_TIMEOUT_MS);
  let staleAt = 0, waiting = false;
  try {
    let d, mode;
    if (STATIC_MODE) {
      const ds = importedDataset() || (await demoDataset());
      d = TA.buildSummary(ds, currentDrive ? "drive" : (sinceCharge ? "charge" : days),
        { tripsLimit: recentTripsLimit });
      mode = ds.source === "imported" ? "imported" : "demo";
    } else {
      const extra = currentDrive ? "&current_drive=1" : (sinceCharge ? "&since_charge=1" : "");
      // current_drive is always just the one trip — no cap to raise there.
      const tripsExtra = !currentDrive ? `&trips_limit=${recentTripsLimit}` : "";
      const res = await fetch(`/api/summary?days=${days}${extra}${tripsExtra}`, { signal: ctl.signal });
      if (!res.ok) throw Object.assign(new Error("summary"), { status: res.status });
      d = await res.json();
      if (seq !== loadSeq) return;
      // With no connection the service worker answers with the last copy it
      // kept, which looked like today's figures: its own date tells.
      const at = Date.parse(res.headers.get("date") || "");
      if (res.headers.has("x-ev-kept") || (at && Date.now() - at > 10 * 60000)) staleAt = at || Date.now();
      waiting = res.headers.get("x-ev-kept") === "wait" && navigator.onLine !== false;
      // The summary is what settles and saves a trip that ended out of
      // signal, so anything that must cover the same trips (the driving
      // matrix) reads after it, and again whenever the trips it saw change.
      const drv = d.driving || {}, bal = d.battery_balance || {};
      cardUsedPct = sinceCharge && bal.used_pct != null ? bal.used_pct : null;
      document.dispatchEvent(new CustomEvent("ta:summary-loaded", {detail: {
        sig: [drv.total_drives, drv.total_energy_kwh, bal.used_kwh, bal.vampire_kwh].join("|")}}));
      // Only the badge and the build line: never a reason to show no figures.
      try {
        const hr = await fetch("/api/health", { signal: ctl.signal }), health = await hr.json();
        mode = health.mode;
        if (!hr.headers.has("x-ev-kept")) setBuildInfo(health.build);
      } catch (_) { mode = document.getElementById("mode-badge").textContent.trim() || "live"; }
    }
    if (seq !== loadSeq) return;

    const badge = document.getElementById("mode-badge");
    badge.textContent = mode;
    badge.className = "badge " + mode;
    // Current odometer, right next to the window/LIVE badge — a quick
    // "is this actually current" sanity check without opening a card.
    const odoBadge = document.getElementById("odo-badge");
    const odo = d.vehicle && d.vehicle.current_odo_km;
    odoBadge.textContent = odo != null ? `${fmt(odo)} km` : "";
    odoBadge.classList.toggle("hidden", odo == null);
    if (STATIC_MODE) updateResetButton();
    // (The trip tools' visibility is handled in renderLists, once trips load.)

    // Show the background cron's last-known status immediately from what's
    // already in the database — before any fresh Tesla call of our own even
    // starts. With an external cron pinging every minute or so, this is
    // near-live without the page itself having to reach Tesla first.
    document.getElementById("promote-waiting").classList.toggle("hidden", STATIC_MODE || !d.promote_waiting);
    if (!STATIC_MODE && mode === "live") {
      if (d.last_status) {
        renderLastStatus(d.last_status);
      } else {
        // Live mode but never once synced — the cron isn't configured/
        // reaching this app at all, not just stale. Distinct from the
        // "was working, now stopped" case above.
        setSyncStatus("", "⚠️ No sync data yet — set up your cron job to ping "
          + "/api/sync, or tap Sync below.", "err");
      }
    }

    // Live mode: reveal the Sync button. The dashboard itself never pings
    // Tesla on its own any more — it's a pure read-only view of the database (see
    // renderLastStatus above); the external cron is the only thing that
    // talks to the car, plus this button for an explicit manual check.
    const syncBtn = document.getElementById("btn-sync");
    if (syncBtn) syncBtn.classList.toggle("hidden", STATIC_MODE || mode !== "live");

    const v = d.vehicle;
    const realVin = v.vin && !/^(DEMO|IMPORT|LINKED)/.test(v.vin) ? `VIN ${v.vin}` : null;
    // Compact one-line description: name · year model badge · VIN. Colour and
    // wheel live in the battery "!" panel, so they're dropped here to fit.
    // Keep the badge and wheel (wheel drives the battery reference); drop the
    // paint colour so the VIN fits in two lines. Wheel shown by marketing name
    // (Helix19 -> Nova 19″). Full colour is in the battery "!" panel.
    const trimTxt = (v.trim || "").split(/\s+/)
      .filter((t) => /^P?\d+D?$/i.test(t) || /(1[89]|2[012])/.test(t))
      .map(prettyWheel).join(" ");
    const sub = document.getElementById("subtitle");
    sub.textContent = [v.name, [v.year, v.model, trimTxt].filter(Boolean).join(" ")]
      .filter(Boolean).join(" · ");
    if (realVin) {
      // Keep "VIN <number> !" together so it wraps onto the last line as a unit;
      // the "!" opens the full car-info panel.
      sub.appendChild(document.createTextNode(" · "));
      const span = document.createElement("span");
      span.className = "nowrap";
      span.textContent = realVin + " ";
      const info = document.createElement("button");
      info.className = "info-btn";
      info.textContent = "!";
      info.title = "Full car info";
      info.addEventListener("click", (e) => {
        e.stopPropagation();
        document.getElementById("car-info").classList.toggle("hidden");
      });
      span.appendChild(info);
      sub.appendChild(span);
    }
    fillCarInfo(d.vehicle);

    lastData = d;
    shownRange = rawRange;
    document.body.classList.remove("load-empty");
    // Each on its own: one part that cannot be drawn does not take the rest
    // of the page with it.
    const broken = [];
    for (const [what, draw] of [
      ["score", () => renderScore(d)], ["key numbers", () => renderKpis(d)],
      ["week comparison", () => renderWeekCompare(d)], ["charts", () => renderCharts(d)],
      ["battery", () => renderBattery(d)], ["trips and charges", () => renderLists(d)],
      ["insights", () => renderInsights(d)], ["month in words", () => renderNarrative(d)],
      ["trip planner", () => renderPlanner(d)],
      ["assessment", () => renderAssessment(d.assessment, d.currency)],
      ["tips", () => renderRecommendations(d.recommendations, d.currency)],
      ["shortcuts", () => renderQuickNav()], ["sideways page", () => renderGlance(d)],
    ]) {
      try { draw(); } catch (err) { broken.push(what); console.error("render " + what, err); }
    }
    if (staleAt) {
      const from = `figures from ${footerDateFmt.format(staleAt)} ${hhmm(new Date(staleAt))}`;
      let again = 0;
      loadWeak = () => {
        if (seq !== loadSeq) return;
        loadNote(`${navigator.onLine === false ? "No connection" : "No answer from the server"}: ${from}`, true);
        clearTimeout(again);
        again = setTimeout(() => { if (seq === loadSeq && !document.hidden && !document.body.classList.contains("view-home")) load(); }, 30000);
      };
      // Only slow so far: the answer is put in by itself when it comes (see
      // ev-late), so nothing is wrong yet and there is nothing to tap.
      if (waiting && lateSeen > lastLoadAt) { loadWeak = null; setTimeout(load); }
      else if (waiting) { loadNote(`Updating… ${from}`); setTimeout(loadWeak, 32000); } else loadWeak();
    }
    else loadWeak = null, loadNote(broken.length ? `Could not draw: ${broken.join(", ")}` : "", broken.length > 0);

    const now = new Date();
    const windowText = d.window_label || `${d.window_days}-day window`;
    document.getElementById("footer-meta").textContent =
      `Generated ${footerDateFmt.format(now)} ${hhmm(now)} MYT · ${windowText} · EV Analyzer v0.1`;
  } catch (e) {
    if (seq !== loadSeq) return;
    console.error("load", e);
    const mine = lastData && (!wantVin || [lastData.active_vin, lastData.vehicle && lastData.vehicle.vin].includes(wantVin));
    if (mine && shownRange != null) {
      // Back to the window the figures are for: the selector said 7 days over
      // the figures of another window.
      const sel = document.getElementById("range"), name = sel.options[sel.selectedIndex];
      const asked = name ? name.textContent.trim() : "";
      const moved = sel.value !== shownRange;
      if (moved) {
        sel.value = lastRange = shownRange;
        document.dispatchEvent(new CustomEvent("ta:window-changed"));
      }
      loadNote(moved ? `${loadWhy(e)}: ${asked} not loaded, still showing ${sel.options[sel.selectedIndex].textContent.trim()}`
        : `${loadWhy(e)}: showing the figures from before`, true);
      if (!kpiEl.querySelector(".kpi")) try { renderKpis(lastData); } catch (_) { /* said above */ }
    } else {
      lastData = null;
      document.body.classList.add("load-empty");
      kpiEl.innerHTML = '<div class="loading">No figures yet</div>';
      loadNote(loadWhy(e), true);
    }
  } finally {
    clearTimeout(slow); clearTimeout(limit);
    if (seq === loadSeq) document.body.classList.remove("reloading");
  }
}

// Live date/time in the header, fixed to Malaysia time (Asia/Kuala_Lumpur),
// regardless of the device's own timezone. Time is shown as a 4-digit 24-hour
// value (HHMM, e.g. 1530); the year is 4 digits.
const dateFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kuala_Lumpur",
  weekday: "short", day: "2-digit", month: "short", year: "numeric",
});
const footerDateFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kuala_Lumpur", day: "2-digit", month: "short", year: "numeric",
});
const hmFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kuala_Lumpur", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const hhmm = (d) => hmFmt.format(d).replace(":", ""); // "15:30" -> "1530"
function tickClock() {
  const el = document.getElementById("clock");
  if (el) { const n = new Date(); el.textContent = `${dateFmt.format(n)} ${hhmm(n)} MYT`; }
}

// The build this PAGE's code was served with — not the one the server is on
// now. The two are different questions and conflating them is a trap: this
// stamp reads the SERVER's build out of /api/health, so a phone that has kept
// the app open across a deploy shows the new SHA in the header while still
// running the JavaScript it loaded hours ago. The header says "updated", the
// screen does not change, and nothing anywhere says why.
//
// A service worker cannot fix that. app.js is fetched network-first, so a
// RELOAD picks up new code — but a page already running never re-fetches its
// own script, and an installed PWA on a phone may not be reloaded for days.
//
// So: remember the build seen when this page started, and say plainly when the
// server has moved past it.
let pageBuildSha = null;

// Build stamp in the header: run #/SHA + build time (MYT), so it's obvious
// which deployed version the phone is showing.
function setBuildInfo(info) {
  const el = document.getElementById("build-info");
  if (!el || !info) return;
  const parts = [];
  if (info.run) parts.push(`build #${info.run}`);
  if (info.sha) parts.push(info.sha);
  if (info.time) parts.push(`${info.time} MYT`);
  el.textContent = parts.length ? `⚙ ${parts.join(" · ")}` : "";
  // The build this page's CODE came from, stamped into the HTML by the server
  // (see main.index). Preferred over the first health response, which reports
  // the build the SERVER is on — and those differ precisely in the case this
  // is here to catch: a page kept open across a deploy.
  if (pageBuildSha === null) pageBuildSha = window.PAGE_BUILD || info.sha || null;
  if (info.sha) window.__serverSha = info.sha;
  if (info.sha && pageBuildSha && info.sha !== pageBuildSha) {
    // The server is newer: fetch the new code now (it is put in place
    // between drives, see the service worker's controllerchange).
    try { if (typeof swReg !== "undefined" && swReg) swReg.update().catch(() => {}); } catch (_) { /* not yet registered */ }
    // Deliberately a button and not an automatic reload: a reload mid-edit
    // loses whatever was half-typed, and this can fire while the user is doing
    // something. Saying so and letting them choose is the whole point.
    const b = document.createElement("button");
    b.className = "btn build-stale";
    b.textContent = `↻ New version ${info.sha} — tap to load it`;
    b.addEventListener("click", () => location.reload());
    el.textContent = `⚙ ${pageBuildSha} (this page) `;
    el.appendChild(b);
  }
}
if (window.BUILD_INFO) setBuildInfo(window.BUILD_INFO);

// Update now, Restart app, Restart server (a one-server install whose own tools
// know them). The server looks for the tap every minute; while it restarts
// nothing answers. Followed until it says how it went.
const SERVER_GIVEUP_MS = 15 * 60000;
async function serverCall(path, post) {
  const r = await fetchIn("/api/server" + path, { method: post ? "POST" : "GET", cache: "no-store" }, 10000);
  let body = {};
  try { body = JSON.parse(r.body); } catch (_) { /* an error page: restarting */ }
  return { code: r.status, body };
}
let serverBusy = false, serverLooked = 0;
const serverSay = (t) => document.querySelectorAll("[data-server-say]").forEach((e) => { e.textContent = t; });
async function serverInit() {
  if (STATIC_MODE || serverBusy) return;
  serverLooked = Date.now();
  try {
    const { code, body } = await serverCall("");
    if (code !== 200 || !body.can || serverBusy) return;
    document.getElementById("server-box").classList.remove("hidden");
    // Stays until it is done, but not during a drive.
    document.getElementById("server-bar").classList.toggle("hidden", !body.tools_new || body.driving);
    serverSay(body.tools_new ? "Your server has an update waiting. Tap Update now." : "");
  } catch (_) { /* offline: no buttons */ }
}
async function serverDo(what) {
  const btns = [...document.querySelectorAll("[data-server]")];
  const say = serverSay;
  const end = (t) => { serverBusy = false; say(t); btns.forEach((b) => { b.disabled = false; }); };
  if (what === "reboot" && !confirm("Restart the server? The app is away for about 3 minutes. The car keeps its readings and sends them afterwards.")) return;
  serverBusy = true;
  btns.forEach((b) => { b.disabled = true; });
  say("Asking the server…");
  let got;
  try {
    got = await serverCall("/" + what, true);
    if (got.code === 409) {
      if (!confirm("The car is being driven. Live stops for a few minutes meanwhile. Do it anyway?")) { end("Not done: the car is being driven."); return; }
      got = await serverCall(`/${what}?anyway=true`, true);
    }
  } catch (_) { end("No answer from the server. Check your signal and try again."); return; }
  if (got.code === 401) { location.href = "/login"; return; }
  if (!got.body.ok) { end("The server could not take the request. Try again in a minute."); return; }
  const asked = got.body.at, t0 = Date.now();
  say("Starting within a minute…");
  let seen = "";
  while (Date.now() - t0 < SERVER_GIVEUP_MS) {
    await new Promise((r) => setTimeout(r, 4000));
    let st = null;
    try { const x = await serverCall(""); if (x.code === 200) st = x.body; } catch (_) { /* restarting */ }
    if (!st) { if (seen) say("Restarting…"); continue; }
    if (st.waiting || !(st.at >= asked)) {
      if (!seen && Date.now() - t0 > 4 * 60000) { end("The server has not started it yet. Look again in a few minutes."); return; }
      continue;
    }
    seen = st.state;
    if (seen === "done") { say(`${st.text} Loading it…`); setTimeout(() => location.reload(), 2500); return; }
    if (seen === "looking" || seen === "updating" || seen === "rebooting") { say(st.text); continue; }
    end(st.text); return;
  }
  end("This is taking longer than usual. Look again in a few minutes.");
}
["server-box", "server-bar"].forEach((id) => document.getElementById(id)?.addEventListener("click", (e) => {
  const b = e.target.closest("[data-server]");
  if (b) serverDo(b.dataset.server);
}));
// A home-screen app comes back without loading again: look then too.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && Date.now() - serverLooked > 5 * 60000) serverInit();
});
serverInit();
tickClock();
setInterval(tickClock, 1000);

// Refresh on resume, not only on first open.
//
// A phone's home-screen icon does not reload a running PWA — it brings the
// SAME already-rendered page back to the foreground, exactly as it looked
// when backgrounded. load() only ever ran once, on the tap that first opened
// the car (openCar()), and nothing after that re-ran it on its own. So a
// trip that finished while the phone was in a pocket — or the app was merely
// switched away from and back — stayed missing until something else
// happened to call load() again (Sync, a window change), which is a manual
// step this dashboard exists specifically not to need. That is the actual
// mechanism behind "I launched the app and the trip was not there" even
// though promotion itself, checked separately, had already finished its job.
//
// Two events cover it because no one signal is reliable everywhere: a
// backgrounded-then-foregrounded tab or PWA fires visibilitychange, while a
// page Safari (and some Android WebViews) served from the back/forward cache
// fires pageshow with persisted=true instead, sometimes without a
// visibilitychange at all. Both can also fire together on the same resume,
// which lastLoadAt's debounce collapses into one fetch rather than two.
const RESUME_REFRESH_MIN_MS = 15_000;
function refreshOnResume() {
  if (document.body.classList.contains("view-home")) return; // nothing shown to go stale
  if (document.hidden) return;                                 // not actually foregrounded
  if (Date.now() - lastLoadAt < RESUME_REFRESH_MIN_MS) return;  // load() already just ran
  load();
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshOnResume();
});
window.addEventListener("pageshow", (e) => {
  if (e.persisted) refreshOnResume();
});

// Window selector: fixed choices plus "Custom…" which asks for any number of
// days (1–730, the API's window limit) and pins it as a selectable option.
const rangeSel = document.getElementById("range");
let lastRange = rangeSel.value;
// Announced rather than called directly: the cards below read the same
// selector and each decides for itself what to do about it. Fired only for an
// actual window change, not for the other things that call load() (show more
// trips, expanding the KPI grid) where nothing about the window moved.
function windowChanged() {
  load();
  document.dispatchEvent(new CustomEvent("ta:window-changed"));
}
rangeSel.addEventListener("change", () => {
  recentTripsLimit = 5;   // switching windows always starts Recent Trips collapsed again
  kpisExpanded = false;   // ...and the KPI grid too
  if (rangeSel.value !== "custom") {
    lastRange = rangeSel.value;
    windowChanged();
    return;
  }
  const raw = prompt("Show how many days? (1–730)", lastRange);
  const days = Math.round(+String(raw).trim());
  if (!raw || !isFinite(days) || days < 1 || days > 730) {
    rangeSel.value = lastRange; // cancelled or invalid — keep the old window
    return;
  }
  let opt = document.getElementById("custom-days");
  if (!opt) {
    opt = document.createElement("option");
    opt.id = "custom-days";
    rangeSel.insertBefore(opt, rangeSel.querySelector('option[value="custom"]'));
  }
  opt.value = String(days);
  opt.textContent = `${days} days`;
  rangeSel.value = String(days);
  lastRange = String(days);
  windowChanged();
});

// "Show more" trips: bump the cap by 5 and reload (see renderLists()'s
// visibility logic — hidden only for "current drive", which is always
// just the one trip).
document.getElementById("show-more-trips")?.addEventListener("click", () => {
  recentTripsLimit += 5;
  load();
});

// Expand/collapse the KPI grid — a pure re-render from the already-loaded
// data (see kpisExpanded), no server round-trip needed.
document.getElementById("show-more-kpis")?.addEventListener("click", () => {
  kpisExpanded = !kpisExpanded;
  if (lastData) renderKpis(lastData);
});

// Quick-nav shortcut bar: jump to a card by id, or scroll to the very top
// for the "Top" button — worth having again now the bar stays pinned on
// screen while scrolled deep into a long dashboard. Offsets card jumps by
// the header's own *current* rendered height (read live, not a fixed CSS
// guess) plus a small gap — a static scroll-margin-top would need one value
// for desktop and another for mobile, and still undershoot on a notched
// iPhone where env(safe-area-inset-top) makes the real header taller than
// either guess. Reading it live gets this right in every case without
// tracking it by hand. Delegated on the container since the buttons never
// change.
document.getElementById("quick-nav")?.addEventListener("click", (e) => {
  const btn = e.target.closest(".qn-btn");
  if (!btn || btn.hasAttribute("data-glance")) return;
  if (btn.hasAttribute("data-scroll-top")) {
    window.scrollTo({ top: 0, behavior: "smooth" });
    return;
  }
  const target = document.getElementById(btn.dataset.target);
  if (!target) return;
  const headerH = document.querySelector("header")?.getBoundingClientRect().height || 0;
  const top = target.getBoundingClientRect().top + window.scrollY - headerH - 14;
  window.scrollTo({ top: Math.max(top, 0), behavior: "smooth" });
});

// Show only the shortcuts whose target card is actually on screen right now
// (Battery Health, Efficiency and Charging cards all hide themselves when
// their data isn't available) — a shortcut to a hidden card would be dead.
// --- Glance: the window on one landscape screen ---------------------------
// An instrument cluster drawn as plain SVG from the same /summary payload the
// cards use, so it costs no chart instances and redraws instantly on rotate.
// A cluster dial: a 240° sweep with ticks, coloured bands, a needle and an
// optional marker (e.g. the rated line). Drawn on a 200x200 box.
// The frame round the Live page: slim arcs at the rounded corners (drawn by
// .gl-main::after) and a chasing strip top and bottom. The heavy corner
// plates and side vents it once had took width from the page and, sideways
// on a phone, sat in the screen's rounded corners, cut off.
const GL_FRAME = `<div class="gl-frame" aria-hidden="true">
  <i class="strip top"></i><i class="strip bot"></i>
</div>`;

// The Live page's speedometer, not a dial: a wide angular panel with the speed
// in very large digits, a gear selector on top, chevrons either side that light
// in steps as the speed rises, and a bar of slanted LED segments underneath
// (cyan, amber above 110, red above 140) with a pointer on the current speed and
// the drive's top speed as a white tick.
function glSpeedo({ value, max = 160, mark = null, gear = null, acc = 0, label = "Speed", odo = null }) {
  const uid = `gls${++glDialSeq}`;
  const has = value != null && Number.isFinite(+value);
  const v = has ? +value : 0;
  // A colour for each speed band, so the panel changes as the car speeds up
  // through town, main road and highway speeds, not only past 110.
  // Seven clearly different hues, one per band: blue, cyan, green, yellow,
  // orange, red, then magenta past 140.
  const colourAt = (x) => (x > 140 ? "#e040fb" : x > 120 ? "#ff3b3b" : x > 100 ? "#ff8a1f"
    : x > 80 ? "#ffe03a" : x > 60 ? "#2ee86a" : x > 30 ? "#19e3f5" : "#3d7bff");
  const X0 = 30, X1 = 230, N = 40, step = (X1 - X0) / N, BY = 186, BH = 15;
  const xOf = (x) => X0 + Math.max(0, Math.min(max, x)) / max * (X1 - X0);
  let segs = "";
  for (let k = 0; k < N; k++) {
    const x = X0 + k * step, mid = (k + 0.5) / N * max;
    const lit = has && v > 0.5 && mid <= v + max / N / 2;
    segs += `<polygon points="${(x + 2.6).toFixed(1)},${BY} ${(x + step - 0.8).toFixed(1)},${BY} ${(x + step - 3.4).toFixed(1)},${BY + BH} ${x.toFixed(1)},${BY + BH}"
      fill="${lit ? colourAt(mid) : "#111a26"}"/>`;
  }
  let labels = "";
  for (let t = 0; t <= max + 1e-9; t += 40) {
    labels += `<text x="${xOf(t).toFixed(1)}" y="${BY + BH + 12}" text-anchor="middle" font-size="8" font-weight="600" fill="#6f7f94">${Math.round(t)}</text>`;
  }
  const markTick = mark != null && mark > 0
    ? `<line x1="${xOf(mark).toFixed(1)}" y1="${BY - 3}" x2="${xOf(mark).toFixed(1)}" y2="${BY + BH + 3}" stroke="#fff" stroke-width="2"/>` : "";
  const pointer = has
    ? `<polygon points="${xOf(v).toFixed(1)},${BY - 2} ${(xOf(v) - 4).toFixed(1)},${BY - 9} ${(xOf(v) + 4).toFixed(1)},${BY - 9}"
        fill="${colourAt(v)}" filter="url(#${uid}-glow)"/>` : "";
  // Chevrons: four on each side, one more lit for every 40 km/h.
  const lit = has ? Math.min(4, Math.ceil(v / 40)) : 0;
  let wings = "";
  for (let k = 0; k < 4; k++) {
    const on = k < lit, col = on ? colourAt(Math.min(max, (k + 1) * 40)) : "#16212f";
    const dx = k * 7.5;
    wings += `<polyline points="${50 - dx},${96} ${39 - dx},${124} ${50 - dx},${152}" fill="none" stroke="${col}" stroke-width="5"
        stroke-linejoin="miter"${on ? ` filter="url(#${uid}-glow)"` : ""}/>
      <polyline points="${210 + dx},${96} ${221 + dx},${124} ${210 + dx},${152}" fill="none" stroke="${col}" stroke-width="5"
        stroke-linejoin="miter"${on ? ` filter="url(#${uid}-glow)"` : ""}/>`;
  }
  const num = has ? String(Math.round(v)) : "—";
  const size = num.length >= 3 ? 72 : 98;
  const gears = ["P", "R", "N", "D"].map((g, k) => {
    const on = gear === g, gx = 130 - 21 + k * 14;
    return `<text x="${gx}" y="40" text-anchor="middle" font-size="12" font-weight="${on ? 800 : 600}" fill="${on ? "#22d3ee" : "#3b4757"}"${on ? ` filter="url(#${uid}-glow)"` : ""}>${g}</text>
      ${on ? `<rect x="${gx - 7}" y="29" width="15" height="15" rx="2" fill="none" stroke="#22d3ee" stroke-width="1" opacity=".85"/>` : ""}`;
  }).join("");
  // The edge answers to speed: the outline and the rails along the top and
  // bottom take the speed's colour, and a column of small bars on each side
  // fills from the bottom.
  const frame = has && v > 0.5 ? colourAt(v) : "#22d3ee";
  const EB = 14, ebLit = has ? Math.ceil(Math.min(max, v) / max * EB) : 0;
  let edge = "";
  for (let k = 0; k < EB; k++) {
    const y = 206 - k * 11, on = k < ebLit, col = on ? colourAt((k + 0.5) / EB * max) : "#111a26";
    edge += `<rect x="9.5" y="${y - 8}" width="4" height="8" rx="1" fill="${col}"${on ? ` filter="url(#${uid}-glow)"` : ""}/>
      <rect x="246.5" y="${y - 8}" width="4" height="8" rx="1" fill="${col}"${on ? ` filter="url(#${uid}-glow)"` : ""}/>`;
  }
  return `<svg class="gl-dial gl-speedo" viewBox="0 0 260 240" role="img" aria-label="${h(label)} ${h(num)} km/h">
    <defs>
      <linearGradient id="${uid}-bg" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="#14202f"/><stop offset=".6" stop-color="#0b121b"/><stop offset="1" stop-color="#070b11"/></linearGradient>
      <filter id="${uid}-glow" x="-30%" y="-30%" width="160%" height="160%">
        <feGaussianBlur stdDeviation="1.6" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
    </defs>
    <polygon points="30,8 230,8 252,30 252,210 230,232 30,232 8,210 8,30" fill="url(#${uid}-bg)" stroke="${frame}" stroke-width="1.8"
      filter="url(#${uid}-glow)"/>
    <polygon points="34,15 226,15 245,34 245,206 226,225 34,225 15,206 15,34" fill="none" stroke="rgba(34,211,238,.25)" stroke-width="1"/>
    <path d="M8 44V30L30 8h26M204 8h26l22 22v14M252 196v14l-22 22h-26M56 232H30L8 210v-14" fill="none" stroke="#bfe6f2" stroke-width="2" opacity=".6"/>
    <path d="M70 15h120M70 225h120" stroke="${frame}" stroke-width="3.4" stroke-linecap="square" filter="url(#${uid}-glow)"/>
    ${edge}
    ${gears}${wings}
    ${odo != null ? `<text class="gl-spodo" x="130" y="64" text-anchor="middle" font-size="11" font-weight="650" fill="#7e93ab" letter-spacing="1.2">ODO <tspan fill="#cfe0ee" font-weight="700" style="font-variant-numeric:tabular-nums">${h(odo)}</tspan> KM</text>` : ""}
    <text class="gl-spd" x="130" y="${num.length >= 3 ? 140 : 150}" text-anchor="middle" font-size="${size}" font-weight="800" fill="#d4dee8"
      style="font-variant-numeric:tabular-nums">${num}</text>
    <text x="130" y="166" text-anchor="middle" font-size="10" font-weight="650" letter-spacing="2" fill="#7e93ab">KM/H</text>
    <g filter="url(#${uid}-glow)">${segs}</g>${markTick}${pointer}${labels}
  </svg>`;
}

let glDialSeq = 0;
function glDial({ value, min, max, step, bands = [], mark = null, centre, unit, sub,
  colour = "var(--text)", label = "" }) {
  const A0 = 150, SWEEP = 240, cx = 100, cy = 100;
  const uid = `gld${++glDialSeq}`;
  const clamp = (x) => Math.max(min, Math.min(max, x));
  const ang = (x) => (A0 + (clamp(x) - min) / (max - min) * SWEEP) * Math.PI / 180;
  const pt = (a, r) => [cx + r * Math.cos(a), cy + r * Math.sin(a)];
  const arc = (from, to, r) => {
    const [x1, y1] = pt(ang(from), r), [x2, y2] = pt(ang(to), r);
    const large = (clamp(to) - clamp(from)) / (max - min) * SWEEP > 180 ? 1 : 0;
    return `M${x1.toFixed(1)} ${y1.toFixed(1)} A${r} ${r} 0 ${large} 1 ${x2.toFixed(1)} ${y2.toFixed(1)}`;
  };
  let ticks = "";
  for (let t = min; t <= max + 1e-9; t += step) {
    const major = Math.round((t - min) / step) % 2 === 0;
    const [x1, y1] = pt(ang(t), major ? 70 : 74), [x2, y2] = pt(ang(t), 80);
    ticks += `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"
      stroke="${major ? "var(--muted)" : "var(--border-lift)"}" stroke-width="${major ? 2 : 1.2}"/>`;
    // No numbers at the two ends: they sit beside the readout and crowd it.
    if (major && t > min + 1e-9 && t < max - 1e-9) {
      const [tx, ty] = pt(ang(t), 58);
      ticks += `<text x="${tx.toFixed(1)}" y="${(ty + 3.5).toFixed(1)}" text-anchor="middle" font-size="9.5"
        fill="var(--muted)">${Number.isInteger(step) ? Math.round(t) : +t.toFixed(1)}</text>`;
    }
  }
  const bandArcs = bands.map((b) => `<path d="${arc(b.from, b.to, 87)}" fill="none" stroke="${b.colour}"
      stroke-width="5" stroke-linecap="butt" opacity=".9"/>`).join("");
  let markLine = "";
  if (mark != null) {
    const [x1, y1] = pt(ang(mark), 82), [x2, y2] = pt(ang(mark), 93);
    markLine = `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"
      stroke="var(--text)" stroke-width="2.5"/>`;
  }
  let needle = "";
  if (value != null && Number.isFinite(+value)) {
    const a = ang(+value), [nx, ny] = pt(a, 76), [bx1, by1] = pt(a + Math.PI / 2, 4), [bx2, by2] = pt(a - Math.PI / 2, 4);
    // The needle in two halves, lit and shaded along its length, over a
    // drop shadow offset down-right; the hub is a domed cap.
    const pts = (a1, a2) => `${nx.toFixed(1)},${ny.toFixed(1)} ${a1.toFixed(1)},${a2.toFixed(1)} ${cx},${cy}`;
    needle = `<g filter="url(#${uid}-sh)">
        <polygon points="${pts(bx1, by1)}" fill="${colour}"/>
        <polygon points="${pts(bx2, by2)}" fill="${colour}"/>
        <polygon points="${pts(bx2, by2)}" fill="#000" opacity=".28"/>
      </g>
      <circle cx="${cx}" cy="${cy}" r="9" fill="url(#${uid}-hub)" stroke="${colour}" stroke-width="1.6"
        filter="url(#${uid}-sh)"/>
      <circle cx="${cx - 2.5}" cy="${cy - 3}" r="2.6" fill="#fff" opacity=".35"/>`;
  }
  // A recessed face inside a bevelled metal rim, so the dial reads as an
  // object with depth rather than lines on the page.
  return `<svg class="gl-dial" viewBox="0 0 200 200" role="img" aria-label="${h(label)} ${h(centre)}">
    <defs>
      <radialGradient id="${uid}-face" cx="50%" cy="42%" r="60%">
        <stop offset="0" stop-color="#1c2533"/><stop offset=".7" stop-color="#0f141c"/>
        <stop offset="1" stop-color="#070a0f"/></radialGradient>
      <linearGradient id="${uid}-rim" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="#6b7686"/><stop offset=".45" stop-color="#2a313c"/>
        <stop offset=".55" stop-color="#1a1f27"/><stop offset="1" stop-color="#4a5361"/></linearGradient>
      <radialGradient id="${uid}-hub" cx="35%" cy="30%" r="75%">
        <stop offset="0" stop-color="#4b5565"/><stop offset="1" stop-color="#0d1117"/></radialGradient>
      <filter id="${uid}-sh" x="-30%" y="-30%" width="160%" height="160%">
        <feDropShadow dx="1.6" dy="2.4" stdDeviation="1.6" flood-color="#000" flood-opacity=".7"/></filter>
      <filter id="${uid}-glow" x="-20%" y="-20%" width="140%" height="140%">
        <feGaussianBlur stdDeviation="2.2" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
    </defs>
    <circle cx="100" cy="100" r="98" fill="url(#${uid}-rim)"/>
    <circle cx="100" cy="100" r="93" fill="url(#${uid}-face)"/>
    <circle cx="100" cy="100" r="93" fill="none" stroke="#000" stroke-opacity=".6" stroke-width="3"/>
    <path d="M30 62 A78 78 0 0 1 170 62" fill="none" stroke="#fff" stroke-opacity=".06" stroke-width="10"/>
    <path d="${arc(min, max, 87)}" fill="none" stroke="#05070a" stroke-width="7"/>
    <g filter="url(#${uid}-glow)">${bandArcs}</g>${ticks}${markLine}${needle}
    <text class="gl-dial-c" x="100" y="140" text-anchor="middle" font-size="26" font-weight="760" fill="var(--text)">${h(centre)}</text>
    <text x="100" y="156" text-anchor="middle" font-size="10" fill="var(--muted)">${h(unit || "")}</text>
    ${sub ? `<text x="100" y="171" text-anchor="middle" font-size="10" font-weight="650" fill="${sub.colour || "var(--muted)"}">${h(sub.text)}</text>` : ""}
  </svg>`;
}

// Vertical bars with their values on top. HTML rather than SVG so the bars
// stretch to whatever panel they are given; mark draws a dashed reference
// line (e.g. rated Wh/km) labelled at its left end, clear of the bars.
function glVBars(items, { mark = null, digits = 0 } = {}) {
  const vals = items.map((it) => (Number.isFinite(+it.value) ? +it.value : null));
  const top = Math.max(1, ...vals.filter((x) => x != null), mark || 0) * 1.15;
  const pct = (x) => (x / top * 100).toFixed(1);
  const cols = items.map((it, k) => {
    const v = vals[k];
    return `<div class="gl-vcol">
      <div class="gl-vslot">${v == null ? "" : `<div class="gl-vbar" style="height:${pct(v)}%;background:${it.colour || "var(--accent-2)"}">
        <span>${fmt(v, digits)}</span></div>`}</div>
      <div class="gl-vlab">${h(it.label)}</div></div>`;
  }).join("");
  const m = mark ? `<div class="gl-vover"><div class="gl-vmark" style="bottom:${pct(mark)}%">
      <span>rated ${fmt(mark)}</span></div></div>` : "";
  return `<div class="gl-vbars"><div class="gl-vplot">${m}${cols}</div></div>`;
}

// Horizontal bars that grow from the rated line: left and green for below
// rated, right and amber for above, each labelled with its Wh/km and its
// difference. Bars from zero all look alike when every value is 150-180;
// from the rated line the difference is the length.
function glHBars(items, { mark, digits = 0 } = {}) {
  const diffs = items.map((it) => (Number.isFinite(+it.value) && mark ? (+it.value - mark) / mark * 100 : null));
  const span = Math.max(10, ...diffs.filter((x) => x != null).map(Math.abs)) * 1.1;
  const rows = items.map((it, k) => {
    const d = diffs[k], w = d == null ? 0 : Math.abs(d) / span * 50;
    const bar = d == null ? "" : `<span class="gl-hbar ${d > 0 ? "up" : "down"}"
      style="${d > 0 ? "left:50%" : `right:50%`};width:${w.toFixed(1)}%"></span>`;
    return `<div class="gl-hrow"><span class="gl-hlab">${h(it.label)}</span>
      <strong>${d == null ? "—" : fmt(+it.value, digits)} <small class="${d > 0 ? "tone-warn" : "tone-good"}">${
        d == null ? "" : `${d > 0 ? "+" : ""}${fmt(d, 0)}%`}</small></strong>
      <span class="gl-htrack">${bar}<i class="gl-hmark"></i></span></div>`;
  }).join("");
  return `<div class="gl-hbars">${rows}
    <div class="gl-hnote"><span>◂ better</span><span>rated ${fmt(mark)}</span><span>worse ▸</span></div></div>`;
}

// --- More shapes, so no two Glance pages look alike ----------------------
let glSvgSeq = 0;
const glPolar = (cx, cy, r, deg) => {
  const a = (deg - 90) * Math.PI / 180;
  return [cx + r * Math.cos(a), cy + r * Math.sin(a)];
};
function glArcPath(cx, cy, r, a0, a1) {
  const [x0, y0] = glPolar(cx, cy, r, a0), [x1, y1] = glPolar(cx, cy, r, a1);
  return `M${x0.toFixed(1)} ${y0.toFixed(1)} A${r} ${r} 0 ${a1 - a0 > 180 ? 1 : 0} 1 ${x1.toFixed(1)} ${y1.toFixed(1)}`;
}

// A 180-degree gauge with a bright fill arc rather than a needle.
function glHalf({ value, min, max, bands = [], centre, unit, sub, colour }) {
  const id = `gh${++glSvgSeq}`, cl = (x) => Math.max(min, Math.min(max, x));
  const deg = (x) => -90 + (cl(x) - min) / (max - min) * 180;
  const zero = min < 0 && max > 0 ? deg(0) : -90;
  const v = value == null ? null : deg(+value);
  const ticks = Array.from({ length: 11 }, (_, k) => {
    const a = -90 + k * 18, [x1, y1] = glPolar(110, 112, 96, a), [x2, y2] = glPolar(110, 112, k % 5 ? 90 : 84, a);
    return `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="var(--muted)" stroke-width="${k % 5 ? 1 : 2}"/>`;
  }).join("");
  return `<svg class="gl-shape" viewBox="0 0 220 150" role="img" aria-label="${h(centre)} ${h(unit)}">
    <defs><filter id="${id}" x="-20%" y="-20%" width="140%" height="140%"><feGaussianBlur stdDeviation="3" result="b"/>
      <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>
    <path d="${glArcPath(110, 112, 100, -90, 90)}" fill="none" stroke="#3a4352" stroke-width="3"/>
    <path d="${glArcPath(110, 112, 76, -90, 90)}" fill="none" stroke="#0a0d12" stroke-width="22"/>
    ${bands.map((b) => `<path d="${glArcPath(110, 112, 104, deg(b.from), deg(b.to))}" fill="none" stroke="${b.colour}" stroke-width="3" opacity=".8"/>`).join("")}
    ${v != null && v !== zero ? `<path d="${glArcPath(110, 112, 76, Math.min(zero, v), Math.max(zero, v))}" fill="none" stroke="${colour}" stroke-width="18" filter="url(#${id})"/>` : ""}
    ${ticks}
    <text x="110" y="100" text-anchor="middle" font-size="30" font-weight="780" fill="var(--text)">${h(centre)}</text>
    <text x="110" y="122" text-anchor="middle" font-size="11" fill="var(--muted)">${h(unit)}</text>
    ${sub ? `<text x="110" y="142" text-anchor="middle" font-size="11" font-weight="650" fill="${sub.colour || "var(--muted)"}">${h(sub.text)}</text>` : ""}
  </svg>`;
}

// A battery drawn as cells, the filled ones lit.
function glBatteryShape(pct, colour, big, small) {
  const p = Math.max(0, Math.min(100, +pct || 0)), cells = 10, lit = Math.round(p / 100 * cells);
  const cell = Array.from({ length: cells }, (_, k) => {
    const y = 236 - (k + 1) * 21, on = k < lit;
    return `<rect x="36" y="${y}" width="88" height="17" rx="3" fill="${on ? colour : "#121821"}"
      opacity="${on ? .55 + .45 * (k + 1) / cells : 1}" ${on ? `style="filter:drop-shadow(0 0 4px ${colour})"` : ""}/>`;
  }).join("");
  return `<svg class="gl-shape gl-shape-tall" viewBox="0 0 160 250" role="img" aria-label="${h(big)}">
    <rect x="60" y="4" width="40" height="12" rx="3" fill="#3a4352"/>
    <rect x="26" y="14" width="108" height="230" rx="14" fill="#0b0f15" stroke="#4a5462" stroke-width="3"/>
    <rect x="30" y="18" width="100" height="222" rx="11" fill="none" stroke="#000" stroke-opacity=".6"/>
    ${cell}
    <text x="80" y="128" text-anchor="middle" font-size="30" font-weight="800" fill="#fff" style="paint-order:stroke" stroke="#000" stroke-width="4" stroke-opacity=".6">${h(big)}</text>
    <text x="80" y="150" text-anchor="middle" font-size="11" fill="#e6e9ef" style="paint-order:stroke" stroke="#000" stroke-width="3" stroke-opacity=".6">${h(small)}</text>
  </svg>`;
}

// A donut of parts, with a figure in the hole and a legend under it.
function glDonut(parts, centre, unit) {
  const tot = parts.reduce((a, x) => a + (x.v > 0 ? x.v : 0), 0);
  let a = 0;
  const segs = tot > 0 ? parts.filter((x) => x.v > 0).map((x) => {
    const span = x.v / tot * 360, a0 = a + 1.5, a1 = a + span - 1.5;
    a += span;
    return span >= 359.9 ? `<circle cx="100" cy="100" r="74" fill="none" stroke="${x.colour}" stroke-width="24"/>`
      : `<path d="${glArcPath(100, 100, 74, a0, Math.max(a0 + .5, a1))}" fill="none" stroke="${x.colour}" stroke-width="24"/>`;
  }).join("") : "";
  return `<div class="gl-donut"><svg class="gl-shape" viewBox="0 0 200 200" role="img" aria-label="${h(centre)} ${h(unit)}">
      <circle cx="100" cy="100" r="74" fill="none" stroke="#0a0d12" stroke-width="30"/>
      <g style="filter:drop-shadow(0 0 6px rgba(255,255,255,.12))">${segs}</g>
      <circle cx="100" cy="100" r="56" fill="#0d1219" stroke="#2c3440" stroke-width="2"/>
      <text x="100" y="104" text-anchor="middle" font-size="30" font-weight="800" fill="var(--text)">${h(centre)}</text>
      <text x="100" y="124" text-anchor="middle" font-size="11" fill="var(--muted)">${h(unit)}</text></svg>
    <div class="gl-legend">${parts.map((x) => `<span><b class="dot" style="background:${x.colour}"></b>${h(x.label)}<strong>${x.text}</strong></span>`).join("")}</div></div>`;
}

// Concentric rings, one per row, each filled to its share.
function glRings(rows, centre, unit) {
  const ring = (r, k) => {
    const rad = 82 - k * 18, p = Math.max(0, Math.min(1, r.share || 0));
    return `<circle cx="100" cy="100" r="${rad}" fill="none" stroke="#0a0d12" stroke-width="12"/>
      ${p > 0 ? `<path d="${glArcPath(100, 100, rad, 0, Math.max(1, p * 359.5))}" fill="none" stroke="${r.colour}" stroke-width="10" stroke-linecap="round" style="filter:drop-shadow(0 0 4px ${r.colour})"/>` : ""}`;
  };
  return `<div class="gl-donut"><svg class="gl-shape" viewBox="0 0 200 200" role="img" aria-label="${h(centre)} ${h(unit)}">
      ${rows.map(ring).join("")}
      <text x="100" y="104" text-anchor="middle" font-size="22" font-weight="800" fill="var(--text)">${h(centre)}</text>
      <text x="100" y="120" text-anchor="middle" font-size="9.5" fill="var(--muted)">${h(unit)}</text></svg>
    <div class="gl-legend">${rows.map((r) => `<span><b class="dot" style="background:${r.colour}"></b>${h(r.label)}<strong>${r.text}</strong></span>`).join("")}</div></div>`;
}

// A 24-hour clock with a radial bar per hour.
function glClock(byHour, colour, centre, unit) {
  const vals = Array.from({ length: 24 }, (_, k) => +(byHour[k] ?? byHour[String(k)] ?? 0) || 0);
  const mx = Math.max(...vals, 0.001);
  const bars = vals.map((v, k) => {
    const a = k * 15, len = v > 0 ? 6 + v / mx * 30 : 2;
    const [x1, y1] = glPolar(100, 100, 52, a), [x2, y2] = glPolar(100, 100, 52 + len, a);
    return `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"
      stroke="${v > 0 ? colour : "#2a313c"}" stroke-width="6" stroke-linecap="round" ${v > 0 ? `style="filter:drop-shadow(0 0 3px ${colour})"` : ""}/>`;
  }).join("");
  const lab = [0, 6, 12, 18].map((hr) => {
    const [x, y] = glPolar(100, 100, 40, hr * 15);
    return `<text x="${x.toFixed(1)}" y="${(y + 3.5).toFixed(1)}" text-anchor="middle" font-size="9" fill="var(--muted)">${hr}</text>`;
  }).join("");
  return `<svg class="gl-shape" viewBox="0 0 200 200" role="img" aria-label="${h(centre)} ${h(unit)}">
    <circle cx="100" cy="100" r="96" fill="#0b0f15" stroke="#3a4352" stroke-width="2"/>
    <circle cx="100" cy="100" r="90" fill="none" stroke="#000" stroke-opacity=".5" stroke-width="2"/>
    <circle cx="100" cy="100" r="50" fill="#0d1219" stroke="#2c3440"/>
    ${bars}${lab}
    <text x="100" y="102" text-anchor="middle" font-size="18" font-weight="800" fill="var(--text)">${h(centre)}</text>
    <text x="100" y="116" text-anchor="middle" font-size="8.5" fill="var(--muted)">${h(unit)}</text></svg>`;
}

// A hexagon badge: a grade, its score and a ring of progress round it.
function glBadge(score, grade, colour, caption) {
  const p = Math.max(0, Math.min(100, +score || 0));
  const hex = (r) => Array.from({ length: 6 }, (_, k) => glPolar(100, 100, r, k * 60).map((x) => x.toFixed(1)).join(",")).join(" ");
  const per = 6 * 84, dash = per * p / 100;
  return `<svg class="gl-shape" viewBox="0 0 200 210" role="img" aria-label="grade ${h(grade)} ${h(score)}">
    <polygon points="${hex(92)}" fill="#0b0f15" stroke="#3a4352" stroke-width="3"/>
    <polygon points="${hex(84)}" fill="none" stroke="#0a0d12" stroke-width="10"/>
    <polygon points="${hex(84)}" fill="none" stroke="${colour}" stroke-width="8" stroke-dasharray="${dash.toFixed(1)} ${per}"
      style="filter:drop-shadow(0 0 5px ${colour})" transform="rotate(0 100 100)"/>
    <polygon points="${hex(66)}" fill="#121821" stroke="#2c3440" stroke-width="1.5"/>
    <text x="100" y="112" text-anchor="middle" font-size="48" font-weight="850" fill="${colour}" style="filter:drop-shadow(0 0 6px ${colour})">${h(grade || "—")}</text>
    <text x="100" y="138" text-anchor="middle" font-size="12" fill="var(--text)">${score == null ? "" : `${Math.round(p)} / 100`}</text>
    <text x="100" y="206" text-anchor="middle" font-size="11" fill="var(--muted)">${h(caption)}</text></svg>`;
}

// LED segment meters: a row of lit blocks per reading.
function glSegs(rows) {
  return `<div class="gl-segs">${rows.map((r) => {
    const n = 12, lit = Math.round(Math.max(0, Math.min(1, r.share || 0)) * n);
    return `<div class="gl-seg"><span>${h(r.label)}</span><strong>${r.text}</strong>
      <i>${Array.from({ length: n }, (_, k) => `<b class="${k < lit ? "on" : ""}" style="${k < lit ? `--sc:${typeof r.colour === "function" ? r.colour(k / n) : r.colour}` : ""}"></b>`).join("")}</i></div>`;
  }).join("")}</div>`;
}

// Speed (area) and power (line) over the last few minutes of the drive.
function glTrace(hist) {
  const W = 300, H = 92;
  if (!hist || hist.length < 2) {
    return `<div class="gl-trace"><div class="gl-trace-h"><span>Last 3 min</span></div>
      <div class="gl-trace-wait">building the trace…</div></div>`;
  }
  const t0 = hist[0].t, t1 = hist[hist.length - 1].t || t0 + 1;
  const vmax = Math.max(60, ...hist.map((p) => p.v));
  const kws = hist.filter((p) => p.kw != null).map((p) => p.kw);
  const kmax = Math.max(20, ...kws.map(Math.abs));
  const x = (t) => ((t - t0) / Math.max(1, t1 - t0) * W).toFixed(1);
  const yv = (v) => (H - 4 - v / vmax * (H - 12)).toFixed(1);
  const yk = (k) => (H / 2 - k / kmax * (H / 2 - 6)).toFixed(1);
  const area = `M0 ${H} ` + hist.map((p) => `L${x(p.t)} ${yv(p.v)}`).join(" ") + ` L${W} ${H} Z`;
  const kline = hist.filter((p) => p.kw != null).map((p, k) => `${k ? "L" : "M"}${x(p.t)} ${yk(p.kw)}`).join(" ");
  return `<div class="gl-trace"><div class="gl-trace-h"><span>Last 3 min</span>
      <span><b class="dot" style="background:#22d3ee"></b>speed <b class="dot" style="background:var(--amber)"></b>power</span></div>
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
      <line x1="0" x2="${W}" y1="${H / 2}" y2="${H / 2}" stroke="#2a3340" stroke-dasharray="3 4"/>
      <path d="${area}" fill="rgba(34,211,238,.18)" stroke="#22d3ee" stroke-width="1.6" vector-effect="non-scaling-stroke"/>
      ${kline ? `<path d="${kline}" fill="none" stroke="var(--amber)" stroke-width="2" vector-effect="non-scaling-stroke"/>` : ""}
    </svg></div>`;
}

// Wh/km over the last three minutes, each point averaged over the 15 s
// before it (energy over distance, not a one-second ratio), against the rated
// line: green under it, amber over it.
function glEffTrace(hist, rated) {
  const W = 300, H = 92, R = rated || 150;
  const n = (v) => Math.round(v).toLocaleString("en-US");
  const pts = [];
  for (let i = 1; i < (hist || []).length; i++) {
    let e = 0, d = 0;
    for (let j = i; j > 0 && hist[i].t - hist[j - 1].t <= 15; j--) {
      const dt = hist[j].t - hist[j - 1].t;
      if (dt <= 0 || dt > 10 || hist[j].kw == null) continue;
      e += hist[j].kw * dt / 3600;
      d += hist[j].v * dt / 3600;
    }
    pts.push({ t: hist[i].t, w: d > 0.02 ? e * 1000 / d : null });
  }
  const shown = pts.filter((p) => p.w != null);
  const head = (now) => `<div class="gl-trace-h"><span>Wh/km<i data-opt="1"> · last 3 min</i></span>
      <span>${now != null ? `<strong class="lv ${now > R ? "warn" : "good"}">${n(now)}</strong><i data-opt="2"> now</i> · ` : ""}<i data-opt="3">rated </i>${n(R)}</span></div>`;
  if (shown.length < 2) {
    return `<div class="gl-trace">${head(null)}<div class="gl-trace-wait">building the trace…</div></div>`;
  }
  const lo = Math.min(...shown.map((p) => p.w)), hi = Math.max(...shown.map((p) => p.w));
  // The rated line sits near the middle; a spike past the window is drawn at its edge.
  const top = Math.min(Math.max(hi, R * 1.6), R * 2.5), bot = Math.max(Math.min(lo, R * 0.4), -R * 0.5);
  const t0 = hist[0].t, t1 = hist[hist.length - 1].t || t0 + 1;
  const x = (t) => ((t - t0) / Math.max(1, t1 - t0) * W).toFixed(1);
  const y = (w) => (4 + (top - Math.max(bot, Math.min(top, w))) / (top - bot) * (H - 8)).toFixed(1);
  const yr = y(R);
  let path = "", open = false;
  for (const p of pts) {
    if (p.w == null) { open = false; continue; }
    path += `${open ? "L" : "M"}${x(p.t)} ${y(p.w)} `;
    open = true;
  }
  const uid = `ge${++glDialSeq}`;
  return `<div class="gl-trace">${head(shown[shown.length - 1].w)}
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
      <defs><clipPath id="${uid}-a"><rect x="0" y="0" width="${W}" height="${yr}"/></clipPath>
        <clipPath id="${uid}-b"><rect x="0" y="${yr}" width="${W}" height="${H}"/></clipPath></defs>
      <rect x="0" y="0" width="${W}" height="${yr}" fill="rgba(245,158,11,.07)"/>
      <rect x="0" y="${yr}" width="${W}" height="${H - yr}" fill="rgba(34,197,94,.07)"/>
      <line x1="0" x2="${W}" y1="${yr}" y2="${yr}" stroke="#cfe8ff" stroke-width="1.2" stroke-dasharray="5 4" opacity=".7" vector-effect="non-scaling-stroke"/>
      <path d="${path}" fill="none" stroke="var(--amber)" stroke-width="2.2" clip-path="url(#${uid}-a)" vector-effect="non-scaling-stroke"/>
      <path d="${path}" fill="none" stroke="var(--green)" stroke-width="2.2" clip-path="url(#${uid}-b)" vector-effect="non-scaling-stroke"/>
    </svg></div>`;
}

function glBox(label, value, unit, tone = "") {
  return `<div class="gl-box ${tone}"><span class="gl-box-l">${h(label)}</span>
    <span class="gl-box-v">${value}<small>${h(unit || "")}</small></span></div>`;
}

function glSplit(parts) {
  const tot = parts.reduce((a, p) => a + (p.v > 0 ? p.v : 0), 0);
  const seg = parts.map((p) => tot > 0 && p.v > 0
    ? `<span style="width:${(p.v / tot * 100).toFixed(1)}%;background:${p.colour}"></span>` : "").join("");
  const legend = parts.map((p) => `<span><b class="dot" style="background:${p.colour}"></b>${h(p.label)}
    <strong>${p.text}</strong></span>`).join("");
  return `<div class="gl-split">${seg || '<span style="width:100%;background:var(--panel-2)"></span>'}</div>
    <div class="gl-legend">${legend}</div>`;
}

const GLANCE_TABS = [
  { id: "live", label: "Live", c: "#22d3ee", ico: '<circle cx="12" cy="12" r="2.5"/><path d="M7.8 7.8a6 6 0 0 0 0 8.4M16.2 7.8a6 6 0 0 1 0 8.4M5 5a10 10 0 0 0 0 14M19 5a10 10 0 0 1 0 14"/>' },
  { id: "drive", label: "Drive", c: "var(--accent-2)", ico: '<path d="M4 15a8 8 0 1 1 16 0"/><path d="m12 15 4-5"/>' },
  { id: "eff", label: "Efficiency", c: "var(--amber)", ico: '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>' },
  { id: "battery", label: "Battery", c: "var(--green)", ico: '<rect x="2" y="7" width="16" height="10" rx="2.5"/><path d="M21 10.5v3"/>' },
  { id: "trips", label: "Trips", c: "var(--teal)", ico: '<circle cx="12" cy="12" r="9"/><path d="m15.9 8.1-2.2 5.6-5.6 2.2 2.2-5.6 5.6-2.2Z"/>' },
  { id: "charge", label: "Charging", c: "var(--violet)", ico: '<path d="M13 2.5 4 13.5h7l-1 8 9-11h-7l1-8Z"/>' },
  { id: "parked", label: "Parked", c: "#38bdf8", ico: '<rect x="4" y="3" width="16" height="18" rx="3"/><path d="M10 17V8h3a2.5 2.5 0 0 1 0 5h-3"/>' },
  { id: "cost", label: "Cost", c: "#ff6b70", ico: '<circle cx="12" cy="12" r="9"/><path d="M15 9.5c-.5-1-1.6-1.5-3-1.5-1.7 0-3 .8-3 2s1.3 1.7 3 2 3 .8 3 2-1.3 2-3 2c-1.4 0-2.5-.5-3-1.5M12 6.5v1.5M12 16v1.5"/>' },
  { id: "tips", label: "Tips", c: "#facc15", ico: '<path d="M9.5 18.5h5M10.5 21.5h3"/><path d="M15.1 14.2c.2-1 .7-1.8 1.4-2.5A4.9 4.9 0 0 0 18 8.2a6 6 0 0 0-12 0c0 1.3.5 2.5 1.5 3.5.7.7 1.2 1.5 1.4 2.5"/>' },
];
// The Live page's feed: pushed from the server's in-memory stream while the
// page is on screen (see glLivePoll and /api/live/stream); the car sends the
// drive fields every second.
// Instant kW and Wh/km come from pack voltage x current when the car streams
// them, else from the change in energy and odometer between two polls at
// least 20 s apart.
const glLiveState = { data: null, inst: null, prev: null, timer: null, lastStart: null, sign: 0, hist: [],
  es: null, esQuery: "", esOpened: 0, esLast: 0, wh: null, whKey: null, acc: 0, speeds: [] };
// The last reading from an earlier visit, if recent enough to be worth showing
// for the moment before the stream's first frame arrives.
try {
  const kept = JSON.parse(localStorage.getItem("glLive") || "null");
  if (kept && kept.L && Date.now() - kept.at < 10 * 60 * 1000) {
    // Its age was right when it was saved; add the time since.
    if (kept.L.now && kept.L.now.age_sec != null) kept.L.now.age_sec += Math.round((Date.now() - kept.at) / 1000);
    glLiveState.data = kept.L;
    // Reopened with no signal, no frame would ever set this, and Auto Spot's
    // no-signal check waited on it for good.
    glLiveState.recvAt = Date.now();
  }
} catch (_) { /* nothing kept */ }
function glanceVisible() {
  const el = document.getElementById("glance");
  return !!el && getComputedStyle(el).display !== "none";
}
// Keep the screen on while the Live page is showing (Screen Wake Lock), so a
// phone in a mount does not dim and lock mid-drive. Released as soon as the
// page is left, the phone turned upright or the app put away; the browser
// drops the lock itself when the app is hidden, so it is asked for again on
// return. Unsupported browsers just carry on and the page says so.
const glWake = { lock: null, supported: "wakeLock" in navigator, failed: false, video: null, videoOn: false };
// iPhones drop or ignore the Wake Lock (it reports success but lets the
// screen sleep in a home-screen app before iOS 18.4), so there a muted,
// looping, inline video also plays while the Live page is up: iOS keeps the
// screen on during video playback.
const glWakeIOS = /iP(hone|ad|od)/.test(navigator.userAgent)
  || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
// From iOS 18.4 the Wake Lock holds in a home-screen app, so there the video
// plays only while no lock is held: the video, small as it is, is decoded and
// put on screen ten times a second for the whole drive. (iOS 26 still reports
// 18_x in its user agent, so 18.4 or later covers it.)
const glWakeIOSLockOk = (() => {
  const m = navigator.userAgent.match(/OS (\d+)_(\d+)/);
  return !!m && (+m[1] > 18 || (+m[1] === 18 && +m[2] >= 4));
})();
function glWakeVideo(on) {
  if (on) {
    if (!glWake.video) {
      const v = document.createElement("video");
      v.src = "/static/keepawake.mp4";
      v.muted = true; v.loop = true; v.playsInline = true;
      v.setAttribute("muted", ""); v.setAttribute("playsinline", ""); v.setAttribute("aria-hidden", "true");
      v.style.cssText = "position:fixed;left:0;bottom:0;width:1px;height:1px;opacity:.01;pointer-events:none";
      document.body.appendChild(v);
      glWake.video = v;
    }
    if (!glWake.videoOn) {
      const p = glWake.video.play();
      if (p && p.then) {
        p.then(() => { glWake.videoOn = true; })
          .catch(() => { glWake.videoOn = false; });   // blocked until a tap (Low Power Mode)
      }
    }
  } else if (glWake.video && glWake.videoOn) {
    glWake.video.pause();
    glWake.videoOn = false;
  }
}
function glWakeWanted() { return glanceTab === "live" && glanceVisible() && !document.hidden; }
// Watch-face dimming: after GL_DIM_MS on the Live page with no touch, all
// but the key readings (speed, gear, the trip figures, power, battery) fade
// to about a third, as a watch's always-on face does. On an OLED iPhone a
// dimmer pixel draws less power. A tap brings it all back for another spell.
//
// On by default every time the app opens. The chip at the bottom of the page
// switches it to "always bright" for the rest of that visit — for a phone on
// a cable in the car; reopening the app goes back to auto-dim.
// 5 s and 4 s from 14 Nov 2026 (were 10 and 8): in stop-go traffic the car's
// own events kept the screen bright for much of a drive.
const GL_DIM_MS = 5000;
const GL_DIM_EVENT_MS = 4000;
const GL_BRAKE_KMH_S = 10;   // about 0.28 g: firmer than the strongest regen
let glDimTimer = null;
const glDim = { off: false };
function glDimAllowed() { return !glDim.off; }
// The wake lasts GL_DIM_MS after a tap and GL_DIM_EVENT_MS after the car does
// something (brake, stop, gear change): in stop-go traffic those come every
// few seconds, and 15 s each left the screen bright most of the drive. A
// shorter wake never cuts short a longer one still running.
let glDimDeadline = 0;
function glDimArm(ms = GL_DIM_MS) {
  const due = Date.now() + ms;
  const dim = document.body.classList.contains("gl-dim");
  if (!dim && glDimTimer && due < glDimDeadline) return;
  clearTimeout(glDimTimer);
  glDimTimer = null;
  document.body.classList.remove("gl-dim");
  if (!glDimAllowed()) return;
  glDimDeadline = due;
  glDimTimer = setTimeout(() => { if (glWakeWanted() && glDimAllowed()) document.body.classList.add("gl-dim"); }, ms);
}
async function glWakeSync() {
  const want = glWakeWanted();
  // While the Live page holds the screen on, the decorative loops stop (see
  // .gl-eco in style.css): measured, they were nine-tenths of the page's work.
  document.body.classList.toggle("gl-eco", want);
  if (!want || !glDimAllowed()) { clearTimeout(glDimTimer); glDimTimer = null; document.body.classList.remove("gl-dim"); }
  else if (!glDimTimer && !document.body.classList.contains("gl-dim")) glDimArm();
  // Before 18.4 the video as before: started here, inside the tap that may
  // be needed to let it play.
  if (glWakeIOS && !glWakeIOSLockOk) glWakeVideo(want);
  if (want && !glWake.lock && glWake.supported) {
    try {
      glWake.lock = await navigator.wakeLock.request("screen");
      glWake.failed = false;
      glWake.lock.addEventListener("release", () => {
        glWake.lock = null;
        // Lost while still wanted: the video holds the screen until a new lock.
        if (glWakeIOS && glWakeWanted()) glWakeVideo(true);
      });
    } catch (_) { glWake.failed = true; }
  } else if (!want && glWake.lock) {
    try { await glWake.lock.release(); } catch (_) { /* already gone */ }
    glWake.lock = null;
  }
  if (glWakeIOS && glWakeIOSLockOk) glWakeVideo(want && !glWake.lock);
}
// A tap counts as the gesture iOS wants before it plays media, and lets a
// refused Wake Lock be asked for again.
document.addEventListener("pointerdown", () => { if (glWakeWanted()) { glWake.failed = false; glDimArm(); glWakeSync(); } }, { passive: true });
document.addEventListener("visibilitychange", () => { glWakeSync(); });
window.addEventListener("orientationchange", () => setTimeout(glWakeSync, 400));
// Turned sideways: connect the stream (and fetch once) now rather than on the
// next tick of the one-second loop.
let glLiveWasVisible = false;
window.addEventListener("resize", () => {
  const vis = glanceVisible();
  if (vis && !glLiveWasVisible && glanceTab === "live") glLivePoll();
  glLiveWasVisible = vis;
});
window.addEventListener("resize", () => setTimeout(glWakeSync, 400));

// Sideways, iOS keeps the camera's safe margin on both sides, though the
// camera (the Dynamic Island or notch) is on one only. Which one follows
// from the way the phone is turned: the page marks it, and style.css keeps
// the full margin on that side and a small one on the other, which gives
// the Live page's map and figures that width back.
function glNotchSide() {
  let a = typeof window.orientation === "number" ? window.orientation : null;
  if (a == null && screen.orientation && typeof screen.orientation.angle === "number") {
    a = screen.orientation.angle === 270 ? -90 : screen.orientation.angle;
  }
  const side = a === 90 ? "l" : a === -90 ? "r" : "";
  const root = document.documentElement;
  if ((root.dataset.notch || "") !== side) { if (side) root.dataset.notch = side; else delete root.dataset.notch; }
}
glNotchSide();
window.addEventListener("orientationchange", glNotchSide);
window.addEventListener("resize", glNotchSide);
if (screen.orientation && screen.orientation.addEventListener) screen.orientation.addEventListener("change", glNotchSide);

// The Wh/km on screen, moved on toward the newest figure by the time since it
// was last moved: two thirds of the way in GL_WH_EASE_S, half that
// once stopped, when the figure is compared with the car's.
// True while it still has a way to go.
const GL_WH_EASE_S = 3;
function glWhEase() {
  const g = glLiveState, t = Date.now(), dt = Math.max(0, (t - (g.whAt || t)) / 1000);
  g.whAt = t;
  if (g.wh == null || g.whTo == null) return false;
  g.wh += (g.whTo - g.wh) * (1 - Math.exp(-dt / (g.data && g.data.now && g.data.now.speed_kmh === 0 ? GL_WH_EASE_S / 2 : GL_WH_EASE_S)));
  if (Math.abs(g.whTo - g.wh) < 0.05) g.wh = g.whTo;
  return g.wh !== g.whTo;
}
function glWhPut(L) {
  if (L && L.trip && glLiveState.wh != null) L.trip.wh_per_km = L.trip.driving_wh_per_km = Math.round(glLiveState.wh * 10) / 10;
}

// One reading from the server, pushed or polled: fold it into the page.
function glLiveApply(L) {
  // An answer asked for before the newest one came in (a slow poll under weak
  // signal) is older than what is on screen: it put the old speed back. A
  // server clock set back is no reason to stop listening: a minute at most.
  const was = glLiveState.data && glLiveState.heard ? glLiveState.data.server_ts : null;
  if (was && L.server_ts && L.server_ts < was && was - L.server_ts < 60) return;
  const nw = L.now || {};
  // A new drive opens the Cockpit's trip computer on its first page.
  const tripStart = L.trip && L.trip.start_time;
  if (tripStart && tripStart !== glLiveState.tripStart) {
    glLiveState.tripStart = tripStart;
    if (typeof GL_VSCROLL !== "undefined") GL_VSCROLL.f = 0;
  }
  const p = glLiveState.prev;
  // Power and Wh/km from the energy reading over 20 s or more: the fallback
  // when the car does not stream pack voltage and current (then power_kw,
  // below, replaces it every second).
  if (L.driving && p && nw.ts && nw.ts - p.ts >= 20 && nw.energy_kwh != null && p.energy_kwh != null) {
    const dkwh = p.energy_kwh - nw.energy_kwh, dkm = (nw.odo_km || 0) - (p.odo_km || 0);
    const hours = (nw.ts - p.ts) / 3600;
    glLiveState.inst = { kw: dkwh >= 0 ? dkwh / hours : null, whkm: dkm > 0.05 ? dkwh * 1000 / dkm : null };
    glLiveState.prev = nw;
  } else if (!p || !L.driving || (nw.ts && nw.ts - p.ts > 300)) {
    glLiveState.prev = nw.ts ? nw : null;
    if (!L.driving) glLiveState.inst = null;
  }
  // Wh/km eased toward each new figure rather than jumped to it: the car's
  // own screen moves slowly, and a figure that leaps with every odometer tick
  // reads as noise. A new drive starts the average afresh. Eased by the
  // clock, and carried on between frames (glWhEase): eased by the frame, a car
  // that parked and went quiet left the figure stuck part of the way, 137 on
  // screen against the car's 148 (30 Dec).
  if (L.trip && L.trip.wh_per_km != null) {
    const key = L.trip.start_time;
    glWhEase();
    glLiveState.whTo = L.trip.wh_per_km;
    if (glLiveState.whKey !== key || glLiveState.wh == null) { glLiveState.whKey = key; glLiveState.wh = glLiveState.whTo; }
    glWhPut(L);
  } else { glLiveState.wh = glLiveState.whTo = null; }
  // Accelerating or slowing: this speed against the one about three seconds ago.
  {
    const now = Date.now(), v = nw.speed_kmh != null ? +nw.speed_kmh : null;
    const h = glLiveState.speeds = (glLiveState.speeds || []).filter((x) => now - x.t < 4000);
    if (v != null) h.push({ t: now, v });
    const old = h.length ? h[0].v : null;
    glLiveState.acc = v == null || old == null ? 0 : v - old > 2 ? 1 : v - old < -2 ? -1 : 0;
    // Braking wakes a dimmed screen. Lifting off in one-pedal driving slows
    // the car by up to about 0.2-0.25 g (7-9 km/h each second), so only a
    // faster drop counts as the brake pedal: GL_BRAKE_KMH_S, timed by the
    // car's own record times. Coming to a stop or changing gear wakes it too.
    const lv = glLiveState.lastV, lt = glLiveState.lastT, ls = glLiveState.lastShift;
    const dt = nw.ts && lt ? nw.ts - lt : 0;
    // Only while the pedal is unknown: once the car streams BrakePedal (the
    // relay's level-3 set), the pedal alone decides.
    // Once the car has sent its brake pedal this visit, only the pedal (and a
    // gear change) wakes the screen: slowing on regen or rolling to a stop
    // without the brake lit it up too (24 Nov). The slowing and the stop
    // stand in for the pedal only for a car that does not send it.
    if (nw.brake != null) glLiveState.brakeSeen = true;
    const noPedal = !glLiveState.brakeSeen;
    const braking = noPedal && nw.brake == null && v != null && lv != null && dt >= 0.5 && dt <= 2.5
      && (lv - v) / dt >= GL_BRAKE_KMH_S;
    // The pedal itself, when the car streams it, is the surest sign of all.
    // Each event wakes the screen once and starts the same wake; holding
    // the brake or standing still does not keep it bright. A press counts
    // when the pedal goes down (a release the car never sent expires on the
    // server after 2 minutes, so the next press is still seen).
    const pedal = nw.brake === true && glLiveState.lastBrake !== true;
    glLiveState.lastBrake = nw.brake;
    // A gear change, not the car's passing "invalid" gear (read as P).
    const sh = nw.gear_raw && !/^ShiftState[PRND]$/.test(nw.gear_raw) ? null : nw.shift;
    if (pedal || braking || (noPedal && v === 0 && lv > 0) || (sh && ls && sh !== ls)) glDimArm(GL_DIM_EVENT_MS);
    if (v != null && nw.ts) { glLiveState.lastV = v; glLiveState.lastT = nw.ts; }
    if (sh) glLiveState.lastShift = sh;
  }
  glLiveState.data = L;
  glLiveState.recvAt = Date.now();
  glLiveState.heard = true;
  try { spotAutoTick(L); } catch (_) { /* never in the way of the live page */ }
  // Kept on the phone so the next time it is turned sideways the page opens
  // on the last reading, not on an empty frame waiting for the stream.
  if (Date.now() - (glLiveState.saved || 0) > 5000) {
    glLiveState.saved = Date.now();
    try { localStorage.setItem("glLive", JSON.stringify({ at: Date.now(), L })); } catch (_) { /* private mode */ }
  }
  // The highest Wh/km of this drive, from moments at 30 km/h or more (below that
  // a few kW over a crawl reads as thousands).
  if (L.trip && L.trip.start_time !== glLiveState.maxKey) { glLiveState.maxKey = L.trip.start_time; glLiveState.maxWh = null; }
  if (!L.trip) { glLiveState.maxKey = null; glLiveState.maxWh = null; }
  if (nw.power_kw != null && nw.power_kw > 0 && (+nw.speed_kmh || 0) >= 30 && L.trip) {
    const w = nw.power_kw * 1000 / nw.speed_kmh;
    if (glLiveState.maxWh == null || w > glLiveState.maxWh) glLiveState.maxWh = w;
  }
  // No power reading (the car has stopped sending pack current: parked,
  // asleep), parked: nothing, not the last figure of the drive held on.
  const pwStale = !L.driving && nw.age_sec != null && nw.age_sec > 60;
  if ((nw.power_kw == null || pwStale) && !L.driving) glLiveState.inst = null;
  if (nw.power_kw != null && !pwStale) {
    const kw = nw.power_kw;
    const v = nw.speed_kmh || 0;
    glLiveState.inst = { kw, regen: kw < 0, whkm: v > 5 && kw > 0 ? kw * 1000 / v : null, measured: true };
  }
  // The last three minutes of speed and power, for the trace on the page.
  if (L.driving && nw.ts) {
    const hst = glLiveState.hist, lastT = hst.length ? hst[hst.length - 1].t : 0;
    if (nw.ts > lastT) hst.push({ t: nw.ts, v: +nw.speed_kmh || 0,
      kw: glLiveState.inst && glLiveState.inst.kw != null ? glLiveState.inst.kw : null });
    while (hst.length && hst[0].t < nw.ts - 180) hst.shift();
  } else if (!L.driving) glLiveState.hist = [];
  glLiveDraw();
}

// Readings running late. The car holds its readings while its mobile signal
// is weak and sends them in a burst when it reconnects (seen: 30-90 s late),
// so a quiet stream mid-drive means the screen is behind, not that nothing
// changed. Checked every second between frames: past GL_STALE_S the speed
// greys and a chip says so, until readings catch up.
// Standing still it is given GL_STILL_S: little changes then. Past that it is
// lost signal too (the car went quiet braking into a car park).
// The phone hears the server every 15 s at least; nothing for GL_PHONE_S with
// the page on screen is the phone's own signal, not the car's.
const GL_STALE_S = 5, GL_STILL_S = 30, GL_PHONE_S = 20;
const glStale = { since: 0, text: "" };
function glAge() {
  const nw = glLiveState.data && glLiveState.data.now;
  return !nw || nw.age_sec == null ? null : nw.age_sec + (Date.now() - (glLiveState.recvAt || Date.now())) / 1000;
}
// Marks a figure of this moment (power, Wh/km now) by its label: greyed with
// the speed once readings run late, where the drive's own totals stay.
const glNow = (label) => (/kW$|kW now$|Wh\/km now$/.test(label) ? " lv" : "");
const glAgo = (s) => (s < 120 ? `${Math.round(s)}s` : s < 5400 ? `${Math.round(s / 60)} min` : `${Math.round(s / 3600)} h`);
function glStatusText() {
  const L = glLiveState.data, age = glAge();
  if (!L) return "connecting…";
  if (!L.trip) return "parked · no drive in progress";
  return age == null ? "drive open" : age < 120 ? `live · updated ${glAgo(age)} ago` : `drive open · last heard ${glAgo(age)} ago`;
}
setInterval(() => {
  if (document.hidden) return;
  const L = glLiveState.data, nw = L && L.now, t = Date.now(), shown = glanceTab === "live" && glanceVisible();
  if (!shown) glStale.since = 0; else if (!glStale.since) glStale.since = t;
  const live = shown && L && L.driving && nw && nw.age_sec != null, age = live ? glAge() : 0;
  const stale = !!live && age > (nw.speed_kmh === 0 || nw.brake === true ? GL_STILL_S : GL_STALE_S);
  if (stale) {
    const phone = navigator.onLine === false || (t - Math.max(glLiveState.recvAt || 0, glStale.since)) / 1000 > GL_PHONE_S;
    glStale.text = phone ? "Phone Has No Signal" : age < 60 ? "Car Signal Weak · Catching Up" : `No Car Signal · ${glAgo(age)}`;
    const chip = document.querySelector(".glance .gl-stalechip");
    if (chip && chip.textContent !== glStale.text) chip.textContent = glStale.text;
  }
  if (stale !== document.body.classList.contains("gl-stale")) {
    document.body.classList.toggle("gl-stale", stale);
    glFootFit(document);
  }
  // The "updated Ns ago" line keeps counting between frames too.
  if (live) {
    const el = document.querySelector(".glance .gl-live"), txt = el && el.lastChild;
    if (txt && txt.nodeType === 3 && txt.textContent !== glStatusText()) txt.textContent = glStatusText();
  }
  // Nothing comes in, but the clock, the arrival time and the rest still move.
  // Wh/km too, until it has reached the car's last figure.
  const easing = shown && L && L.trip && glLiveState.wh !== glLiveState.whTo;
  if (easing) { glWhEase(); glWhPut(L); }
  if (shown && L && (easing || t - glDrawLast > 10000)) glLiveDraw();
}, 1000);

// Frames can arrive several times a second; one redraw serves them all, at
// most about five a second (one while dimmed), so a busy stream does not cost the phone layout
// work for every record.
let glDrawTimer = null, glDrawLast = 0;
let glDrawGap = 0;
function glLiveDraw() {
  // Dimmed, the screen is only a glance: one redraw a second is plenty and
  // saves the phone most of the layout work. A frame that wakes it (brake,
  // gear change) arrives while a one-second timer may be pending: that timer
  // is replaced by a short one, so the wake is never a second late.
  const gap = document.body.classList.contains("gl-dim") ? 1000 : 200;
  if (glDrawTimer) {
    if (gap >= glDrawGap) return;
    clearTimeout(glDrawTimer);
  }
  glDrawGap = gap;
  const wait = Math.max(0, gap - (Date.now() - glDrawLast));
  glDrawTimer = setTimeout(() => {
    glDrawTimer = null;
    glDrawLast = Date.now();
    if (lastData && glanceTab === "live" && glanceVisible()) renderGlance(lastData);
  }, wait);
}

function glLiveQuery() {
  const q = new URLSearchParams();
  const cap = lastData && lastData.vehicle && lastData.vehicle.usable_capacity_kwh;
  if (cap) q.set("capacity_kwh", cap);
  if (lastData && lastData.vehicle && lastData.vehicle.vin) q.set("vin", lastData.vehicle.vin);
  return q.toString();
}

// The Live page is fed by a stream the server pushes down the moment each
// record reaches it from the car — no polling interval between the car and
// the screen. The stream is open only while the Live page is on screen. If it
// cannot connect (an old browser, a proxy in the way), the page asks once a
// second instead. Either way the server answers from memory, never the
// database.
async function glLivePoll() {
  clearTimeout(glLiveState.timer);
  glWakeSync();
  const want = glanceTab === "live" && glanceVisible() && !document.hidden;
  const es = glLiveState.es;
  // The static demo has no server and no car: no stream to open and nothing
  // to ask (else a failed request every second while Live is on screen).
  if (STATIC_MODE) { glLiveState.timer = setTimeout(glLivePoll, 1000); return; }
  if (!want) {
    if (es) { es.close(); glLiveState.es = null; }
    glLiveState.timer = setTimeout(glLivePoll, 1000);
    return;
  }
  const q = glLiveQuery();
  if (window.EventSource && (!es || es.readyState === 2 || glLiveState.esQuery !== q)) {
    if (es) es.close();
    const s = new EventSource("/api/live/stream?" + q);
    glLiveState.es = s;
    glLiveState.esQuery = q;
    glLiveState.esOpened = Date.now();
    s.onmessage = (e) => {
      glLiveState.esLast = Date.now();
      try { glLiveApply(JSON.parse(e.data)); } catch (_) { /* a bad frame: wait for the next */ }
    };
  }
  // No frame from the stream for 20 s (it sends one at least every 15 s):
  // fall back to asking, and let the stream retry on its own.
  const live = glLiveState.es;
  const quiet = !live || !glLiveState.esLast || glLiveState.esLast < glLiveState.esOpened
    || Date.now() - Math.max(glLiveState.esLast || 0, glLiveState.esOpened || 0) > 20000;
  if (quiet) {
    try {
      const asked = Date.now();
      glLiveApply(await jsonIn("/api/live?view=1&" + q, 8000));
      // The server answers, yet the stream has been silent for 45 s: it hangs on
      // a connection that is gone. Opened anew.
      if (glLiveState.es === live && live && asked - Math.max(glLiveState.esLast || 0, glLiveState.esOpened || 0) > 45000) { live.close(); glLiveState.es = null; }
    } catch (_) { /* offline: try again shortly */ }
  }
  glLiveState.timer = setTimeout(glLivePoll, 1000);
}
setTimeout(glLivePoll, 1500);
// A drive starting opens the Live page once, so turning the phone sideways
// in the car lands on it; any tab chosen after that is left alone.
function glAutoLive(d) {
  const st = d && d.live_trip && d.live_trip.start_time;
  if (st && st !== glLiveState.lastStart) {
    glLiveState.lastStart = st;
    glanceTab = "live";
  }
}

// Swipeable Live designs. 0 is the Cockpit (the page this app has always had);
// the others show the same readings differently, each for a different glance:
// a huge speed, the energy flow, or the trip in big figures. Swipe left or
// right on the Live page, or tap the dots.
const GL_SKINS = ["Cockpit", "HUD", "Energy", "Trip", "Night", "Dial", "Range", "Mix", "Round Mix", "Stack", "Lines", "Graph", "Digital Mix", "Power", "Efficiency", "Map"];
// Two rows of designs. Up and down: the three GAUGE designs, each with the
// odometer, a dial or ring and several readings together. Left and right: the
// rest, one reading or one theme at a time.
const GL_COMBO = [0, 8, 5];     // Cockpit, Round Mix, Dial
const GL_SINGLE = [1, 4, 10, 6, 3, 13, 14, 12, 7, 9, 2, 11, 15]; // HUD, Night, Lines, Range, Trip, Power, Efficiency, Digital Mix, Mix, Stack, Energy, Graph, Map
let glLiveSkin = 0;
function glSkinSet(id, from) {
  glLiveSkin = GL_SKINS[id] ? id : 0;
  try { localStorage.setItem("glLiveSkin", String(glLiveSkin)); } catch (_) { /* private mode */ }
  glDimArm();
  if (typeof lastData !== "undefined" && lastData) renderGlance(lastData);
  // The new design slides in from the side the swipe came from (once; the
  // animation is off while the screen is dimmed or in eco mode).
  const pageEl = from && document.querySelector("#glance .gl-alt");
  if (pageEl) pageEl.classList.add("gl-in-" + from);
}
// Axis "h" walks the single designs, "v" the combinations. Coming from the
// other row, a swipe enters this one at its first design.
function glSkinStep(axis, dir) {
  const list = axis === "h" ? GL_SINGLE : GL_COMBO;
  const at = list.indexOf(glLiveSkin);
  glSkinSet(at < 0 ? list[0] : list[(at + dir + list.length) % list.length],
    axis === "h" ? (dir > 0 ? "r" : "l") : (dir > 0 ? "b" : "t"));
}
const glSkinColour = (x) => (x > 140 ? "#e040fb" : x > 120 ? "#ff3b3b" : x > 100 ? "#ff8a1f"
  : x > 80 ? "#ffe03a" : x > 60 ? "#2ee86a" : x > 30 ? "#19e3f5" : "#3d7bff");
const glSkinDots = () => {
  const dot = (id, cls) => `<button type="button" class="${cls}${id === glLiveSkin ? " on" : ""}" data-gl-skin="${id}" title="${GL_SKINS[id]}" aria-label="${GL_SKINS[id]}"></button>`;
  return `<span class="gl-dots" role="tablist" aria-label="Live design">${GL_SINGLE.map((id) => dot(id, "")).join("")}<i></i>${GL_COMBO.map((id) => dot(id, "cb")).join("")}</span>`;
};

// Every design opens with the same slim strip of the things worth a glance
// while driving: the time, the outside temperature, whether the climate is
// on, and (when a destination is known) the arrival. The least important
// are dropped first on a narrow screen (see glKeyFit).
function glKeyBar(c) {
  const { t, nw } = c;
  const now = new Date();
  const hh = String(now.getHours()).padStart(2, "0") + ":" + String(now.getMinutes()).padStart(2, "0");
  // The mix designs and the Dial carry the odometer as a row of drums (Round
  // Mix, Digital Mix and the Cockpit already show it in their own way).
  const odoChip = [7, 9, 2, 11, 5].includes(c.skin) && c.odo != null
    ? `<span class="gl-kb gl-kodo"><em>Odo km</em><span class="gl-drum">${String(Math.round(c.odo)).split("").map((d) => `<b>${d}</b>`).join("")}</span></span>` : "";
  const chips = [
    odoChip,
    `<span class="gl-kb"><em>Time</em><b>${hh}</b></span>`,
    // Not on the Dial: its battery gauge shows the range already.
    c.skin !== 5 && (c.rangeHere != null || c.range != null) ? `<span class="gl-kb gl-opt"><em>Range</em><b>${c.n(c.rangeHere != null ? c.rangeHere : c.range)} km</b></span>` : "",
    nw.out_temp != null ? `<span class="gl-kb gl-opt"><em>Outside</em><b>${c.n(nw.out_temp, 0)}°C</b></span>` : "",
    // The car's own navigation when a destination is set; else the app's
    // guess at the nearest saved place.
    c.nav && c.nav.minutes != null
      ? `<span class="gl-kb gl-opt"><em>Arrive${c.nav.name ? " " + c.h(glNavName(c.nav.name)) : ""}</em><b>${glClockIn(c.nav.minutes)}</b></span>`
      : t && t.eta ? `<span class="gl-kb gl-opt"><em>ETA ${c.h(t.eta.place)}</em><b>${c.n(t.eta.eta_min)} min</b></span>` : "",
    nw.climate_on != null ? `<span class="gl-kb gl-opt"><em>Climate</em><b>${nw.climate_on ? "on" : "off"}</b></span>` : "",
    // Not on designs that already show it (Energy's tile, Dial's and Round
    // Mix's side bars): the same figure twice on one screen.
    t && t.regen_kwh != null && ![2, 5, 8].includes(c.skin) ? `<span class="gl-kb gl-opt"><em>Regen</em><b>${c.n(t.regen_kwh, 2)} kWh</b></span>` : "",
    // In the Regen chip's place on those designs: what this drive has cost
    // so far, which none of them shows anywhere else.
    t && t.energy_kwh != null && glCost(t.energy_kwh) != null && [2, 5, 8].includes(c.skin)
      ? `<span class="gl-kb gl-opt"><em>Cost</em><b>${glCostText(t.energy_kwh) === "free" ? "free" : `${c.h(c.cur)} ${glCostText(t.energy_kwh)}`}</b></span>` : "",
    // Parked: charging now, else when the car last charged and to what.
    !t && nw.charging ? `<span class="gl-kb gl-opt"><em>Charging</em><b>${nw.power_kw != null ? c.n(Math.abs(nw.power_kw), 1) + " kW" : "now"}</b></span>` : "",
    !t && !nw.charging ? glLastChargeChip(c) : "",
  ];
  return `<div class="gl-keybar">${chips.join("")}</div>`;
}
// A few figures in the header strip, beside the car's name (the Cockpit:
// what its trip computer has no room for). [label, value] pairs, empty ones
// skipped; the last give way first when the strip is short (glFitSized).
function glHeadChips(list) {
  const chips = list.filter(Boolean).map(([k, v]) => `<span class="gl-kb gl-hc"><em>${h(k)}</em><b>${v}</b></span>`).join("");
  return chips ? `<span class="gl-hchips">${chips}</span>` : "";
}
function glLastChargeChip(c) {
  const lc = lastData && lastData.last_charge;
  const at = lc && Date.parse(lc.end_time || lc.start_time || "");
  if (!at) return "";
  const hrs = Math.max(0, (Date.now() - at) / 3600000);
  const ago = hrs < 1 ? "just now" : hrs < 48 ? `${Math.round(hrs)} h ago` : `${Math.round(hrs / 24)} d ago`;
  // Kept when space is short: the range and outside chips give way first.
  return `<span class="gl-kb"><em>Charged</em><b>${ago}${lc.end_soc != null ? " · " + c.n(lc.end_soc) + "%" : ""}</b></span>`;
}
function glAltSkin(skin, c) {
  c.skin = skin; c.h = h;
  // The whole page takes the speed's colour: --spd for borders, bars and the
  // speed line along the top, --spdp (0-100) for how long that line is.
  const sp = c.spd != null && c.spd > 0.5 ? c.spd : 0;
  const spCol = glSkinColour(sp);
  return `<div class="gl-page gl-altwrap" style="--spd:${spCol};--spdp:${Math.min(100, sp / 160 * 100).toFixed(1)}">${glKeyBar(c)}${glAltPage(skin, c)}</div>`;
}
// P R N D under the round gauge: moved so its centre line is the footer dots' centre line, whatever the phone.
// The footer row (live status, Auto Dim, dots) centred in the gap between the page above it and the
// frame's bottom strip, measured on each phone.
function glFootCentre(root) {
  const r = root || document, f = r.querySelector(".glance .gl-foot"), body = r.querySelector(".glance .gl-body"), strip = r.querySelector(".glance .gl-frame .strip.bot");
  if (!f || !body || !strip) return;
  f.style.transform = "";
  const fb = f.getBoundingClientRect(), bb = body.getBoundingClientRect(), sb = strip.getBoundingClientRect();
  const want = bb.bottom + ((sb.top - bb.bottom) - fb.height) / 2, dy = want - fb.top;
  if (dy > 0.5 && dy < 14) f.style.transform = `translateY(${dy.toFixed(1)}px)`;
}
function glGearAlign(root) {
  const g = (root || document).querySelector(".glance .gl-gearrow"), d = (root || document).querySelector(".glance .gl-dots button");
  if (!g || !d) return;
  g.style.transform = "translateX(-50%)";
  const b = g.querySelector("b");
  if (!b) return;
  const gb = b.getBoundingClientRect(), db = d.getBoundingClientRect();
  const dy = (db.top + db.height / 2) - (gb.top + gb.height / 2);
  if (Math.abs(dy) > 0.2 && Math.abs(dy) < 40) g.style.transform = `translateX(-50%) translateY(${dy.toFixed(1)}px)`;
  // On a narrow screen (a foldable's cover) the footer has no gap between
  // Auto Dim and the dots: then the row sits just above the footer, under the dial.
  const f = (root || document).querySelector(".glance .gl-foot");
  const gr = g.getBoundingClientRect();
  const hit = f && [...f.children].some((c) => { const r = c.getBoundingClientRect();
    return r.width && r.left < gr.right + 6 && r.right > gr.left - 6 && r.top < gr.bottom && r.bottom > gr.top; });
  if (!hit) return;
  g.style.transform = "translateX(-50%)";
  const g0 = g.getBoundingClientRect(), fb = f.getBoundingClientRect();
  g.style.transform = `translateX(-50%) translateY(${(fb.top - 6 - g0.bottom).toFixed(1)}px)`;
}
function glKeyFit(root) {
  const f = (root || document).querySelector(".glance .gl-keybar");
  if (!f) return;
  const opt = [...f.querySelectorAll(".gl-opt")];
  opt.forEach((e) => { e.style.display = ""; });
  for (let i = opt.length - 1; i >= 0 && f.scrollWidth > f.clientWidth + 1; i--) opt[i].style.display = "none";
}

// A 3D round gauge: metal bezel, glass dome, glowing speed ring, engraved
// marks and the speed set into it. `odo` set: a mechanical odometer in the
// dome; `needle` set: a needle with a shadow instead.
function glGauge3D(spd, col, nw, odo, needle) {
  const num = spd != null ? String(Math.round(spd)) : "—";
  const MAXV = 160, A0 = 135, SW = 270, cx = 100, cy = 100;
  const v = spd != null ? Math.max(0, Math.min(MAXV, spd)) : 0;
  const ang = (x) => A0 + x / MAXV * SW;
  // The whole scale always shows its colours, dimly; the part up to the
  // speed is lit and glows. A stopped car still has a colourful dial.
  let ring = "", ringLit = "";
  for (let k = 0; k < 48; k++) {
    const x0 = k / 48 * MAXV, x1 = (k + 1) / 48 * MAXV, on = spd != null && x0 + 1.5 <= v;
    const seg = `<path d="${glArcPath(cx, cy, 86, ang(x0) + 90.5, ang(x1) + 89.5)}" fill="none" stroke="${glSkinColour(x0 + 1.5)}" stroke-width="10"${on ? "" : ' opacity=".2"'}/>`;
    ring += seg;
    if (on) ringLit += seg;
  }
  const uid = `glr${++glDialSeq}`;
  // Colour lines on the outer rim: fine radial strokes all round the bezel's
  // groove, lit in each band's colour up to the speed and faint beyond it, and
  // a glowing rim line that brightens with speed.
  let rimFx = "";
  {
    const NL = 80;
    for (let k = 0; k < NL; k++) {
      const x = (k + 0.5) / NL * MAXV, a = ang(x) * Math.PI / 180, on = spd != null && x <= v;
      const r0 = on ? 90.2 : 91.6, r1 = 96;
      rimFx += `<line x1="${(100 + r0 * Math.cos(a)).toFixed(1)}" y1="${(100 + r0 * Math.sin(a)).toFixed(1)}" x2="${(100 + r1 * Math.cos(a)).toFixed(1)}" y2="${(100 + r1 * Math.sin(a)).toFixed(1)}" stroke="${glSkinColour(x)}" stroke-width="${on ? 1.7 : 1.1}" stroke-linecap="round" opacity="${on ? 1 : .22}"/>`;
    }
    const glowA = spd != null && spd > 0.5 ? Math.min(1, .35 + v / MAXV * .65) : .25;
    // Four corner curves hugging the bezel, a double line in each corner. They
    // lengthen from the sides toward the top and bottom as the speed rises,
    // in the speed's colour.
    const frac = spd != null ? Math.min(1, v / MAXV) : 0;
    for (const [mx, my] of [[1, 1], [-1, 1], [1, -1], [-1, -1]]) {
      for (const [rr, w] of [[102.6, 3.4], [106.6, 1.8]]) {
        const A0c = 8, A1c = 82, A = A0c + (A1c - A0c) * frac;
        const pt = (deg) => { const t = deg * Math.PI / 180; return [(100 + mx * rr * Math.cos(t)).toFixed(1), (100 + my * rr * Math.sin(t)).toFixed(1)]; };
        const sw = mx * my > 0 ? 1 : 0;
        const [x0, y0] = pt(A0c), [x1, y1] = pt(A1c), [xa, ya] = pt(A);
        rimFx += `<path d="M${x0} ${y0} A${rr} ${rr} 0 0 ${sw} ${x1} ${y1}" fill="none" stroke="${col}" stroke-width="${w}" stroke-linecap="round" opacity=".2"/>`;
        if (frac > 0.01) rimFx += `<path d="M${x0} ${y0} A${rr} ${rr} 0 0 ${sw} ${xa} ${ya}" fill="none" stroke="${col}" stroke-width="${w}" stroke-linecap="round" filter="url(#${uid}-glow)"/>`;
      }
    }
    rimFx = `<circle cx="100" cy="100" r="98" fill="none" stroke="${col}" stroke-width="1.4" opacity="${glowA.toFixed(2)}" filter="url(#${uid}-glow)"/>` + rimFx;
  }
  const odoDigits = odo != null ? String(Math.round(odo)).split("") : [];
  // A mechanical odometer: one cylinder cell per digit, dark at the top and
  // bottom edge and lit in the middle.
  const CW = 14, ox = 100 - Math.max(odoDigits.length, 1) * CW / 2;
  const cells = (odoDigits.length ? odoDigits : ["—"]).map((d, k) =>
    `<rect x="${ox + k * CW + 0.5}" y="131" width="${CW - 1}" height="22" rx="2" fill="url(#${uid}-cyl)" stroke="#000" stroke-opacity=".7" stroke-width=".6"/>
     <text x="${ox + k * CW + CW / 2}" y="147.5" text-anchor="middle" font-size="14" font-weight="700" fill="#f1f7ff"
       font-family="ui-monospace,Menlo,monospace" style="paint-order:stroke" stroke="#000" stroke-width=".8" stroke-opacity=".5">${d}</text>`).join("");
  // A bright bead where the speed reaches along the ring.
  const ra = ang(v) * Math.PI / 180;
  const tip = spd != null && spd > 0.5
    ? `<circle cx="${(100 + 86 * Math.cos(ra)).toFixed(1)}" cy="${(100 + 86 * Math.sin(ra)).toFixed(1)}" r="6.5" fill="#fff" filter="url(#${uid}-glow)"/>
       <circle cx="${(100 + 86 * Math.cos(ra)).toFixed(1)}" cy="${(100 + 86 * Math.sin(ra)).toFixed(1)}" r="3.4" fill="${col}"/>` : "";
  let tick = "";
  for (let x = 0; x <= MAXV; x += 20) {
    const a = ang(x) * Math.PI / 180, big = x % 40 === 0;
    tick += `<line x1="${(100 + 71 * Math.cos(a)).toFixed(1)}" y1="${(100 + 71 * Math.sin(a)).toFixed(1)}" x2="${(100 + (big ? 65 : 67.5) * Math.cos(a)).toFixed(1)}" y2="${(100 + (big ? 65 : 67.5) * Math.sin(a)).toFixed(1)}" stroke="${big ? "#9fb0c3" : "#4a5868"}" stroke-width="${big ? 1.4 : 1}"/>`;
    if (big && x > 0 && x < MAXV) tick += `<text x="${(100 + 58 * Math.cos(a)).toFixed(1)}" y="${(103 + 58 * Math.sin(a)).toFixed(1)}" text-anchor="middle" font-size="7" font-weight="600" fill="#7e93ab">${x}</text>`;
  }
  const nrad = ang(v) * Math.PI / 180, nx = 100 + 64 * Math.cos(nrad), ny = 100 + 64 * Math.sin(nrad);
  const needleSvg = `<line x1="102" y1="104" x2="${(nx + 2).toFixed(1)}" y2="${(ny + 4).toFixed(1)}" stroke="#000" stroke-opacity=".6" stroke-width="4" stroke-linecap="round" filter="url(#${uid}-bl)"/>
    <line x1="100" y1="100" x2="${nx.toFixed(1)}" y2="${ny.toFixed(1)}" stroke="#f4fbff" stroke-width="3" stroke-linecap="round" filter="url(#${uid}-glow)"/>
    <line x1="100" y1="100" x2="${nx.toFixed(1)}" y2="${ny.toFixed(1)}" stroke="${col}" stroke-width="1.2" stroke-linecap="round"/>
    <circle cx="100" cy="100" r="9" fill="url(#${uid}-bz)" stroke="#000" stroke-width=".8"/>
    <circle cx="100" cy="100" r="3.2" fill="#0a0f16"/>`;
  return `<svg viewBox="-9 -9 218 224" role="img" aria-label="Speed ${num} km/h">
    <defs>
      <linearGradient id="${uid}-bz" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#e3eaf4"/><stop offset=".22" stop-color="#7c8898"/><stop offset=".5" stop-color="#1b232f"/>
        <stop offset=".78" stop-color="#6b7788"/><stop offset="1" stop-color="#cfd8e4"/></linearGradient>
      <linearGradient id="${uid}-gr" x1="1" y1="1" x2="0" y2="0">
        <stop offset="0" stop-color="#0a0f16"/><stop offset="1" stop-color="#2a3442"/></linearGradient>
      <radialGradient id="${uid}-dm" cx=".38" cy=".22" r=".95">
        <stop offset="0" stop-color="#22344a"/><stop offset=".45" stop-color="#0d1621"/><stop offset="1" stop-color="#04070b"/></radialGradient>
      <linearGradient id="${uid}-cyl" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="#05080c"/><stop offset=".28" stop-color="#1a2330"/><stop offset=".5" stop-color="#34455a"/>
        <stop offset=".72" stop-color="#1a2330"/><stop offset="1" stop-color="#05080c"/></linearGradient>
      <linearGradient id="${uid}-gl" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="#fff" stop-opacity=".28"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>
      <filter id="${uid}-glow" x="-40%" y="-40%" width="180%" height="180%">
        <feGaussianBlur stdDeviation="1.8" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
      <filter id="${uid}-bl"><feGaussianBlur stdDeviation="3.2"/></filter>
      <clipPath id="${uid}-cp"><circle cx="100" cy="100" r="62"/></clipPath>
    </defs>
    <ellipse cx="100" cy="197" rx="64" ry="6" fill="#000" opacity=".75" filter="url(#${uid}-bl)"/>
    <circle cx="100" cy="100" r="99" fill="url(#${uid}-bz)"/>
    <circle cx="100" cy="100" r="95.5" fill="url(#${uid}-gr)"/>
    <circle cx="100" cy="100" r="93" fill="#05080c" stroke="#000" stroke-width="1"/>
    <circle cx="100" cy="100" r="92" fill="none" stroke="#fff" stroke-opacity=".07" stroke-width="1"/>
    <g opacity=".9">${ring}</g>
    <g filter="url(#${uid}-glow)" style="mix-blend-mode:screen">${ringLit}</g>
    ${rimFx}
    ${tip}
    <circle cx="100" cy="100" r="74" fill="url(#${uid}-gr)"/>
    <circle cx="100" cy="100" r="72.5" fill="url(#${uid}-dm)" stroke="#000" stroke-width="1"/>
    ${tick}
    <g clip-path="url(#${uid}-cp)"><ellipse cx="82" cy="58" rx="48" ry="26" fill="url(#${uid}-gl)" transform="rotate(-18 82 58)"/></g>
    <text x="101.6" y="${(needle ? 41 : 0) + (num.length >= 3 ? 101 : 105)}" text-anchor="middle" font-size="${needle ? (num.length >= 3 ? 40 : 48) : (num.length >= 3 ? 50 : 62)}" font-weight="800" fill="#000" opacity=".7"
      style="font-variant-numeric:tabular-nums">${num}</text>
    <text class="gl-g3-spd" x="100" y="${needle ? (num.length >= 3 ? 142 : 143.5) : (num.length >= 3 ? 98.5 : 102.5)}" text-anchor="middle" font-size="${needle ? (num.length >= 3 ? 35 : 48) : (num.length >= 3 ? 50 : 62)}" font-weight="800" fill="${col}" filter="url(#${uid}-glow)"
      style="font-variant-numeric:tabular-nums">${num}</text>
    <text x="100" y="${needle ? 158 : 118}" text-anchor="middle" font-size="8" font-weight="650" letter-spacing="2" fill="#7e93ab">KM/H</text>
    ${needle ? needleSvg : `
    <rect x="${ox - 3}" y="128" width="${Math.max(odoDigits.length, 1) * CW + 6}" height="28" rx="5" fill="#020406" stroke="#4a5868" stroke-width=".8"/>
    ${cells}
    <text x="100" y="166" text-anchor="middle" font-size="7" font-weight="650" letter-spacing="2" fill="#6f7f94">ODO KM</text>`}
  </svg>`;
}

// c: { t, nw, spd, kw, tw, pct, odo, range, rated, lt, hist, regen, usedPct, h, n }
// What kWh of this drive cost, after the first `from` of them: each from the
// charge it came out of, as the saved trip will be priced (layered_trip_costs
// on the server). By the last charge alone, a drive read RM 0.00 all the way
// when that charge was a small free one. Null with no charge to go by.
function glCost(kwh, from = 0) {
  if (kwh == null || !(kwh >= 0) || !lastData) return null;
  const lc = lastData.last_charge || {};
  const last = lc.cost != null && lc.energy_added_kwh > 0 ? lc.cost / lc.energy_added_kwh : null;
  const left = lastData.energy_left && lastData.energy_left.length ? lastData.energy_left : last != null ? [[last, Infinity]] : [];
  if (!left.length) return null;
  let skip = Math.max(0, from), need = kwh, sum = 0, rate = left[0][0];
  for (const [r, k] of left) {
    const here = Math.max(0, k - skip);
    skip = Math.max(0, skip - k);
    const take = Math.min(here, need);
    sum += take * r; need -= take; rate = r;
    if (need <= 1e-9) break;
  }
  return sum + need * rate;     // past what is recorded: at the oldest rate known
}
// Its text: "free" while all of it came from a free charge.
function glCostText(kwh, from = 0) {
  const c = glCost(kwh, from);
  return c == null ? "—" : c < 0.005 && kwh > 0.05 ? "free" : fmt(c, 2, true);
}
// A small line icon for a tile, picked from its label.
const GL_ICONS = {
  dist: '<path d="M4 18 10 6l4 8 2-4 4 8"/>',
  time: '<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>',
  speed: '<path d="M4 15a8 8 0 1 1 16 0"/><path d="m12 15 4-5"/>',
  whkm: '<path d="M13 3 5 13h6l-1 8 8-10h-6l1-8Z"/>',
  power: '<path d="M13 3 5 13h6l-1 8 8-10h-6l1-8Z"/>',
  regen: '<path d="M4 12a8 8 0 0 1 14-5l2 2M20 12a8 8 0 0 1-14 5l-2-2"/><path d="M20 4v5h-5M4 20v-5h5"/>',
  batt: '<rect x="3" y="7" width="16" height="10" rx="2.5"/><path d="M22 11v2M7 10v4M11 10v4"/>',
  range: '<path d="M12 21s-6-5.6-6-11a6 6 0 0 1 12 0c0 5.4-6 11-6 11Z"/><circle cx="12" cy="10" r="2.2"/>',
};
function glIcon(label) {
  const l = String(label).toLowerCase();
  const k = l.includes("top") ? "speed" : l.includes("regen") ? "regen" : l.includes("charge") ? "power" : l.includes("power") ? "power" : l.includes("wh") ? "whkm" : l.includes("batt") ? "batt"
    : l.includes("range") ? "range" : l.includes("avg") ? "speed" : l.includes("min") ? "time" : l.includes("km") ? "dist" : "";
  return k ? `<svg class="gl-ic" viewBox="0 0 24 24" aria-hidden="true">${GL_ICONS[k]}</svg>` : "";
}
// A tall LED ladder for the space beside a round gauge: "speed" lit in the
// speed colours, "power" (regen below its zero mark) or "whkm" (green under
// rated, amber over). Segments are always drawn; the lit ones glow.
function glLadder(kind, c) {
  const N = 22;
  const colourStops = (f) => [[0, "#22d3ee"], [.35, "#2ee86a"], [.6, "#ffe03a"], [.8, "#ff8a1f"], [1, "#ff3b3b"]].find(([x]) => f <= x)?.[1] || "#ff3b3b";
  let segs = "", title = "", scale = "", read = "", sub = "", topRead = "", topTone = "", readTone = "";
  if (kind === "speed") {
    title = "Speed";
    const lit = c.spd != null && c.spd > 0.5 ? Math.max(1, Math.ceil(Math.min(160, c.spd) / 160 * N)) : 0;
    for (let i = 0; i < N; i++) segs += `<i class="${i < lit ? "on" : ""}" style="--c:${glSkinColour((i + 0.5) / N * 160)}"></i>`;
    scale = "<em>160</em><em>120</em><em>80</em><em>40</em><em>0</em>";
    read = c.spd != null ? `${Math.round(c.spd)}<small>km/h</small>` : "—";
  } else if (kind === "whbat") {
    // Half and half: Wh/km fills upward in the top half (green under rated,
    // amber, red); the battery fills DOWNWARD from the middle line: red near
    // the line when low, green at the far end when full.
    // The trip's Wh/km, as the digital tiles and the car's own trip card show
    // it, so it moves at the car's pace rather than with every throttle change.
    const H = 12, R = c.rated || 150, w = c.whk != null ? c.whk : c.nowWh, pc = c.pct;
    title = "Efficiency";   // the figure under it already carries "Wh/km"
    const up = w != null ? Math.max(1, Math.min(H, Math.round(Math.max(0, w) / 300 * H))) : 0;
    const bt = pc != null ? Math.max(0, Math.min(H, Math.round(pc / 100 * H))) : 0;
    const wCol = (k) => { const v = (k + 0.5) / H * 300; return v <= R ? "#2ee86a" : v <= R * 1.5 ? "#ffb020" : "#ff3b3b"; };
    const bCol = (k) => { const v = (k + 0.5) / H * 100; return v < 20 ? "#ff3b3b" : v < 35 ? "#ff8a1f" : v < 55 ? "#ffe03a" : "#2ee86a"; };
    for (let k = 0; k < H; k++) segs += `<i class="${H - 1 - k < bt ? "on" : ""}" style="--c:${bCol(H - 1 - k)}"></i>`;
    segs += '<i class="mid"></i>';
    for (let k = 0; k < H; k++) segs += `<i class="${k < up ? "on" : ""}" style="--c:${wCol(k)}"></i>`;
    scale = "<em>300</em><em>150</em><em>0|0%</em><em>50%</em><em>100%</em>";
    topRead = w != null ? `${c.n(w, 1, true)}<small>Wh/km</small>` : "—";
    topTone = w == null ? "#7e93ab" : w <= R ? "#2ee86a" : w <= R * 1.5 ? "#ffb020" : "#ff3b3b";
    read = pc != null ? `${c.n(pc, 1, true)}<small>%</small>` : "—";
    readTone = pc == null ? "#7e93ab" : bCol(Math.round(pc / 100 * H - 0.5));
    sub = "Battery";
  } else if (kind === "flow") {
    // Half and half: power going out fills upward from the middle line, regen
    // coming back fills downward from it. Unlit segments keep their colour, dim.
    const H = 12, kw = c.kw;
    title = "Power";   // the kW turns green while braking; Regen has its own label below
    const up = kw != null && kw > 0 ? Math.max(1, Math.round(Math.min(150, kw) / 150 * H)) : 0;
    const dn = kw != null && kw < 0 ? Math.max(1, Math.round(Math.min(60, -kw) / 60 * H)) : 0;
    const upCol = (k) => ["#22d3ee", "#19e3c0", "#2ee86a", "#7be84a", "#c8e83a", "#ffe03a", "#ffc02a", "#ff9a1f", "#ff7a1f", "#ff5a2a", "#ff3b3b", "#ff2d72"][k];
    const dnCol = (k) => ["#2ee86a", "#27e07f", "#20d994", "#19d3a8", "#19d0c0", "#19c9d8", "#22bbee", "#2fa8f5", "#3d95fa", "#4a82ff", "#5b6dff", "#6b5bff"][k];
    // The column is laid out bottom-up, so regen's far end comes first.
    for (let k = H - 1; k >= 0; k--) segs += `<i class="${k < dn ? "on" : ""}" style="--c:${dnCol(k)}"></i>`;
    segs += '<i class="mid"></i>';
    for (let k = 0; k < H; k++) segs += `<i class="${k < up ? "on" : ""}" style="--c:${upCol(k)}"></i>`;
    scale = "<em>150</em><em>75</em><em>0</em><em>30</em><em>60</em>";
    // Like the Wh/km bar opposite: power now on top (green while braking puts
    // energy back), and the energy won back by regen this drive below.
    topRead = kw != null ? `${c.n(Math.abs(kw), 1)}<small>kW</small>` : "—";
    topTone = kw == null ? "#7e93ab" : kw < 0 ? "#2ee86a" : "#e8fbff";
    read = c.regenKwh != null ? `${c.n(c.regenKwh, 2)}<small>kWh</small>` : "—";
    readTone = "#2ee86a";
    sub = "Regen";
  } else if (kind === "regen") {
    title = "Regen";
    const kw = c.kw, back = kw != null && kw < 0 ? -kw : 0;
    const lit = back > 0.05 ? Math.max(1, Math.min(N, Math.round(Math.min(60, back) / 60 * N))) : 0;
    for (let i = 0; i < N; i++) {
      const f = (i + 0.5) / N;
      segs += `<i class="${i < lit ? "on" : ""}" style="--c:${f < .4 ? "#2ee86a" : f < .75 ? "#19e3a8" : "#22d3ee"}"></i>`;
    }
    scale = "<em>60</em><em>45</em><em>30</em><em>15</em><em>0</em>";
    read = `${c.n(back, 1)}<small>kW</small>`;
    sub = c.regenKwh != null ? `${c.n(c.regenKwh, 2)} kWh back` : "";
  } else if (kind === "power") {
    title = c.kw != null && c.kw < 0 ? (c.nw && c.nw.charging ? "Charging" : "Regen") : "Power";
    const Z = 6, kw = c.kw;
    const drive = kw != null && kw > 0 ? Math.max(1, Math.round(Math.min(150, kw) / 150 * (N - Z))) : 0;
    const reg = kw != null && kw < 0 ? Math.max(1, Math.round(Math.min(60, -kw) / 60 * Z)) : 0;
    for (let i = 0; i < N; i++) {
      const on = i >= Z ? i < Z + drive : i >= Z - reg && kw != null && kw < 0;
      segs += `<i class="${on ? "on" : ""}" style="--c:${i >= Z ? colourStops((i - Z + 1) / (N - Z)) : "#2ee86a"}"></i>`;
    }
    scale = "<em>150</em><em>100</em><em>50</em><em>0</em><em>regen</em>";
    read = kw != null ? `${c.n(Math.abs(kw), 1)}<small>kW</small>` : "—";
  } else {
    title = "Wh/km";
    const w = c.whk != null ? c.whk : c.nowWh, R = c.rated || 150;   // the trip's, as above
    const lit = w != null ? Math.max(1, Math.min(N, Math.round(Math.max(0, w) / 300 * N))) : 0;
    for (let i = 0; i < N; i++) {
      const v = (i + 0.5) / N * 300;
      segs += `<i class="${i < lit ? "on" : ""}" style="--c:${v <= R ? "#2ee86a" : v <= R * 1.5 ? "#ffb020" : "#ff3b3b"}"></i>`;
    }
    scale = "<em>300</em><em>200</em><em>100</em><em>0</em>";
    read = w != null ? `${c.n(w, 1, true)}` : "—";
  }
  return `<div class="gl-ladder gl-lad-${kind}"><span>${title}</span>${topRead ? `<b class="gl-ltop" style="color:${topTone}">${topRead}</b>` : ""}<div class="gl-led-bar"><div class="gl-led-scale">${scale}</div><div class="gl-led-segs">${segs}</div></div><b${readTone ? ` style="color:${readTone}"` : ""}>${read}</b>${sub ? `<em class="gl-lsub">${sub}</em>` : ""}</div>`;
}
// Under a round gauge: the gear selector and a colour LED speed strip with the
// drive's top speed marked, filling the space below the dial.
function glUnder(spd, nw, t, hist) {
  const N = 40, lit = spd != null && spd > 0.5 ? Math.max(1, Math.ceil(Math.min(160, spd) / 160 * N)) : 0;
  const top = t && t.max_speed_kmh != null ? Math.max(0, Math.min(N - 1, Math.round(t.max_speed_kmh / 160 * N) - 1)) : -1;
  let dots = "";
  for (let i = 0; i < N; i++) dots += `<i class="${i < lit ? "on" : ""}${i === top ? " top" : ""}" style="--c:${glSkinColour((i + 0.5) / N * 160)}"></i>`;
  const g = ["P", "R", "N", "D"].map((x) => `<b class="${nw.shift === x ? "on" : ""}">${x}</b>`).join("");
  return `<div class="gl-under"><span class="gl-under-g">${g}</span><div class="gl-under-bar">${dots}</div></div>`;
}
// A column of small bars beside a round gauge: lit in the speed's colours up
// to the speed, dim spectrum above it (so it is never empty).
function glRail(spd, side) {
  const N = 14, lit = spd != null && spd > 0.5 ? Math.max(1, Math.ceil(Math.min(160, spd) / 160 * N)) : 0;
  return `<span class="gl-spdrail ${side}" aria-hidden="true">${Array.from({ length: N }, (_, k) =>
    `<i class="${k < lit ? "on" : ""}" style="--c:${glSkinColour((k + 0.5) / N * 160)}"></i>`).join("")}</span>`;
}
function glAltPage(skin, c) {
  const { t, nw, spd, kw, tw, pct, odo, range, rated, lt } = c, n = c.n;
  const num = spd != null ? String(Math.round(spd)) : "—";
  const col = spd != null && spd > 0.5 ? glSkinColour(spd) : "#e8fbff";
  const gear = ["P", "R", "N", "D"].map((g) => `<b class="${nw.shift === g ? "on" : ""}">${g}</b>`).join("");
  const batt = `<span class="gl-hud-batt ${pct != null && pct < 20 ? "low" : ""}">${pct != null ? n(pct, 1, true) : "—"}<small>%</small>
    <em>${range != null ? n(range) + " km" : ""}</em></span>`;
  const kwShown = kw != null ? n(Math.abs(kw), 1) : "—";
  const kwMin = -60, kwMax = 150, zero = -kwMin / (kwMax - kwMin) * 100;
  const kwPos = kw == null ? null : Math.max(0, Math.min(100, (kw - kwMin) / (kwMax - kwMin) * 100));
  const bar = `<div class="gl-power-track gl-alt-bar">${kwPos == null ? "" : `<i class="gl-power-fill ${kw < 0 ? "regen" : kw > 60 ? "hard" : ""}"
    style="left:${Math.min(zero, kwPos).toFixed(1)}%;width:${Math.abs(kwPos - zero).toFixed(1)}%"></i>`}<b style="left:${zero.toFixed(1)}%"></b></div>`;
  const stat = (label, value, tone = "") => `<div class="gl-hud-stat ${tone}${glNow(label)}${/wh/i.test(label) ? " gl-whkm" : ""}"><span>${glIcon(label)}${label}</span><strong>${value}</strong></div>`;
  const twTone = rated && tw ? (tw > rated ? "warn" : "good") : "";
  const dist = t ? t.distance_km : lt && lt.distance_km;
  const mins = t ? t.duration_min : lt && lt.duration_min;
  const avg = t ? t.avg_speed_kmh : lt && lt.avg_speed_kmh;
  // Just after leaving the drive has no Wh/km yet: "—", as on the Cockpit. The last trip's stood in
  // here, under "this drive", where it read as this one's.
  const whk = t ? tw : lt && lt.wh_per_km;
  const sub = t ? "this drive" : lt ? "last trip" : "";
  if (skin === 15) {
    // Map: the car on a dark map, the route the car is navigating drawn on
    // it, and the drive's figures floating over it. The map itself is one
    // Leaflet map kept across redraws (glMapMount), set into this slot.
    const nav = c.nav;
    const navBox = nav ? `<div class="gl-mapo gl-mapo-nav">
        <span class="gl-mapo-dest">${h(glNavName(nav.name) || "Navigating")}</span>
        <div class="gl-mapo-nums">
          ${nav.minutes != null ? `<b>${glClockIn(nav.minutes)}<small>arrive</small></b><b>${n(nav.minutes)}<small>min</small></b>` : ""}
          ${nav.km != null ? `<b>${n(nav.km, 1, true)}<small>km</small></b>` : ""}
          ${nav.arrive_pct != null ? `<b class="${nav.arrive_pct < 15 ? "warn" : "good"}">${n(nav.arrive_pct)}<small>% on arrival</small></b>` : ""}
        </div>${nav.delay_min >= 1 ? `<em>+${n(nav.delay_min)} min traffic</em>` : ""}</div>`
      : `<div class="gl-mapo gl-mapo-nav idle"><span class="gl-mapo-dest">No destination</span><em>Set one in the car to see the route</em></div>`;
    const mapSlot = `<div class="gl-map-slot" data-map="full">
        ${nw.lat == null ? '<div class="gl-map-wait">Waiting for the car\'s location…</div>' : ""}
        <div class="gl-mapo gl-mapo-spd"><strong style="color:${col}">${num}</strong><small>km/h</small><span class="gl-mapo-gear">${gear}</span>
          <span class="gl-mapo-batt2 ${pct != null && pct < 20 ? "warn" : ""}">${pct != null ? n(pct, 1, true) : "—"}<small>%</small></span></div>
        ${navBox}
        <!-- Two boxes either side of a gap in the middle, where the car is. -->
        <div class="gl-mapo gl-mapo-row">
          ${stat("km", dist != null ? n(dist, 1, true) : "—")}${stat("min", mins != null ? n(mins) : "—")}
          <i class="gl-mapo-gap"></i>
          ${stat("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}
          ${stat("kW", kwShown, kw != null && kw < 0 ? "good" : "")}
        </div>
      </div>`;
    return `<div class="gl-page gl-alt gl-mapd">${glMapArea("map", mapSlot, { ...c, nav, n })}</div>`;
  }
  if (skin === 1) {
    return `<div class="gl-page gl-alt gl-hud">
      <div class="gl-hud-top"><span class="gl-hud-gear">${gear}</span>${batt}</div>
      <div class="gl-hud-speed" style="color:${col}">${num}<small>km/h</small></div>
      <div class="gl-hud-pw">${bar}<span class="lv">${kw != null && kw < 0 ? "regen " : ""}${kwShown} kW</span></div>
      <div class="gl-hud-row">
        ${stat("km", dist != null ? n(dist, 1, true) : "—")}${stat("min", mins != null ? n(mins) : "—")}
        ${stat("avg km/h", avg != null ? n(avg) : "—")}${stat("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}
      </div></div>`;
  }
  if (skin === 2) {
    const now = c.nowWh;
    return `<div class="gl-page gl-alt gl-en">
      <div class="gl-en-top">
        <div class="gl-en-big lv ${kw != null && kw < 0 ? "regen" : ""}"><span>${kw != null && kw < 0 ? (nw.charging ? "Charging" : "Regen") : "Power"}</span>
          <strong>${kwShown}<small>kW</small></strong></div>
        <div class="gl-en-big lv ${now != null && rated && now > rated ? "warn" : "good"}"><span>Wh/km now</span>
          <strong>${now != null ? n(now) : "—"}</strong></div>
        <div class="gl-en-big ${twTone}"><span>Wh/km ${t ? "trip" : "last"}</span><strong>${whk != null ? n(whk, 1, true) : "—"}</strong></div>
        <div class="gl-en-big"><span>Regen</span><strong>${t && t.regen_kwh != null ? n(t.regen_kwh, 2) : "—"}<small>kWh</small></strong></div>
      </div>
      ${bar}
      <div class="gl-en-trace">${c.trace}</div>
      <div class="gl-en-bot"><span>Battery <strong>${pct != null ? n(pct, 1, true) : "—"}%</strong></span>
        <span>Est. range <strong>${c.rangeHere != null ? n(c.rangeHere) : c.range != null ? n(c.range) : "—"} km</strong></span>
        <span class="lv">Speed <strong style="color:${col}">${num} km/h</strong></span></div>
    </div>`;
  }
  if (skin === 4) {
    // Night: nothing but the speed, soft and large, on black.
    const soft = spd != null && spd > 100 ? col : "#c9d6e6";
    return `<div class="gl-page gl-alt gl-night">
      <div class="gl-night-top"><b>${nw.shift || "P"}</b><span>${pct != null ? n(pct, 1, true) + "%" : ""}</span></div>
      <div class="gl-night-speed" style="color:${soft}">${num}</div>
      <div class="gl-night-row"><span>${dist != null ? n(dist, 1, true) : "—"} km</span><span>${mins != null ? n(mins) : "—"} min</span><span>${whk != null ? n(whk, 1, true) : "—"} Wh/km</span></div>
    </div>`;
  }
  if (skin === 5) {
    // Dial: a car's instrument cluster. Two needle dials, speed on the left
    // and power on the right (regen below zero, in green), the map between
    // them with the arrival over it, and the trip as a strip along the
    // bottom: this drive's figures, or parked the last trip's.
    const nav = c.nav;
    const pwr = kw != null ? +kw : null;
    const pwTone = pwr == null ? "#7e93ab" : pwr < 0 ? "#2ee86a" : pwr > 110 ? "#ff3b3b" : pwr > 60 ? "#ffb020" : "#22d3ee";
    const power = glDial({ value: pwr == null ? 0 : Math.max(-60, Math.min(150, pwr)), min: -60, max: 150, step: 15,
      bands: [{ from: -60, to: 0, colour: "#2ee86a" }, { from: 0, to: 60, colour: "#22d3ee" }, { from: 60, to: 110, colour: "#ffb020" }, { from: 110, to: 150, colour: "#ff3b3b" }],
      centre: pwr == null ? "—" : n(Math.abs(pwr), 1), unit: pwr != null && pwr < 0 ? (nw.charging ? "kW charging" : "kW regen") : "kW", colour: pwTone,
      label: pwr != null && pwr < 0 ? (nw.charging ? "Charging" : "Regen") : "Power" });
    const src = t || lt;
    const strip = [
      stat("km", dist != null ? n(dist, 1, true) : "—"), stat("min", mins != null ? n(mins) : "—"),
      // Range is in the key bar above: the top speed instead, beside the average.
      stat("avg", avg != null ? n(avg) : "—"), stat("top", src && src.max_speed_kmh != null ? n(src.max_speed_kmh) : "—"),
      stat("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : ""),
      // The battery is in its gauge beside the power dial: the energy here.
      stat("kWh", src && src.energy_kwh != null ? n(src.energy_kwh, 2) : "—"),
    ].join("");
    return `<div class="gl-page gl-alt gl-twin">
      <div class="gl-twin-cell"><span class="gl-twin-gear">${["P", "R", "N", "D"].map((g) => `<b class="${(nw.shift || "P") === g ? "on" : ""}">${g}</b>`).join("")}</span>
        <div class="gl-twin-dial gl-twin-spd">${glGauge3D(spd, col, nw, null, true)}</div></div>
${glMapArea("dial", `<div class="gl-map-slot gl-map-mini gl-twin-map" data-map="mini">
        ${nw.lat == null ? '<div class="gl-map-wait">Waiting for the car\'s location…</div>' : ""}
        ${nav ? `<div class="gl-mapo gl-mapo-mini">
          ${nav.minutes != null ? `<b>${glClockIn(nav.minutes)}<small>${h(glNavName(nav.name) || "arrive")}</small></b>` : ""}
          ${nav.km != null ? `<b>${n(nav.km, 1, true)}<small>km</small></b>` : ""}
          ${nav.arrive_pct != null ? `<b class="${nav.arrive_pct < 15 ? "warn" : "good"}">${n(nav.arrive_pct)}<small>% arrive</small></b>` : ""}
        </div>` : ""}
      </div>`, { ...c, nav, n, navOnly: true })}
      <div class="gl-twin-cell"><div class="gl-twin-dial gl-twin-pwr">${power}</div>
        <div class="gl-twin-batt" style="--c:${pct == null ? "#7e93ab" : pct < 20 ? "#ff3b3b" : pct < 35 ? "#ff8a1f" : "#2ee86a"}">
          <b>${pct != null ? n(pct, 1, true) : "—"}<small>%</small></b>
          <span class="gl-twin-cells">${Array.from({ length: 10 }, (_, i) => `<i class="${pct != null && pct >= (9 - i) * 10 + 5 ? "on" : ""}"></i>`).join("")}</span>
          <em>${range != null ? n(range) + " km" : ""}</em></div></div>
      <div class="gl-twin-strip"><span class="gl-twin-h">${src ? (t ? "This<br>drive" : "Last<br>trip") : "Trip"}</span>${strip}</div>
    </div>`;
  }
  if (skin === 6) {
    // Range: the battery, big, and what it will do.
    const shown = pct ?? 0;
    return `<div class="gl-page gl-alt gl-rangepage">
      <div class="gl-rng-side">
        <div class="gl-big"><span>${glIcon("range")}Est. range km</span><strong>${c.rangeHere != null ? n(c.rangeHere) : range != null ? n(range) : "—"}</strong></div>
        <div class="gl-big"><span>${glIcon("range")}Rated range km</span><strong>${range != null ? n(range) : "—"}</strong></div>
      </div>
      <div class="gl-rng-mid">${glBatteryShape(shown, shown < 20 ? "#ff6b70" : "var(--green)", pct != null ? n(pct, 1, true) + "%" : "—", "battery now")}</div>
      <div class="gl-rng-side">
        <div class="gl-big"><span>${glIcon("batt")}Used ${t ? "this drive" : "last trip"}</span><strong>${c.usedPct != null ? n(c.usedPct, 2, true) : "—"}<small>%</small></strong></div>
        <div class="gl-big"><span>${glIcon("power")}Net used kWh</span><strong>${t && t.energy_kwh != null ? n(t.energy_kwh, 2) : lt && lt.energy_kwh != null ? n(lt.energy_kwh, 2) : "—"}</strong></div>
      </div>
    </div>`;
  }
  if (skin === 12) {
    // Digital Mix: a digital speed, the odometer as drums, and six boxes.
    const dg = (v) => String(v).padStart(3, " ");
    const odoDigits = odo != null ? String(Math.round(odo)).split("") : [];
    return `<div class="gl-page gl-alt gl-dmix">
      <div class="gl-dm-main">
        <div class="gl-dm-speed" style="--c:${col}"><i>888</i><b>${spd != null ? dg(Math.round(spd)).replace(/ /g, " ") : "—"}</b><small>km/h · ${nw.shift || "P"}</small></div>
        <div class="gl-dm-odo"><span>ODO KM</span><div class="gl-drum big">${(odoDigits.length ? odoDigits : ["—"]).map((d) => `<b>${d}</b>`).join("")}</div></div>
      </div>
      <div class="gl-dm-grid">
        ${stat("km", dist != null ? n(dist, 1, true) : "—")}${stat("min", mins != null ? n(mins) : "—")}${stat("avg km/h", avg != null ? n(avg) : "—")}
        ${stat("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}${stat(kw != null && kw < 0 ? (nw.charging ? "charge kW" : "regen kW") : "power kW", kwShown)}
        ${stat("battery %", pct != null ? n(pct, 1, true) : "—", pct != null && pct < 20 ? "warn" : "good")}
      </div></div>`;
  }
  if (skin === 13) {
    // Power: one reading, the power, across the whole page.
    const NS = 40, Z = 10, drv = kw != null && kw > 0 ? Math.max(1, Math.round(Math.min(150, kw) / 150 * (NS - Z))) : 0;
    const rg = kw != null && kw < 0 ? Math.max(1, Math.round(Math.min(60, -kw) / 60 * Z)) : 0;
    const stops = [[0, "#22d3ee"], [.35, "#2ee86a"], [.6, "#ffe03a"], [.8, "#ff8a1f"], [1, "#ff3b3b"]];
    const colAt = (f) => (stops.find(([x]) => f <= x) || stops[4])[1];
    let segs = "";
    for (let i = 0; i < NS; i++) {
      const on = i >= Z ? i < Z + drv : i >= Z - rg && kw != null && kw < 0;
      segs += `<i class="${on ? "on" : ""}" style="--c:${i >= Z ? colAt((i - Z + 1) / (NS - Z)) : "#2ee86a"}"></i>`;
    }
    const tone = kw == null ? "#7e93ab" : kw < 0 ? "#2ee86a" : colAt(Math.min(1, kw / 150));
    return `<div class="gl-page gl-alt gl-power1">
      <div class="gl-p1-top"><span>${glIcon(kw != null && kw < 0 ? "regen" : "power")}${kw != null && kw < 0 ? "Regen · energy coming back" : "Power · energy going out"}</span></div>
      <div class="gl-p1-num" style="--c:${tone}">${kwShown}<small>kW</small></div>
      <div class="gl-p1-bar"><div class="gl-p1-segs">${segs}</div>
        <div class="gl-p1-scale"><em>regen 60</em><em>0</em><em>50</em><em>100</em><em>150 kW</em></div></div>
    </div>`;
  }
  if (skin === 14) {
    // Efficiency: one reading, Wh/km, against the rated figure.
    const now = c.nowWh, base = whk, R = rated || 150, shown = now != null ? now : base;
    const pctVs = shown != null && R ? (shown - R) / R * 100 : null;
    const tone = shown == null ? "#7e93ab" : shown <= R ? "#2ee86a" : shown <= R * 1.5 ? "#ffb020" : "#ff3b3b";
    const pos = (x) => Math.max(0, Math.min(100, x / (R * 2.5) * 100)).toFixed(1);
    return `<div class="gl-page gl-alt gl-eff1">
      <div class="gl-p1-top"><span>${glIcon("wh")}${now != null ? "Wh/km right now" : "Wh/km this trip"}</span></div>
      <div class="gl-p1-num" style="--c:${tone}">${shown != null ? n(shown) : "—"}<small>Wh/km</small></div>
      <div class="gl-ef-bar"><i class="fill" style="width:${shown != null ? pos(shown) : 0}%;background:${tone}"></i><b style="left:${pos(R)}%"><em>rated ${n(R)}</em></b></div>
      <div class="gl-ef-note" style="color:${tone}">${pctVs == null ? "" : pctVs <= 0 ? `${n(Math.abs(pctVs))}% better than rated` : `${n(pctVs)}% worse than rated`}</div>
    </div>`;
  }
  if (skin === 10) {
    // Lines: an outlined speed with streaks either side that lengthen and take
    // the speed's colour, and a row of figures split by thin rules.
    const sp = spd != null ? Math.max(0, Math.min(160, spd)) : 0;
    const lens = [1, .78, .6, .84, .52, .7, .9];
    const streak = (mirror) => `<span class="gl-ln-st ${mirror ? "r" : "l"}">${lens.map((f, k) =>
      `<i style="width:${(sp / 160 * 100 * f).toFixed(1)}%;background:linear-gradient(${mirror ? 270 : 90}deg, transparent, ${glSkinColour(Math.max(5, sp * (0.55 + 0.07 * k)))})"></i>`).join("")}</span>`;
    const cell = (label, value, tone = "") => `<div class="gl-ln-c ${tone}${glNow(label)}"><span>${label}</span><strong>${value}</strong></div>`;
    return `<div class="gl-page gl-alt gl-lines">
      <div class="gl-ln-mid">${streak(false)}<div class="gl-ln-num" style="--c:${col}">${num}<small>km/h · ${nw.shift || "P"}</small></div>${streak(true)}</div>
      <div class="gl-ln-row">
        ${cell("km", dist != null ? n(dist, 1, true) : "—")}${cell("min", mins != null ? n(mins) : "—")}${cell("avg km/h", avg != null ? n(avg) : "—")}
        ${cell("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}${cell(kw != null && kw < 0 ? (nw.charging ? "charge kW" : "regen kW") : "power kW", kwShown)}
        ${cell("battery %", pct != null ? n(pct, 1, true) : "—", pct != null && pct < 20 ? "warn" : "good")}
      </div></div>`;
  }
  if (skin === 11) {
    // Graph: the last three minutes of speed and of power as two lines, the
    // speed one drawn in the colour of the speed at each moment.
    const hist = (c.hist || []).filter((x) => x && x.t != null);
    const W = 300, H = 90;
    const t1 = hist.length ? hist[hist.length - 1].t : 0, t0 = t1 - 180;
    const X = (tt) => ((tt - t0) / 180 * W).toFixed(1);
    let sLine = "", sFill = "";
    for (let i = 1; i < hist.length; i++) {
      const a = hist[i - 1], b = hist[i];
      if (b.t < t0) continue;
      const ya = (H - 4 - Math.min(160, a.v) / 160 * (H - 8)).toFixed(1), yb = (H - 4 - Math.min(160, b.v) / 160 * (H - 8)).toFixed(1);
      sLine += `<line x1="${X(Math.max(a.t, t0))}" y1="${ya}" x2="${X(b.t)}" y2="${yb}" stroke="${glSkinColour(b.v)}" stroke-width="2.4" stroke-linecap="round"/>`;
    }
    const pk = hist.filter((x) => x.kw != null && x.t >= t0);
    const kwMax = Math.max(60, ...pk.map((x) => Math.abs(x.kw))), PY = (kv) => (H / 2 - kv / kwMax * (H / 2 - 5)).toFixed(1);
    let pLine = "";
    for (let i = 1; i < pk.length; i++) {
      pLine += `<line x1="${X(pk[i - 1].t)}" y1="${PY(pk[i - 1].kw)}" x2="${X(pk[i].t)}" y2="${PY(pk[i].kw)}" stroke="${pk[i].kw < 0 ? "#2ee86a" : pk[i].kw > 60 ? "#ff8a1f" : "#22d3ee"}" stroke-width="2.2" stroke-linecap="round"/>`;
    }
    const grid = (n2) => Array.from({ length: n2 }, (_, k) => `<line x1="0" x2="${W}" y1="${(k + 1) * H / (n2 + 1)}" y2="${(k + 1) * H / (n2 + 1)}" stroke="#1d2a38" stroke-width=".6" stroke-dasharray="3 4"/>`).join("");
    const chart = (title, big, unit, body, tone) => `<div class="gl-gr-box"><div class="gl-gr-h"><span>${title}</span><strong class="lv" style="color:${tone}">${big}<small>${unit}</small></strong></div>
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">${grid(3)}${body}</svg></div>`;
    return `<div class="gl-page gl-alt gl-graph">
      ${chart("Speed · last 3 min", num, "km/h", sLine || '<text x="150" y="50" text-anchor="middle" font-size="9" fill="#6f7f94">building the line…</text>', col)}
      ${chart("Power · last 3 min", kwShown, "kW", `<line x1="0" x2="${W}" y1="${H / 2}" y2="${H / 2}" stroke="#cfe8ff" stroke-width=".8" stroke-dasharray="5 4" opacity=".6"/>${pLine}` , kw != null && kw < 0 ? "#2ee86a" : "#22d3ee")}
      <div class="gl-gr-row">${stat("km", dist != null ? n(dist, 1, true) : "—")}${stat("min", mins != null ? n(mins) : "—")}${stat("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}${stat("battery %", pct != null ? n(pct, 1, true) : "—", pct != null && pct < 20 ? "warn" : "good")}</div>
    </div>`;
  }
  if (skin === 8) {
    // Round Mix: a round speed ring with the odometer set into it, the trip
    // on its left and power and battery on its right.
    const round = glGauge3D(spd, col, nw, odo, false);
    // Left: the six figures as three pairs (speed, energy, the trip so far).
    // Right: the map, with the car's arrival figures over it while navigating.
    const nav = c.nav;
    // Each half: a short name, the figure, its unit under it, so two fit
    // side by side in the column's width.
    const half = ([name, value, unit]) => `<div><span>${name}</span><strong>${value}<small>${unit}</small></strong></div>`;
    const pair = (a, b) => `<div class="gl-hud-stat gl-pair">${half(a)}${half(b)}</div>`;
    const top = t && t.max_speed_kmh != null ? n(t.max_speed_kmh) : lt && lt.max_speed_kmh != null ? n(lt.max_speed_kmh) : "—";
    const net = t && t.energy_kwh != null ? n(t.energy_kwh, 2) : lt && lt.energy_kwh != null ? n(lt.energy_kwh, 2) : "—";
    return `<div class="gl-page gl-alt gl-rmix">
      <div class="gl-rmix-col gl-rmix-pairs">
        ${pair(["Top", top, "km/h"], ["Avg", avg != null ? n(avg) : "—", "km/h"])}
        ${pair(["Used", c.usedPct != null ? n(c.usedPct, 2, true) : "—", "% batt"], ["Net", net, "kWh"])}
        ${pair(["Time", mins != null ? n(mins) : "—", "min"], ["Dist", dist != null ? n(dist, 1, true) : "—", "km"])}
      </div>
      <div class="gl-rmix-mid">${glLadder("flow", c)}${round}${glLadder("whbat", { ...c, whk })}<span class="gl-gearrow">${["P", "R", "N", "D"].map((x) => `<b class="${nw.shift === x ? "on" : ""}">${x}</b>`).join("")}</span></div>
      <div class="gl-rmix-col gl-rmix-map">
${glMapArea("rmix", `<div class="gl-map-slot gl-map-mini" data-map="mini">
          ${nw.lat == null ? '<div class="gl-map-wait">Waiting for the car\'s location…</div>' : ""}
          ${nav ? `<div class="gl-mapo gl-mapo-mini gl-mapo-stack">
            ${nav.minutes != null ? `<b>${glClockIn(nav.minutes)}<small>${h(glNavName(nav.name) || "arrive")}</small></b>` : ""}
            ${nav.km != null ? `<b>${n(nav.km, 1, true)}<small>km to go</small></b>` : ""}
            ${nav.arrive_pct != null ? `<b class="${nav.arrive_pct < 15 ? "warn" : "good"}">${n(nav.arrive_pct)}<small>% arrive</small></b>` : ""}
          </div>` : ""}
        </div>`, { ...c, nav, n })}</div>
    </div>`;
  }
  if (skin === 9) {
    // Stack: three readings on top, the speed, then the trace and the trip.
    return `<div class="gl-page gl-alt gl-stackpage">
      <div class="gl-stk-top">${stat(kw != null && kw < 0 ? (nw.charging ? "charge kW" : "regen kW") : "power kW", kwShown)}${stat("Wh/km now", c.nowWh != null ? n(c.nowWh) : "—")}
        ${stat("battery %", pct != null ? n(pct, 1, true) : "—", pct != null && pct < 20 ? "warn" : "good")}${stat("range km", range != null ? n(range) : "—")}</div>
      <div class="gl-hud-speed" style="color:${col}"><b class="gl-spdn">${num}</b><small>km/h · ${nw.shift || "P"}</small></div>
      <div class="gl-stk-bot"><div class="gl-stk-trace">${c.trace}</div>
        <div class="gl-stk-trip">${stat("km", dist != null ? n(dist, 1, true) : "—")}${stat("min", mins != null ? n(mins) : "—")}${stat("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}</div></div>
    </div>`;
  }
  if (skin === 7) {
    // Mix: speed, power, the trace and the trip, all at once.
    return `<div class="gl-page gl-alt gl-mixpage">
      <div class="gl-mix-speed" style="color:${col}"><b class="gl-spdn">${num}</b><small>km/h · ${nw.shift || "P"}</small></div>
      <div class="gl-mix-pw"><div class="gl-mix-kw ${kw != null && kw < 0 ? "regen" : ""}"><span>${kw != null && kw < 0 ? (nw.charging ? "Charging" : "Regen") : "Power"}</span><strong>${kwShown}<small>kW</small></strong></div>${bar}
        <div class="gl-mix-batt"><span>Battery</span><strong>${pct != null ? n(pct, 1, true) : "—"}%</strong><em>${range != null ? n(range) + " km" : ""}</em></div></div>
      <div class="gl-mix-trace">${c.trace}</div>
      <div class="gl-mix-trip">${stat("km", dist != null ? n(dist, 1, true) : "—")}${stat("min", mins != null ? n(mins) : "—")}${stat("avg", avg != null ? n(avg) : "—")}${stat("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}</div>
    </div>`;
  }
  const tile = (label, value, tone = "") => `<div class="gl-big ${tone}"><span>${glIcon(label)}${label}</span><strong>${value}</strong></div>`;
  return `<div class="gl-page gl-alt gl-bigs">
    <div class="gl-bigs-h"><span>${t ? "Trip computer" : lt ? "Last trip" : "Trip"}</span><em>${sub}</em></div>
    <div class="gl-bigs-g">
      ${tile("km", dist != null ? n(dist, 1, true) : "—")}${tile("min", mins != null ? n(mins) : "—")}
      ${tile("avg km/h", avg != null ? n(avg) : "—")}${tile("Wh/km", whk != null ? n(whk, 1, true) : "—", t ? twTone : "")}
      ${tile("net used kWh", t && t.energy_kwh != null ? n(t.energy_kwh, 2) : lt && lt.energy_kwh != null ? n(lt.energy_kwh, 2) : "—")}${tile("battery %", pct != null ? n(pct, 1, true) : "—", pct != null && pct < 20 ? "warn" : "good")}
    </div></div>`;
}

const glPref = (k, fallback) => { try { return localStorage.getItem(k) || fallback; } catch (_) { return fallback; } };
const glSave = (k, v) => { try { localStorage.setItem(k, v); } catch (_) { /* private mode */ } };
let glanceTab = glPref("glanceTab", "drive");
glLiveSkin = GL_SKINS[+glPref("glLiveSkin", "0")] ? +glPref("glLiveSkin", "0") : 0;

// Map or numbers. In each design with a map, the map's box flips (a swipe up
// or down on it, or its small button) to the figures alone: the destination,
// arrival, km and minutes to go and the battery on arrival, then the trip.
// While the figures show, the map is not on the page at all, so it draws
// nothing (most of a map design's work on the phone); flipping back puts it
// straight onto the car. Each design keeps the view it was left on.
// Each design with a map opens on its figures every time the app loads (Map,
// Cockpit, Round Mix, Dial): no map is loaded or drawn until it is asked
// for, which is also the cheapest for the phone. The 123 / Map chip, or a
// swipe up or down on the box, switches a design to its map, and it stays
// there for the visit; a fresh load starts on the figures again. Nothing is
// kept between loads.
const GL_MAPVIEW = { map: "nums", cockpit: "nums", rmix: "nums", dial: "nums" };
function glMapIsNums(key) { return GL_MAPVIEW[key] !== "map"; }
document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest("[data-mapflip-btn]");
  if (b) { e.preventDefault(); glMapFlip(b.dataset.mapflipBtn); }
});
function glMapFlip(key) {
  GL_MAPVIEW[key] = glMapIsNums(key) ? "map" : "nums";
  if (lastData) renderGlance(lastData);
}
// The map's box as given, with its flip button; or, flipped, the figures in a
// box of the same classes (so the same size and place).
// The button that flips it lives in the footer strip (glFlipChip), off the
// map, so it never covers the route.
// After a swipe flips a box, the next draw slides the new view in from the
// side the finger went (once: the draws after it must not replay it).
const GL_FLIPIN = { key: null, dir: 1 };
function glMapArea(key, slot, o) {
  let fin = "";
  if (GL_FLIPIN.key === key) { fin = ` style="--fd:${GL_FLIPIN.dir}"`; GL_FLIPIN.key = null; }
  const inCls = fin ? " gl-flipin" : "";
  if (!glMapIsNums(key)) {
    const at = slot.indexOf('<div class="gl-map-slot');
    return slot.slice(0, at) + slot.slice(at).replace('<div class="gl-map-slot', `<div data-mapflip="${key}"${fin} class="gl-map-slot${inCls}`);
  }
  const cls = (slot.match(/<div class="(gl-map-slot[^"]*)"/) || [, "gl-map-slot"])[1];
  return `<div class="${cls} gl-numsv${inCls}" data-mapflip="${key}"${fin}>${glNumsView(o, cls.includes("gl-map-mini"), key)}</div>`;
}
// The footer's flip chip, for a page with a map (or its figures) on it.
function glFlipChip(body) {
  const key = (String(body).match(/data-mapflip="(\w+)"/) || [])[1];
  if (!key) return "";
  const nums = glMapIsNums(key);
  // With the map showing, - and + to zoom it by hand (see glZoomBy).
  const zoom = nums ? "" : `<button type="button" class="gl-chip gl-zoomchip" data-gl-zoom="-1" aria-label="Zoom the map out">−</button><button type="button" class="gl-chip gl-zoomchip" data-gl-zoom="1" aria-label="Zoom the map in">+</button>`;
  // Google or Saver, while the map shows (and there is a Google map to
  // choose: a key on the server).
  const eng = nums || !(GL_MAP.cfg && GL_MAP.cfg.google_key) ? "" : glMapSaver()
    ? '<button type="button" class="gl-chip gl-engchip on" data-gl-mapeng="google" aria-label="Map: Saver (no traffic, less battery). Tap for Google">Saver</button>'
    : '<button type="button" class="gl-chip gl-engchip" data-gl-mapeng="saver" aria-label="Map: Google (live traffic). Tap for Saver, less battery">Google</button>';
  return `${zoom}<button type="button" class="gl-chip gl-flipchip" data-mapflip-btn="${key}" aria-label="${nums ? "Show the map" : "Show the figures"}">${nums ? "Map" : "123"}</button>${eng}`;
}
// What the rest of the route takes, from the car's own % on arrival (to 0.1),
// the route's km and minutes and the battery now. Shared by every design's
// figures box while navigating.
function glToGo(o, f) {
  const { nav, pct, nw, n } = o;
  const L = glLiveState.data || {}, now = nw || L.now || {};
  const pctNow = pct ?? now.battery_level ?? now.soc ?? null;
  const pack = lastData && lastData.vehicle && lastData.vehicle.usable_capacity_kwh;
  const estFull = lastData && lastData.battery && lastData.battery.est_full_range_km;
  const cur = o.cur || (lastData && lastData.currency) || "RM";
  const ap = nav.arrive_pct;
  // Arriving with more than now, the route has a charging stop in it: what
  // the rest takes cannot be told from the two figures, so none is shown.
  const needPct = pctNow != null && ap != null && ap <= pctNow + 0.05 ? Math.max(0, pctNow - ap) : null;
  const needKwh = needPct != null && pack ? needPct * pack / 100 : null;
  const whGo = needKwh != null && nav.km > 0.5 ? needKwh * 1000 / nav.km : null;
  const spdGo = nav.km != null && nav.minutes > 0 ? nav.km / (nav.minutes / 60) : null;
  const rangeNow = now.range_km ?? o.range ?? null;
  // The range on arrival: the car's own range now, scaled to the % it will
  // arrive with, so it agrees with the range shown beside it.
  const kmLeft = ap == null ? null : rangeNow != null && pctNow > 0 ? rangeNow * ap / pctNow : estFull ? estFull * ap / 100 : null;
  // A figure with nothing to show (arrived, or a charging stop on the way)
  // is left out, never shown as a dash.
  const had = f;
  f = (val, ...rest) => (val === "—" ? "" : had(val, ...rest));
  return { now, pctNow, pack, cur, rangeNow, togo: [
    f(needKwh != null ? n(needKwh, 1, true) : "—", "kWh to go"),
    f(needPct != null ? n(needPct, 1, true) : "—", "% batt to go"),
    // Over a short way the car's % on arrival (to 0.1) is too coarse for this.
    // Nor is a figure no car drives at (the two % readings disagreeing).
    ...(whGo != null && nav.km >= 3 && whGo >= 40 && whGo <= 500 ? [f(n(whGo), "Wh/km to go")] : []),
    f(kmLeft != null ? n(kmLeft) : "—", "km range there", ap != null && ap < 15 ? "warn" : "", "o1"),
    f(spdGo != null ? n(spdGo) : "—", "avg km/h to go", "", "o1"),
    f(glCostText(needKwh, (L.trip && L.trip.energy_kwh) || 0), `cost to go ${cur}`, "", "o2"),
  ].filter(Boolean) };
}

function glNumsView(o, mini, key) {
  const { nav, t, lt, kw, pct, tw, n, spd, nw, navOnly } = o;
  const dist = t ? t.distance_km : lt && lt.distance_km;
  const mins = t ? t.duration_min : lt && lt.duration_min;
  const avg = t ? t.avg_speed_kmh : lt && lt.avg_speed_kmh;
  const whk = t ? tw : lt && lt.wh_per_km;
  const v = (x, dp, fixed) => (x == null ? "—" : n(x, dp, fixed));
  const fig = (val, unit, tone = "") => `<b class="${tone}${glNow(unit)}">${val}<small>${unit}</small></b>`;
  const navBlock = nav ? `<div class="gl-nv-nav">
      <em>${h(glNavName(nav.name) || "Navigating")}</em>
      <div class="gl-nv-row">
        ${nav.minutes != null ? fig(glClockIn(nav.minutes), "arrive") + fig(v(nav.minutes), "min") : ""}
        ${nav.km != null ? fig(v(nav.km, 1, true), "km to go") : ""}
        ${nav.arrive_pct != null ? fig(v(nav.arrive_pct), "% on arrival", nav.arrive_pct < 15 ? "warn" : "good") : ""}
      </div>${nav.delay_min >= 1 ? `<span class="gl-nv-delay">+${v(nav.delay_min)} min traffic</span>` : ""}</div>` : "";
  if (!mini) {
    const { usedPct, cur, rangeHere, range, odo } = o;
    const kwTxt = kw == null ? "—" : n(Math.abs(kw), 1);
    // Driving: this drive, its own figures only. Parked: the last trip, in
    // full, so no half of the box is from one trip and half blank.
    const full = t ? [
      `<em class="gl-nv-th">This drive</em>`,
      fig(v(t.distance_km, 1, true), "km"), fig(v(t.duration_min), "min"), fig(v(t.avg_speed_kmh), "avg km/h"),
      fig(v(t.max_speed_kmh), "top km/h"),
      fig(v(tw ?? t.wh_per_km ?? t.driving_wh_per_km, 1, true), "Wh/km"),
      fig(kwTxt, kw != null && kw < 0 ? (nw && nw.charging ? "charge kW" : "regen kW") : "kW", kw != null && kw < 0 ? "good" : ""),
      fig(v(t.regen_kwh, 2), "regen kWh", "good"),
      fig(v(t.energy_kwh, 2), "net kWh"),
      fig(v(usedPct, 2, true), "% batt used"),
      fig(v(pct, 1, true), "% batt", pct != null && pct < 20 ? "warn" : ""),
      fig(v(range), "range km"),
      fig(glCostText(t.energy_kwh), `cost ${cur || "RM"}`),
    ].join("") : lt ? [
      `<em class="gl-nv-th">Last trip<span>${h(lt.route || tripWhen(lt.start_time))}</span></em>`,
      fig(v(lt.distance_km, 1, true), "km"), fig(v(lt.duration_min), "min"), fig(v(lt.avg_speed_kmh), "avg km/h"),
      fig(v(lt.max_speed_kmh), "top km/h"),
      fig(v(lt.wh_per_km, 1, true), "Wh/km", lt.efficiency_band === "efficient" ? "good" : lt.efficiency_band === "inefficient" ? "warn" : ""),
      fig(v(lt.energy_kwh, 2), "kWh"),
      fig(v(lt.soc_used_pct, 1, true), "% batt used"),
      fig(lt.cost != null ? n(lt.cost, 2, true) : "—", `cost ${cur || "RM"}`),
      fig(v(lt.eco_score), "eco score"),
      fig(v(pct, 1, true), "% batt now", pct != null && pct < 20 ? "warn" : ""),
      fig(v(range), "range km now"),
      fig(v(lt.out_temp), "°C then"),
    ].join("") : `<em class="gl-nv-th">No trip yet</em>${fig(v(pct, 1, true), "% batt now")}${fig(v(range), "range km now")}`;
    // Not navigating, the space under the speed holds what is left.
    const side = nav ? navBlock : `<div class="gl-nv-nav gl-nv-left"><em>On this charge</em><div class="gl-nv-row">
        ${rangeHere != null ? fig(v(rangeHere), "km at this rate")
          : t ? fig(v(range), "rated range km")
          : fig(nw && nw.energy_kwh != null && lt && lt.wh_per_km > 0 ? n(nw.energy_kwh * 1000 / lt.wh_per_km) : "—", "km at last trip's rate")}${fig(odo != null ? n(odo, 0) : "—", "odo km")}${nw && nw.out_temp != null ? fig(n(nw.out_temp, 0), "°C outside") : ""}</div></div>`;
    const speedF = nw ? `<div class="gl-nv-spd" style="color:${spd != null && spd > 0.5 ? glSkinColour(spd) : "#e8fbff"}">${spd != null ? Math.round(spd) : "—"}<small>km/h</small>
    <span class="gl-mapo-gear">${["P", "R", "N", "D"].map((g) => `<b class="${nw.shift === g ? "on" : ""}">${g}</b>`).join("")}</span></div>` : "";
    // Navigating, the rest of the route under the destination.
    const go = nav ? glToGo(o, (val, unit, tone = "", cls = "") => `<b class="${tone}${cls ? " " + cls : ""}${glNow(unit)}">${val}<small>${unit}</small></b>`).togo : null;
    const side2 = go && go.length ? side.replace(/<\/div>$/, `<div class="gl-nv-go2"><em>Rest of the route</em>${go.join("")}</div></div>`) : side;
    return `${speedF}${side2}<div class="gl-nv-trip gl-nv-full">${full}</div>`;
  }
  // A side box navigating: the route, then what the rest of it takes (all
  // from the car's own % on arrival and route figures), then this drive's
  // figures the design shows nowhere else. o1 / o2 give way on short screens.
  if (mini && nav) {
    const f = (val, unit, tone = "", cls = "") => `<b class="${tone}${cls ? " " + cls : ""}${glNow(unit)}">${val}<small>${unit}</small></b>`;
    const { now, pack, cur, togo } = glToGo(o, f);
    // This drive: only what the design has no other place for.
    const used = o.usedPct ?? (t && pack && t.energy_kwh > 0 ? Math.min(100, t.energy_kwh / pack * 100) : null);
    const costSoFar = glCostText(t && t.energy_kwh);
    const kwTxt = kw == null ? "—" : n(Math.abs(kw), 1);
    const kwF = f(kwTxt, kw != null && kw < 0 ? (now.charging ? "charge kW" : "regen kW") : "kW now", kw != null && kw < 0 ? "good" : "");
    const drive = !t ? [] : key === "dial" ? [
      f(v(t.regen_kwh, 2), "regen kWh", "good"), f(v(used, 2, true), "% batt used"), f(costSoFar, `cost ${cur}`, "", "o2"),
    ] : key === "cockpit" ? [
      f(v(t.distance_km, 1, true), "km"), f(v(t.duration_min), "min"), kwF, f(costSoFar, `cost ${cur}`, "", "o2"),
      f(v(now.out_temp), "°C outside", "", "o2"),
    ] : [
      f(costSoFar, `cost ${cur}`),
    ];
    return `${navBlock}${togo.length ? `<div class="gl-nv-trip gl-nv-mini gl-nv-go"><em class="gl-nv-sub">Rest of the route</em>${togo.join("")}</div>` : ""}${
      drive.length ? `<div class="gl-nv-trip gl-nv-mini gl-nv-go gl-nv-so"><em class="gl-nv-sub">This drive so far</em>${drive.join("")}</div>` : ""}`;
  }
  // A side box (Round Mix, Dial, the Cockpit) with no destination: the
  // drive, or parked the last trip, in full, then the battery now. Figures
  // marked o1 / o2 give way first on a short screen (style.css).
  if (mini && !nav) {
    const L = glLiveState.data || {}, now = nw || L.now || {};
    const bal = (lastData && lastData.battery_balance) || {};
    const pctNow = pct ?? now.battery_level ?? now.soc ?? bal.current_level_pct ?? bal.current_soc_pct ?? null;
    const estFull = lastData && lastData.battery && lastData.battery.est_full_range_km;
    const rangeNow = now.range_km ?? (pctNow != null && estFull ? Math.round(estFull * pctNow / 100) : null);
    const cur = o.cur || (lastData && lastData.currency) || "RM";
    const src = t || lt;
    const f = (val, unit, tone = "", cls = "") => `<b class="${tone}${cls ? " " + cls : ""}${glNow(unit)}">${val}<small>${unit}</small></b>`;
    let head = "", rows = [];
    if (t) {
      const packKwh = lastData && lastData.vehicle && lastData.vehicle.usable_capacity_kwh;
      const used = o.usedPct ?? Math.min(100, Math.max(+t.soc_used || 0, packKwh && t.energy_kwh > 0 ? t.energy_kwh / packKwh * 100 : 0));
      head = `This drive<span>since ${h(String(tripWhen(t.start_time) || "").split(" ").pop())}</span>`;
      rows = [
        f(v(t.distance_km, 1, true), "km"), f(v(t.duration_min), "min"),
        f(v(t.avg_speed_kmh), "avg km/h"), f(v(t.max_speed_kmh), "top km/h"),
        // Its own Wh/km only, under a "This drive" heading (no last trip's).
        f(v(tw ?? t.wh_per_km ?? t.driving_wh_per_km, 1, true), "Wh/km"), f(v(t.energy_kwh, 2), "net kWh"),
        f(v(t.regen_kwh, 2), "regen kWh", "good", "o1"), f(v(used, 2, true), "% batt used", "", "o1"),
        f(glCostText(t.energy_kwh), `cost ${cur}`, "", "o2"),
        f(v(now.out_temp), "°C outside", "", "o2"),
      ];
    } else if (lt) {
      const band = lt.efficiency_band === "efficient" ? "good" : lt.efficiency_band === "inefficient" ? "warn" : "";
      head = `Last trip<span>${h(lt.route || tripWhen(lt.start_time))}</span>`;
      rows = [
        f(v(lt.distance_km, 1, true), "km"), f(v(lt.duration_min), "min"),
        f(v(lt.avg_speed_kmh), "avg km/h"), f(v(lt.max_speed_kmh), "top km/h"),
        f(v(lt.wh_per_km, 1, true), "Wh/km", band), f(v(lt.energy_kwh, 2), "kWh"),
        f(v(lt.soc_used_pct, 1, true), "% batt used", "", "o1"), f(lt.cost != null ? n(lt.cost, 2, true) : "—", `cost ${cur}`, "", "o1"),
        f(v(lt.eco_score), "eco score", "", "o2"), f(v(lt.out_temp), "°C then", "", "o2"),
      ];
    }
    // The Cockpit has its battery bar right under this box: no need twice.
    // With no trip to show at all, the car itself fills the box.
    const odo = now.odo_km ?? (lastData && lastData.vehicle && lastData.vehicle.current_odo_km);
    const nowRow = navOnly && src ? "" : `<div class="gl-nv-now${src ? "" : " solo"}"><em>${src ? "Now" : "Car now"}</em>${f(pctNow != null ? n(pctNow, 1, true) : "—", "% batt", pctNow != null && pctNow < 20 ? "warn" : "")}${f(v(rangeNow), "range km")}${
      src ? "" : f(odo != null ? n(odo, 0) : "—", "odo km") + f(v(now.out_temp), "°C outside")}</div>`;
    return `${src ? `<div class="gl-nv-head">${head}</div><div class="gl-nv-trip gl-nv-mini">${rows.join("")}</div>` : ""}${nowRow}`;
  }
  const trip = [
    fig(v(dist, 1, true), "km"), fig(v(mins), "min"),
    ...(mini && nav ? [] : [fig(v(avg), "avg km/h")]),
    fig(v(whk, 1, true), "Wh/km"),
    ...(mini && nav ? [] : [fig(kw == null ? "—" : n(Math.abs(kw), 1), kw != null && kw < 0 ? (nw && nw.charging ? "charge kW" : "regen kW") : "kW", kw != null && kw < 0 ? "good" : "")]),
    fig(v(pct, 1, true), "% batt", pct != null && pct < 20 ? "warn" : ""),
  ].join("");
  // The Map design has its speed on the map: shown here when flipped.
  const speed = !mini && nw ? `<div class="gl-nv-spd" style="color:${spd != null && spd > 0.5 ? glSkinColour(spd) : "#e8fbff"}">${spd != null ? Math.round(spd) : "—"}<small>km/h</small>
    <span class="gl-mapo-gear">${["P", "R", "N", "D"].map((g) => `<b class="${nw.shift === g ? "on" : ""}">${g}</b>`).join("")}</span></div>` : "";
  // The Cockpit shows the trip and battery beside its map already: navigating,
  // its figures are the route's alone.
  if (navOnly && navBlock) return navBlock;
  return `${speed}${navBlock}<div class="gl-nv-trip">${trip}</div>`;
}
// No redraw while a finger is on the page. The page is rebuilt every second,
// and on an iPhone a touch that began on a piece the rebuild then throws away
// ends on that removed piece: the page never hears the finger lift, so the
// swipe (or the tap) does nothing. The newest reading waits and is drawn just
// after the finger lifts — late enough that a tap's click still lands — or
// after GL_HOLD_MAX_MS of holding, so a resting thumb never freezes the page.
const GL_HOLD = { id: null, t: 0, until: 0, d: null, timer: null, touchHeld: false };
const GL_HOLD_MAX_MS = 1500, GL_HOLD_AFTER_MS = 60;
function glHoldFlush() {
  clearTimeout(GL_HOLD.timer); GL_HOLD.timer = null;
  const d = GL_HOLD.d;
  GL_HOLD.d = null;
  if (d) renderGlance(d);
}
// Captured on the way down, so it is set before any other handler can redraw.
document.addEventListener("pointerdown", (e) => {
  if (!(e.target.closest && e.target.closest("#glance"))) return;
  GL_HOLD.id = e.pointerId; GL_HOLD.t = Date.now(); GL_HOLD.touchHeld = false;
}, { capture: true, passive: true });
const glHoldEnd = (e) => {
  if (GL_HOLD.id == null || e.pointerId !== GL_HOLD.id) return;
  GL_HOLD.id = null;
  GL_HOLD.until = Date.now() + GL_HOLD_AFTER_MS;
  if (GL_HOLD.d) { clearTimeout(GL_HOLD.timer); GL_HOLD.timer = setTimeout(glHoldFlush, GL_HOLD_AFTER_MS + 5); }
};
document.addEventListener("pointerup", glHoldEnd, { capture: true, passive: true });
// A cancelled touch is still a finger on the glass (its touch events carry
// on, see the swipe below): keep holding until it lifts, or GL_HOLD_MAX_MS.
document.addEventListener("pointercancel", (e) => {
  if (GL_HOLD.id != null && e.pointerId === GL_HOLD.id) GL_HOLD.touchHeld = true;
}, { capture: true, passive: true });
document.addEventListener("touchend", (e) => {
  if (!GL_HOLD.touchHeld || (e.touches && e.touches.length)) return;
  GL_HOLD.touchHeld = false;
  glHoldEnd({ pointerId: GL_HOLD.id });
}, { capture: true, passive: true });
// A swipe that changes the page draws at once: there is no click to wait for.
function glHoldRelease() {
  GL_HOLD.id = null; GL_HOLD.until = 0; GL_HOLD.d = null; GL_HOLD.touchHeld = false;
  clearTimeout(GL_HOLD.timer); GL_HOLD.timer = null;
}
function glHeld() {
  const now = Date.now();
  return (GL_HOLD.id != null && now - GL_HOLD.t < GL_HOLD_MAX_MS) || now < GL_HOLD.until;
}
function renderGlance(d) {
  const el = document.getElementById("glance");
  if (!el || !d) return;
  // The same ids for the gauges' glow filters on every redraw: numbered on
  // from the last redraw, every glowing part read as changed each second and
  // was rewritten (glMorph keeps what is unchanged).
  glDialSeq = 0;
  if (glHeld()) {
    GL_HOLD.d = d;
    if (!GL_HOLD.timer) {
      const wait = GL_HOLD.id != null ? GL_HOLD_MAX_MS - (Date.now() - GL_HOLD.t) : GL_HOLD.until - Date.now();
      GL_HOLD.timer = setTimeout(glHoldFlush, Math.max(0, wait) + 5);
    }
    return;
  }
  GL_HOLD.d = null;
  glAutoLive(d);
  const drv = d.driving || {}, eff = d.efficiency || {}, bal = d.battery_balance || {};
  const chg = d.charging || {}, bat = d.battery || {}, v = d.vehicle || {};
  const asmt = d.assessment || {};
  const cur = d.currency || "";
  // fx: always show the decimals (Live's Wh/km and battery %, "171.0" not
  // "171"), so the figure does not jump in width as a .0 comes and goes.
  const n = (x, dg = 0, fx = false) => (x == null || !Number.isFinite(+x) ? "—" : fmt(+x, dg, fx));
  const whkm = eff.avg_efficiency_wh_per_km ?? drv.avg_efficiency_wh_per_km;
  const rated = eff.rated_wh_per_km;
  const vsRated = eff.vs_rated_pct;
  const tripK = +bal.trip_kwh || +drv.trip_energy_used_kwh || 0, parkK = +bal.vampire_kwh || 0;
  const lt = (drv.recent_trips || [])[0];
  const bandTone = (b) => (b === "efficient" ? "tone-good" : b === "inefficient" ? "tone-warn" : "");
  const bandColour = (b) => (b === "efficient" ? "var(--green)" : b === "inefficient" ? "var(--amber)" : "var(--accent-2)");
  const panel = (title, body) => `<div class="gl-panel">${title ? `<div class="gl-label">${h(title)}</div>` : ""}${body}</div>`;
  const boxes = (...b) => `<div class="gl-stack">${b.join("")}</div>`;
  const none = (t) => `<div class="gl-line">${h(t)}</div>`;
  // Every page: a panel, the dial, a panel, and an optional line under them.
  const page = (left, dial, right, foot = "", head = "") => ({ body: `<div class="gl-page gl-3">
      <div class="gl-side">${left}</div><div class="gl-pod">${dial}</div><div class="gl-side">${right}</div></div>`,
    foot, head });

  const level = bal.current_level_pct ?? bal.current_soc_pct;
  const used = bal.used_pct;
  const kmPct = drv.km_per_soc_pct;
  const score = drv.eco_score;
  const scoreColour = (x) => (x == null ? "var(--muted)" : x >= 80 ? "var(--green)" : x >= 60 ? "var(--accent-2)" : "var(--amber)");
  const lastLine = lt ? `<div class="gl-msg"><span class="gl-msg-l">Last trip${lt.id != null ? ` #${lt.id}` : ""}</span>
      <span>${h(lt.route || tripWhen(lt.start_time))}</span>
      <strong>${n(lt.distance_km, 1, true)} km</strong><strong>${n(lt.wh_per_km, 1, true)} Wh/km</strong><strong>${n(lt.duration_min)} min</strong>
      ${lt.efficiency_band ? `<span class="gl-chip ${bandTone(lt.efficiency_band)}">${h(lt.efficiency_band)}</span>` : ""}</div>` : "";

  const pages = {
    // Live: the drive in progress, polled from /api/live (see glLive below).
    live: () => {
      const L = glLiveState.data, t = L && L.trip, nw = (L && L.now) || {};
      const spd = nw.speed_kmh != null ? +nw.speed_kmh : null;
      const inst = glLiveState.inst;   // {whkm, kw} from the last two polls
      const lvl = nw.battery_level ?? nw.soc;
      const fresh = nw.age_sec != null && glAge() < 120;
      const status = glStatusText();
      const foot = `<span class="gl-live ${t && fresh ? "on" : ""}"><b></b>${h(status)}</span>
        <button type="button" class="gl-chip gl-dimchip" data-gl-dim>${glDim.off ? "Always Bright" : "Auto Dim"}</button>
        ${!STATIC_MODE && !(spd > 0) ? `<button type="button" class="gl-chip gl-spotchip" data-gl-spot aria-label="Photo of the parking spot">${spot.busy ? "Saving…" : spot.msg === "Spot saved ✓" ? "Saved ✓" : (d.park_spot ? "📷 Spot ✓" : "📷 Spot")}</button>` : ""}
        ${nw.out_temp != null ? `<span class="gl-chip gl-opt">${n(nw.out_temp, 0)}°C outside</span>` : ""}
        ${nw.climate_on ? '<span class="gl-chip gl-opt">climate on</span>' : ""}
        ${t && t.eta ? `<span class="gl-chip gl-opt">ETA ${h(t.eta.place)} ${n(t.eta.eta_min)} min</span>` : ""}
        ${glSkinDots()}`;
      const ico = {
        dist: '<path d="M4 18 10 6l4 8 2-4 4 8"/>',
        time: '<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>',
        speed: '<path d="M4 15a8 8 0 1 1 16 0"/><path d="m12 15 4-5"/>',
        whkm: '<path d="M13 3 5 13h6l-1 8 8-10h-6l1-8Z"/>',
        batt: '<rect x="3" y="7" width="16" height="10" rx="2.5"/><path d="M22 11v2M7 10v4M11 10v4"/>',
        range: '<path d="M12 21s-6-5.6-6-11a6 6 0 0 1 12 0c0 5.4-6 11-6 11Z"/><circle cx="12" cy="10" r="2.2"/>',
        odo: '<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M7 10v4M11 10v4M15 10v4"/>',
        regen: '<path d="M20 12a8 8 0 1 1-3-6.2"/><path d="M20 4v4h-4"/>',
        cost: '<circle cx="12" cy="12" r="8.5"/><path d="M14.5 9.5c-.5-1-1.5-1.5-2.5-1.5-1.5 0-2.5.8-2.5 2s1 1.7 2.5 2 2.5.8 2.5 2-1 2-2.5 2c-1 0-2-.5-2.5-1.5M12 6.5v11"/>',
        temp: '<path d="M10 14V5a2 2 0 1 1 4 0v9a4 4 0 1 1-4 0Z"/>',
      };
      // The unit is the tile's label (km, min, Wh/km), so the number alone
      // fills the width and can be drawn much larger.
      const tile = (k, label, value, tone = "", cls = "") => `<div class="gl-rt ${tone} ${cls}${glNow(label)}">
          <i><svg viewBox="0 0 24 24" aria-hidden="true">${ico[k]}</svg></i>
          <span>${h(label)}</span><strong>${value}</strong></div>`;
      const pct = lvl != null ? Math.max(0, Math.min(100, +lvl)) : null;
      if (glLiveSkin > 0) {
        const twA = t ? (t.wh_per_km ?? t.driving_wh_per_km) : null;
        const odoA = nw.odo_km ?? (lastData && lastData.vehicle && lastData.vehicle.current_odo_km);
        const hist = glLiveState.hist || [];
        const traceHtml = glEffTrace(hist, rated);
        return { body: glAltSkin(glLiveSkin, {
          // The battery: the car's own reading, else (parked, the car not yet
          // heard from since a restart) the dashboard's, as the Cockpit does.
          t, nw, spd, kw: inst && inst.kw != null ? inst.kw : null, tw: twA, pct: pct ?? (bal && (bal.current_level_pct ?? bal.current_soc_pct)) ?? null, odo: odoA, hist, regenKwh: t && t.regen_kwh != null ? t.regen_kwh : null,
          range: nw.range_km ?? null, rated, lt, trace: traceHtml,
          nowWh: inst && inst.whkm != null ? inst.whkm : null,
          // Range at this drive's rate, once the drive is long enough for
          // its rate to mean something: 0.2 km in, pulling away at 499 Wh/km,
          // it read 122 km against a rated 384 (12 Nov 2026). Until then the
          // car's own rated range shows.
          rangeHere: nw.energy_kwh != null && twA >= GL_RANGE_MIN_WH && t && +t.distance_km >= GL_RANGE_MIN_KM ? nw.energy_kwh * 1000 / twA : null, n,
          // Parked, the last trip's (as its Net kWh beside it): "—" before.
          usedPct: t ? Math.min(100, Math.max(+t.soc_used || 0, lastData && lastData.vehicle && lastData.vehicle.usable_capacity_kwh && t.energy_kwh > 0
            ? t.energy_kwh / lastData.vehicle.usable_capacity_kwh * 100 : 0)) : (lt && lt.soc_used_pct != null ? +lt.soc_used_pct : null),
          packKwh: lastData && lastData.vehicle && lastData.vehicle.usable_capacity_kwh,
          cur: (lastData && lastData.currency) || "RM",
          nav: (L && L.nav) || null,
        }), foot };
      }
      if (!t) {
        // Parked: the car now on the left, the last drive on the right, in the
        // same tiles as the driving view. The odometer comes from the
        // dashboard until the car next sends one (it only does when it moves).
        const odo = nw.odo_km ?? (lastData && lastData.vehicle && lastData.vehicle.current_odo_km);
        // Until the car's own reading arrives (the app has just restarted, and
        // the car sends level and range only when they change), the figures the
        // dashboard already holds stand in.
        const dashPct = bal && (bal.current_level_pct ?? bal.current_soc_pct);
        const pctShown = pct ?? (dashPct != null ? dashPct : null);
        const estFull = d.battery && d.battery.est_full_range_km;
        const rangeShown = nw.range_km ?? (pctShown != null && estFull ? Math.round(estFull * pctShown / 100) : null);
        const band = lt && lt.efficiency_band ? bandTone(lt.efficiency_band) : "";
        const ltTone = band === "tone-good" ? "good" : band === "tone-warn" || band === "tone-bad" ? "warn" : "";
        return page(
          `<div class="gl-trip">
            <div class="gl-trip-h"><b class="rec idle"></b>Car now<em>${!L ? "connecting…" : nw.age_sec != null ? `${nw.age_sec < 90 ? nw.age_sec + "s" : Math.round(nw.age_sec / 60) + " min"} ago` : ""}</em></div>
            <div class="gl-rts gl-rts8">
              ${lt ? [
                tile("dist", "Trip km", lt.distance_km != null ? n(lt.distance_km, 1, true) : "—"),
                tile("time", "Trip min", lt.duration_min != null ? n(lt.duration_min) : "—"),
                tile("speed", "Trip avg", lt.avg_speed_kmh != null ? n(lt.avg_speed_kmh) : "—"),
                tile("speed", "Trip top", lt.max_speed_kmh != null ? n(lt.max_speed_kmh) : "—"),
                tile("whkm", "Trip Wh/km", lt.wh_per_km != null ? n(lt.wh_per_km, 1, true) : "—", ltTone),
                tile("regen", "Trip kWh", lt.energy_kwh != null ? n(lt.energy_kwh, 2) : "—"),
              ].join("") : (() => {
                // No trip yet: the car now, six figures.
                const lc = d.last_charge || {};
                const at = Date.parse(lc.end_time || lc.start_time || "");
                const hrs = at ? Math.max(0, (Date.now() - at) / 3600000) : null;
                return [
                  tile("batt", "Batt %", pctShown != null ? n(pctShown, 1, true) : "—", pctShown != null && pctShown < 20 ? "warn" : "good"),
                  tile("range", "Range km", rangeShown != null ? n(rangeShown) : "—"),
                  tile("odo", "Odo km", odo != null ? fmt(odo) : "—"),
                  tile("temp", "Outside °C", nw.out_temp != null ? n(nw.out_temp, 0) : "—"),
                  tile("batt", "Charged to %", lc.end_soc != null ? n(lc.end_soc) : "—"),
                  tile("time", "Charged h ago", hrs == null ? "—" : hrs < 48 ? n(hrs) : `${n(hrs / 24)}d`),
                ].join("");
              })()}
            </div>
          </div>`,
          glSpeedo({ value: spd, max: 160, gear: nw.shift, acc: glLiveState.acc, label: "Speed", odo: odo != null ? fmt(odo) : null }),
          // The map of where the car stands, the last trip over it.
          `<div class="gl-navside">${glMapArea("cockpit", `<div class="gl-map-slot gl-map-mini" data-map="mini">
            ${nw.lat == null ? '<div class="gl-map-wait">Waiting for the car\'s location…</div>' : ""}
            ${L && L.nav ? `<div class="gl-mapo gl-mapo-mini">
              ${L.nav.minutes != null ? `<b>${glClockIn(L.nav.minutes)}<small>${h(glNavName(L.nav.name) || "arrive")}</small></b>` : ""}
              ${L.nav.km != null ? `<b>${n(L.nav.km, 1, true)}<small>km</small></b>` : ""}
              ${L.nav.arrive_pct != null ? `<b class="${L.nav.arrive_pct < 15 ? "warn" : "good"}">${n(L.nav.arrive_pct)}<small>% arrive</small></b>` : ""}
            </div>` : lt ? `<div class="gl-mapo gl-mapo-mini gl-mapo-last">
              <em>Last trip${lt.id != null ? " #" + lt.id : ""} · ${h(tripWhen(lt.start_time).split(" ").pop())}</em>
              <div><b>${n(lt.distance_km, 1, true)}<small>km</small></b><b>${n(lt.duration_min)}<small>min</small></b>
              <b>${lt.avg_speed_kmh != null ? n(lt.avg_speed_kmh) : "—"}<small>avg km/h</small></b>
              <b class="${ltTone}">${n(lt.wh_per_km, 1, true)}<small>Wh/km</small></b></div>
            </div>` : ""}
          </div>`, { nav: (L && L.nav) || null, t: null, lt, kw: null, pct, tw: null, n, navOnly: true })}
          <div class="gl-battbar gl-battbar-slim">
            <div class="gl-battbar-top"><span>Battery${rangeShown != null ? `<em class="gl-rated">${n(rangeShown)} km</em>` : ""}</span><strong>${pctShown != null ? n(pctShown, 1, true) : "—"}<small>%</small></strong></div>
            <div class="gl-battbar-cell"><i style="width:${pctShown ?? 0}%;background:${(pctShown ?? 0) < 20 ? "#ff6b70" : "var(--green)"}"></i></div></div></div>`,
          foot, glHeadChips([
            // The last trip in full is in the box on the right already.
            (() => { const cb = glChargeBy(d.charge_plan); return cb ? ["Charge by", cb.when] : null; })(),
            nw.out_temp != null ? ["Outside", `${n(nw.out_temp, 0)}°C`] : null,
            (() => {
              const lc = d.last_charge, at = lc && Date.parse(lc.end_time || lc.start_time || "");
              if (!at) return null;
              const hrs = Math.max(0, (Date.now() - at) / 3600000);
              return ["Charged", (hrs < 1 ? "just now" : hrs < 48 ? `${Math.round(hrs)} h ago` : `${Math.round(hrs / 24)} d ago`)
                + (lc.end_soc != null ? ` · ${n(lc.end_soc)}%` : "")];
            })(),
          ]));
      }
      // Energy over distance, as the car's "Current Drive" shows it.
      const tw = t.wh_per_km ?? t.driving_wh_per_km;
      // Left: a trip computer of icon tiles. Right: the map and the battery bar.
      const kw = inst && inst.kw != null ? inst.kw : null;
      // The car's battery % moves in whole steps, which barely register on a short
      // drive: take the larger of that and the energy used over the pack size.
      const packKwh = lastData && lastData.vehicle && lastData.vehicle.usable_capacity_kwh;
      const usedPct = Math.min(100, Math.max(+t.soc_used || 0, packKwh && t.energy_kwh > 0 ? t.energy_kwh / packKwh * 100 : 0));
      const battBar = `<div class="gl-battbar">
          <div class="gl-battbar-top"><span>Battery${nw.range_km != null ? `<em class="gl-rated" data-opt="2">rated ${n(nw.range_km)}<i data-opt="1"> km</i></em>` : ""}</span><strong>${pct == null ? "—" : n(pct, 1, true)}<small>%</small></strong></div>
          <div class="gl-battbar-cell"><i style="width:${pct ?? 0}%;background:${(pct ?? 0) < 20 ? "#ff6b70" : "var(--green)"}"></i></div>
          <div class="gl-power-sub">used ${n(usedPct, 2, true)}% this drive · ${n(t.energy_kwh, 2)} kWh</div></div>`;
      const twTone = rated && tw ? (tw > rated ? "warn" : "good") : "";
      const odoNow = nw.odo_km ?? (lastData && lastData.vehicle && lastData.vehicle.current_odo_km);
      // How far the energy left would go at this drive's Wh/km.
      const estRange = nw.energy_kwh != null && tw >= GL_RANGE_MIN_WH ? nw.energy_kwh * 1000 / tw : null;
      // The right side is a small map following the car (the route and the
      // car's arrival figures on it while navigating), the battery bar under
      // it. The drive's Wh/km takes the Max km/h tile's place on the left,
      // and the power sits on the map.
      const navC = L && L.nav;
      {
        const mini = glMapArea("cockpit", `<div class="gl-map-slot gl-map-mini" data-map="mini">
            ${nw.lat == null ? '<div class="gl-map-wait">Waiting for the car\'s location…</div>' : ""}
            ${navC ? `<div class="gl-mapo gl-mapo-mini">
              ${navC.minutes != null ? `<b>${glClockIn(navC.minutes)}<small>${h(glNavName(navC.name) || "arrive")}</small></b>` : ""}
              ${navC.km != null ? `<b>${n(navC.km, 1, true)}<small>km</small></b>` : ""}
              ${navC.arrive_pct != null ? `<b class="${navC.arrive_pct < 15 ? "warn" : "good"}">${n(navC.arrive_pct)}<small>% arrive</small></b>` : ""}
            </div>` : ""}
          </div>`, { nav: navC, t, lt, kw, pct, tw: t && (t.wh_per_km ?? t.driving_wh_per_km), n, navOnly: true });
        return page(
          `<div class="gl-trip">
            <div class="gl-trip-h"><b class="rec"></b>Trip computer<em>since ${h(String(tripWhen(t.start_time) || "").split(" ").pop())}</em></div>
            <div class="gl-rts gl-rts8">
              ${tile("dist", "km", n(t.distance_km, 1, true))}
              ${tile("time", "min", n(t.duration_min))}
              ${tile("speed", "Avg km/h", n(t.avg_speed_kmh))}
              ${tile("speed", "Top km/h", t.max_speed_kmh != null ? n(t.max_speed_kmh) : "—")}
              ${tile("whkm", "Wh/km", tw != null ? n(tw, 1, true) : "—", twTone)}
              ${tile(kw != null && kw < 0 ? "regen" : "whkm", kw != null && kw < 0 ? (nw.charging ? "Charge kW" : "Regen kW") : "Power kW",
                kw == null ? "—" : n(Math.abs(kw), 1, true), kw != null && kw < 0 ? "good" : "")}
            </div>
          </div>`,
          glSpeedo({ value: spd, max: 160, mark: t.max_speed_kmh, gear: nw.shift, acc: glLiveState.acc, label: "Speed",
            odo: odoNow != null ? n(odoNow, 1) : null }),
          `<div class="gl-navside">${mini}${battBar}</div>`,
          foot, glHeadChips([
            // What is left and what it cost, in the header strip.
            t.distance_km >= GL_RANGE_MIN_KM && estRange != null ? ["At rate", `${n(estRange)} km`] : null,
            t.regen_kwh != null ? ["Regen", `${n(t.regen_kwh, 2)} kWh`] : null,
            glCost(t.energy_kwh) != null ? [`Cost ${cur || "RM"}`, glCostText(t.energy_kwh)] : null,
            nw.out_temp != null ? ["Outside", `${n(nw.out_temp, 0)}°C`] : null,
          ]));
      }
    },
    // Drive: boxes, the Wh/km dial, and how the distance splits by speed.
    drive: () => {
      const top = Math.max(300, Math.ceil(((whkm || 0) * 1.25) / 50) * 50);
      const sb = Object.entries(drv.distance_by_speed_band || {});
      const sbC = ["#ff6b70", "var(--amber)", "var(--teal)", "var(--accent-2)"];
      return page(
        boxes(glBox("Distance", n(drv.total_distance_km, 1), "km"), glBox("Trips", n(drv.total_drives), ""),
          glBox("Drive time", n(drv.total_duration_h, 1), "h")),
        glDial({ value: whkm, min: 0, max: top, step: 25,
          bands: rated ? [{ from: 0, to: rated, colour: "var(--green)" }, { from: rated, to: top, colour: "var(--amber)" }] : [],
          mark: rated, centre: n(whkm, 1, true), unit: "Wh/km",
          colour: vsRated != null && vsRated > 0 ? "var(--amber)" : "var(--green)",
          sub: vsRated == null ? null : { text: `${vsRated > 0 ? "+" : ""}${n(vsRated, 1)}% vs rated`,
            colour: vsRated > 0 ? "var(--amber)" : "var(--green)" }, label: "Efficiency" }),
        `${sb.length ? panel("Distance by speed", glSplit(sb.map(([k, x], q) => ({ v: +x || 0, colour: sbC[q % 4],
            label: k.replace(/\s*\(.*\)/, ""), text: `${n(x, 0)} km` })))) : ""}
         ${glSegs([
           { label: "Avg speed", text: `${n(drv.avg_speed_kmh)} km/h`, share: (drv.avg_speed_kmh || 0) / 110, colour: (q) => q > .8 ? "var(--amber)" : "#22d3ee" },
           { label: "Energy", text: `${n(tripK + parkK, 1)} kWh`, share: (tripK + parkK) / ((bal.full_charge_kwh ?? v.usable_capacity_kwh) || 75), colour: "var(--accent-2)" },
           { label: "Cost", text: `${n(drv.total_cost, 2)} ${cur}`, share: Math.min(1, (+drv.cost_per_km || 0) / .3), colour: "#ff6b70" }])}`,
        lastLine);
    },
    // Efficiency: horizontal bars, a half gauge, vertical bars.
    eff: () => {
      const bands = Object.entries(drv.efficiency_by_speed_band || {});
      const daily = Object.entries(eff.daily_efficiency || {}).slice(-7);
      const lim = Math.max(30, Math.ceil(Math.abs(vsRated ?? 0) / 10) * 10);
      return page(
        panel("By speed · Wh/km", bands.length ? glHBars(bands.map(([k, x]) => ({ label: k.replace(/\s*\(.*\)/, ""), value: x })),
          { mark: rated }) : none("No speed data")),
        glHalf({ value: vsRated, min: -lim, max: lim,
          bands: [{ from: -lim, to: 0, colour: "var(--green)" }, { from: 0, to: lim, colour: "var(--amber)" }],
          centre: vsRated == null ? "—" : `${vsRated > 0 ? "+" : ""}${n(vsRated, 1)}%`, unit: "versus rated",
          colour: (vsRated ?? 0) > 0 ? "var(--amber)" : "var(--green)",
          sub: { text: `${n(whkm, 1, true)} Wh/km · rated ${n(rated)}` } }),
        panel(rated ? `By day · - - rated ${n(rated)}` : "By day", daily.length ? glVBars(daily.map(([k, x]) => ({ label: k.slice(8), value: x,
          colour: rated && x > rated ? "var(--amber)" : "var(--teal)" })), { mark: rated }) : none("No daily data")),
        `<span class="gl-chip">best ${n(eff.best_efficiency_wh_per_km)} Wh/km</span>
         <span class="gl-chip">worst ${n(eff.worst_efficiency_wh_per_km)} Wh/km</span>`);
    },
    // Battery: where the energy went, a battery of lit cells, LED meters.
    battery: () => {
      const ch = bat.capacity_health;
      const pack = +(bal.full_charge_kwh ?? v.usable_capacity_kwh) || 0;
      // The cells show the level now; else what is left of a charge; else,
      // for a window of many charges, km per 1% against a 7 km scale.
      const shown = level ?? (used != null ? Math.max(0, 100 - used) : kmPct ? Math.min(100, kmPct / 7 * 100) : null);
      return page(
        `${panel("Where it went", glSplit([
          { v: tripK, colour: "var(--accent-2)", label: "driving", text: `${n(tripK, 1)}` },
          { v: parkK, colour: "var(--amber)", label: "parked", text: `${n(parkK, 2)}` }]))}
         ${boxes(glBox("Used", n(bal.used_kwh, 1), "kWh"), glBox("Pack", n(pack, 1), "kWh"))}`,
        glBatteryShape(shown ?? 0, (shown ?? 0) < 20 ? "#ff6b70" : "var(--green)",
          level != null ? `${Math.round(level)}%` : used != null ? `${n(used, 1)}%` : n(kmPct, 2),
          level != null ? "battery now" : used != null ? "used this window" : "km per 1%"),
        glSegs([
          { label: "Health", text: ch ? `${n(ch.health_pct, 1)}%` : "—", share: ch ? ch.health_pct / 100 : 0, colour: "var(--green)" },
          { label: "km per 1%", text: `${n(kmPct, 2)} km`, share: (kmPct || 0) / 7, colour: "var(--teal)" },
          { label: "Driving share", text: tripK + parkK > 0 ? `${n(tripK / (tripK + parkK) * 100, 0)}%` : "—",
            share: tripK + parkK > 0 ? tripK / (tripK + parkK) : 0, colour: "var(--accent-2)" }]));
    },
    // Trips: recent bars, a donut of how the trips went, boxes.
    trips: () => {
      const rec = (drv.recent_trips || []).slice(0, 6).reverse();
      const all = drv.recent_trips || [];
      const cnt = (b) => all.filter((t) => t.efficiency_band === b).length;
      return page(
        panel(rated ? `Recent · Wh/km · - - rated ${n(rated)}` : "Recent · Wh/km", rec.length ? glVBars(rec.map((t) => ({
          label: t.id != null ? (t.id > 9999 ? `${t.id}` : `#${t.id}`) : tripWhen(t.start_time).slice(0, 6),
          value: t.wh_per_km, colour: bandColour(t.efficiency_band) })), { mark: rated }) : none("No trips")),
        glDonut([
          { v: cnt("efficient"), colour: "var(--green)", label: "efficient", text: cnt("efficient") },
          { v: cnt("typical"), colour: "var(--accent-2)", label: "typical", text: cnt("typical") },
          { v: cnt("inefficient"), colour: "var(--amber)", label: "inefficient", text: cnt("inefficient") }],
          score == null ? "—" : String(Math.round(score)), `driving score${drv.eco_grade ? ` · ${drv.eco_grade}` : ""}`),
        boxes(glBox("Longest", n(drv.longest_trip_km, 1), "km"), glBox("Avg trip", n(drv.avg_trip_distance_km, 1), "km"),
          glBox("Top speed", n(drv.max_speed_kmh), "km/h")),
        lastLine);
    },
    // Charging: boxes, a 24-hour clock of when energy went in, LED meters.
    charge: () => page(
        boxes(glBox("Charged", n(chg.total_energy_kwh, 1), "kWh"), glBox("Sessions", n(chg.total_sessions), ""),
          glBox("Paid", n(chg.total_cost, 2), cur)),
        glClock(chg.energy_by_hour || {}, "var(--violet)", `${n(chg.total_energy_kwh, 0)}`, "kWh by hour"),
        `${glSegs([
            { label: "Charged to (avg)", text: `${n(chg.avg_end_soc)}%`, share: (chg.avg_end_soc || 0) / 100,
              colour: (q) => q >= .9 ? "var(--amber)" : q >= .8 ? "var(--green)" : "var(--violet)" },
            { label: "To 100%", text: `${n(chg.full_charge_share_pct)}% of charges`, share: (chg.full_charge_share_pct || 0) / 100, colour: "var(--amber)" },
            { label: "Per kWh", text: `${n(chg.avg_cost_per_kwh, 2)} ${cur}`, share: Math.min(1, (chg.avg_cost_per_kwh || 0) / 2), colour: "#ff6b70" }])}
         ${panel("AC vs DC", glSplit([
           { v: +chg.ac_energy_kwh || 0, colour: "var(--teal)", label: "AC", text: n(chg.ac_energy_kwh, 1) },
           { v: +chg.dc_energy_kwh || 0, colour: "#ff6b70", label: "DC", text: n(chg.dc_energy_kwh, 1) }]))}`),
    // Parked: boxes, a donut of driving against parked time, a half gauge.
    parked: () => {
      const hrs = +bal.vampire_hours || 0, drvH = +drv.total_duration_h || 0;
      const perDay = hrs > 0 ? parkK / hrs * 24 : null;
      const vd = drv.vampire_drain || {};
      return page(
        boxes(glBox("Stops", n(bal.vampire_gaps ?? vd.gaps), ""),
          glBox("Longest", n(bal.vampire_longest_hours ?? (vd.longest || {}).hours, 1), "h"),
          glBox("Lost", n(parkK, 2), "kWh")),
        glDonut([
          { v: drvH, colour: "var(--accent-2)", label: "driving", text: `${n(drvH, 1)} h` },
          { v: hrs, colour: "#38bdf8", label: "parked", text: `${n(hrs, 0)} h` }],
          hrs + drvH > 0 ? `${n(hrs / (hrs + drvH) * 100, 0)}%` : "—", "of the time parked"),
        `${glHalf({ value: perDay, min: 0, max: 3,
            bands: [{ from: 0, to: 1, colour: "var(--green)" }, { from: 1, to: 2, colour: "var(--amber)" }, { from: 2, to: 3, colour: "#ff6b70" }],
            centre: perDay == null ? "—" : n(perDay, 2), unit: "kWh lost per parked day",
            colour: perDay != null && perDay > 1 ? "var(--amber)" : "#38bdf8" })}
         ${bal.vampire_longest_inducer ? panel("Longest stop drew", `<div class="gl-line"><strong>${h(bal.vampire_longest_inducer)}</strong></div>`) : ""}`);
    },
    // Cost: boxes, rings for where the money went, AC against DC.
    cost: () => {
      const per100 = drv.cost_per_km != null ? drv.cost_per_km * 100 : null;
      const pc = d.petrol_comparison;
      const ac = +chg.ac_cost || 0, dc = +chg.dc_cost || 0, paid = ac + dc;
      return page(
        boxes(glBox("Driving", n(drv.total_cost, 2), cur), glBox("Charging", n(chg.total_cost, 2), cur),
          glBox("Per kWh", n(chg.avg_cost_per_kwh, 2), cur)),
        glRings([
          { label: "AC", text: `${n(ac, 2)}`, share: paid ? ac / paid : 0, colour: "var(--teal)" },
          { label: "DC", text: `${n(dc, 2)}`, share: paid ? dc / paid : 0, colour: "#ff6b70" },
          { label: "Driven", text: `${n(drv.total_cost, 2)}`, share: paid ? Math.min(1, (+drv.total_cost || 0) / paid) : 0, colour: "var(--amber)" }],
          per100 == null ? "—" : n(per100, 1), `${cur} / 100 km`),
        `${pc && pc.savings != null ? boxes(glBox(pc.savings >= 0 ? "Saved vs petrol" : "More than petrol",
            n(Math.abs(pc.savings), 2), cur, pc.savings >= 0 ? "tone-good" : "tone-warn")) : ""}
         ${glSegs([
           { label: "Per km", text: `${n(drv.cost_per_km, 3)} ${cur}`, share: Math.min(1, (+drv.cost_per_km || 0) / .3), colour: "#ff6b70" },
           { label: "DC share", text: paid ? `${n(dc / paid * 100, 0)}%` : "—", share: paid ? dc / paid : 0, colour: "var(--amber)" }])}`);
    },
    // Tips: the assessment as a hexagon badge between tip cards.
    tips: () => {
      const recs = (asmt.recommendations || d.recommendations || []).slice(0, 4);
      const card = (r) => `<div class="gl-tip"><span class="gl-chip ${r.priority === "high" ? "tone-warn" : ""}">${h(r.category || r.priority || "")}</span>
        <div class="gl-tip-t">${h(r.title || "")}</div></div>`;
      const sc = asmt.score;
      return page(
        recs.slice(0, 2).map(card).join("") || none("Nothing to change"),
        glBadge(sc, asmt.grade, scoreColour(sc), "overall assessment"),
        recs.length > 2 ? recs.slice(2, 4).map(card).join("")
          : (asmt.strengths || []).slice(0, 2).map((st) => `<div class="gl-tip"><span class="gl-chip tone-good">doing well</span>
              <div class="gl-tip-t">${h(st.title || st)}</div></div>`).join(""),
        asmt.verdict ? `<div class="gl-line">${h(asmt.verdict)}</div>` : "");
    },
  };
  if (!pages[glanceTab]) glanceTab = "drive";
  const side = glPref("glanceRail", "left");
  el.classList.toggle("gl-rail-right", side === "right");
  const rail = `<nav class="gl-rail" aria-label="Glance pages">
      ${GLANCE_TABS.map((t) => `<button type="button" class="gl-tab${t.id === glanceTab ? " on" : ""}${
        t.id === "live" && ((glLiveState.data && glLiveState.data.driving) || d.live_trip) ? " gl-tab-live" : ""}" data-gl-tab="${t.id}"
        style="--tc:${t.c}" title="${t.label}" aria-label="${t.label}"><span class="gl-tab-face"><svg viewBox="0 0 24 24" aria-hidden="true">${t.ico}</svg></span></button>`).join("")}
    </nav>`;
  const cur_tab = GLANCE_TABS.find((t) => t.id === glanceTab);
  const name = v.name || v.model || "EV";
  const pg = pages[glanceTab]();
  // The rail sits in the same row as the page, centred beside it, so the
  // spine lines up with the side boxes rather than the whole screen.
  // The page is redrawn every second while live, and a redraw would restart
  // every CSS animation from its first frame (the scan line never got past the
  // top). Each animation reads its starting point from a shared clock instead,
  // so it carries on from where it was.
  const clock = Date.now();
  for (const ms of [450, 1200, 1400, 1600, 2400, 3100, 3200, 4500, 7000]) {
    el.style.setProperty(`--p${ms}`, `-${clock % ms}ms`);
  }
  glPaint(el, `<div class="gl-main" style="--tc:${cur_tab.c}">${GL_FRAME}
    <div class="gl-head"><span class="gl-tabname">${h(cur_tab.label)}</span><h2>${h(name)}</h2>
      <span class="gl-sub">${h(glanceTab === "live"
        ? (glLiveState.data && glLiveState.data.driving && glLiveState.data.trip && glLiveState.data.trip.start_time
          ? `drive since ${tripWhen(glLiveState.data.trip.start_time)}` : "right now")
        : (d.window_label || `${d.window_days}-day window`))}</span>
      ${pg.head || ""}
      ${glanceTab === "live" ? '<span class="gl-chip tone-warn gl-stalechip">' + h(glStale.text || "Car Signal Weak · Catching Up") + "</span>" : ""}
      ${glanceTab === "live" && spotAuto.status ? `<span class="gl-chip gl-spotstat">${h(spotAuto.status)}</span>` : ""}
      <button type="button" class="gl-swap" data-gl-swap title="Move the tabs to the other side"
        aria-label="Move the tabs to the other side"><svg viewBox="0 0 24 24" aria-hidden="true">
        <path d="M7 7h13M17 4l3 3-3 3M17 17H4M7 14l-3 3 3 3"/></svg></button>
      <button class="gl-close" type="button" data-glance-close>Close</button></div>
    <div class="gl-body">${rail}${pg.body}</div>
    ${pg.foot ? `<div class="gl-foot">${glanceTab === "live" ? pg.foot.replace(/(data-gl-dim>[^<]*<\/button>)/, (m) => m + glFlipChip(pg.body)) : pg.foot}</div>` : ""}</div>`);
  glFit(el);
  glMapMount(el);
}

// Puts a redraw on the page. With a map showing, and the new page having a
// map in the same place, the map stays where it is and the page is rebuilt
// around it: the boxes that hold the map are kept (their classes and styles
// brought up to date) and everything else is replaced. Until 13 Nov 2026
// the whole page was replaced and the map lifted out and put back into it,
// once a second, which made the phone set the map's drawing up again each
// time. Anything else (no map, figures, another layout) replaces the page.
// The page as it is made like the page to be, changing only what differs:
// a child the same as before stays (the frame, the rail, labels, a figure
// that has not moved), a changed one of the same kind is gone into, anything
// else replaced. The whole page used to be rebuilt every second, the static
// frame and every label with it, for the phone to lay out and paint again.
function glMorph(a, b, depth) {
  const A = a.childNodes, B = [...b.childNodes];
  if (A.length !== B.length) { a.replaceChildren(...B); return; }
  for (let i = 0; i < B.length; i++) {
    const x = A[i], y = B[i];
    if (x.isEqualNode(y)) continue;
    if (x.nodeType === 3 && y.nodeType === 3) { x.data = y.data; continue; }
    if (depth > 0 && x.nodeType === 1 && y.nodeType === 1 && x.tagName === y.tagName
        && !(GL_MAP.host && (x === GL_MAP.host || x.contains(GL_MAP.host)))) {
      glSyncAttrs(x, y);
      glMorph(x, y, depth - 1);
      continue;
    }
    a.replaceChild(y, x);
  }
}
function glSyncAttrs(a, b) {
  // The same names in the same order: only the values that differ are set.
  // Otherwise all are written again in the new order, so the page comes out
  // exactly as written (a box turned from figures to map kept its old
  // attributes first and took the new ones on at the end).
  const A = a.attributes, B = b.attributes;
  let same = A.length === B.length;
  for (let i = 0; same && i < B.length; i++) same = A[i].name === B[i].name;
  if (same) {
    for (const at of [...B]) if (a.getAttribute(at.name) !== at.value) a.setAttribute(at.name, at.value);
    return;
  }
  for (const at of [...A]) a.removeAttribute(at.name);
  for (const at of [...B]) a.setAttribute(at.name, at.value);
}
const GL_MORPH_DEPTH = 8;
function glPaint(el, html) {
  const host = GL_MAP.host;
  const slot = host && host.parentElement && el.contains(host) ? host.parentElement : null;
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  if (slot && slot.classList.contains("gl-map-slot")) {
    const next = tpl.content.querySelector(".gl-map-slot:not(.gl-numsv)");
    if (next && glPaintAround(el, slot, host, tpl.content, next)) return;
    el.innerHTML = html;
    return;
  }
  // No map on the page: the whole page morphed, unless it was empty.
  if (el.firstChild) glMorph(el, tpl.content, GL_MORPH_DEPTH);
  else el.replaceChildren(...tpl.content.childNodes);
}
function glPaintAround(el, slot, host, root, next) {
  // The boxes from the page down to the map, in the page as it is and as
  // it is to be. They must match in depth and kind, or the page is replaced.
  const was = [], now = [];
  for (let n = slot; n && n !== el; n = n.parentElement) was.unshift(n);
  for (let n = next; n && n !== root; n = n.parentNode) now.unshift(n);
  if (!was.length || was.length !== now.length) return false;
  for (let i = 0; i < was.length; i++) if (was[i].tagName !== now[i].tagName) return false;
  const sync = glSyncAttrs;
  let pa = el, pb = root;
  for (let i = 0; i < was.length; i++) {
    const keep = was[i], fresh = now[i];
    // Around the kept box: each old neighbour made like the new one in the
    // same place (unchanged ones untouched), when the two sides match in
    // number; else the old ones out and the new ones in, in order.
    const olds = [...pa.childNodes], news = [...pb.childNodes];
    const ko = olds.indexOf(keep), kn = news.indexOf(fresh);
    if (olds.length === news.length && ko === kn) {
      for (let j = 0; j < olds.length; j++) {
        if (j === ko) continue;
        const x = olds[j], y = news[j];
        if (x.isEqualNode(y)) continue;
        if (x.nodeType === 3 && y.nodeType === 3) { x.data = y.data; continue; }
        if (x.nodeType === 1 && y.nodeType === 1 && x.tagName === y.tagName) {
          glSyncAttrs(x, y); glMorph(x, y, GL_MORPH_DEPTH); continue;
        }
        pa.replaceChild(y, x);
      }
    } else {
      for (const c of olds) if (c !== keep) c.remove();
      let before = true;
      for (const c of news) {
        if (c === fresh) { before = false; continue; }
        if (before) pa.insertBefore(c, keep); else pa.appendChild(c);
      }
    }
    sync(keep, fresh);
    pa = keep; pb = fresh;
  }
  // Inside the map's box: the map stays, what is drawn over it is renewed.
  for (const c of [...slot.childNodes]) if (c !== host) c.remove();
  for (const c of [...next.childNodes]) slot.appendChild(c);
  return true;
}

// The Live page's map. One map for the whole session, made the first time a
// page asks for one and moved into each redraw's slot: the page is rebuilt up
// to five times a second, and a map rebuilt that often would reload its tiles
// every time (and, with Google, count as a new map load each time). Two
// engines draw it: Google Maps in a dark style with live traffic when the
// server has a Google Maps key (GOOGLE_MAPS_KEY), else Leaflet with CARTO's
// dark tiles. Google failing (a bad key, no network to it) falls back to
// CARTO. Either library loads only when a map is first on screen, and the
// map takes no touches, so a swipe over it still changes the design.
const GL_MAP = { host: null, eng: null, kind: null, cfg: undefined, cfgAsked: false, gFailed: false,
  loading: {}, routeV: null, routeAsk: null, route: null, zoomKey: null };
// The backup map's tiles. CARTO's dark ones need a key since 2026 (without,
// every tile reads "API KEY REQUIRED"); with none set on the server it is
// OpenStreetMap's standard map, darkened on the page (.gl-osm-dark).
function glMapTiles() {
  const k = GL_MAP.cfg && GL_MAP.cfg.carto_key;
  return k
    ? { url: "https://basemaps.cartocdn.com/rastertiles/dark_all/{z}/{x}/{y}{r}.png?key=" + encodeURIComponent(k),
        opts: { maxZoom: 20, maxNativeZoom: 20 }, credit: "© OpenStreetMap contributors © CARTO", dark: false }
    : { url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        opts: { maxZoom: 20, maxNativeZoom: 19 }, credit: "© OpenStreetMap contributors", dark: true };
}
function glNavName(name) {
  // The car sends the full address; the first part is the place.
  return name ? String(name).split(",")[0].trim().slice(0, 40) : "";
}
function glClockIn(min) {
  const t = new Date(Date.now() + (+min || 0) * 60000);
  return String(t.getHours()).padStart(2, "0") + ":" + String(t.getMinutes()).padStart(2, "0");
}
const glMapRedraw = () => { if (lastData && glanceTab === "live" && glanceVisible()) renderGlance(lastData); };
function glMapScript(id, src, css) {
  if (GL_MAP.loading[id]) return;
  GL_MAP.loading[id] = true;
  if (css) {
    const l = document.createElement("link");
    l.rel = "stylesheet"; l.href = css;
    document.head.appendChild(l);
  }
  const js = document.createElement("script");
  js.src = src; js.async = true;
  js.onload = glMapRedraw;
  js.onerror = () => {
    GL_MAP.loading[id] = false;
    js.remove();
    // Not downloaded (no signal for a moment) is not a refused key: try
    // again in 15 s, three times, before the backup map for this visit.
    if (id === "google") {
      GL_MAP.gTries = (GL_MAP.gTries || 0) + 1;
      if (GL_MAP.gTries >= 3) glMapGoogleFailed("Google map would not download");
      else setTimeout(glMapRedraw, 15000);
    } else setTimeout(glMapRedraw, 15000);
  };
  document.head.appendChild(js);
}
// The route ahead of the car only: the stretch already driven drops off, as
// in the car. The car is placed on the nearest segment of the route; the
// line then starts there. Searched forward from the last spot (a route only
// shrinks), over the whole route the first time. Off the route by more than
// 80 m (a missed turn, before the car sends the new route) nothing more is
// cut. Redrawn about once a second, not on every frame.
const ROUTE_SHORT_CHARS = 64;
const GL_EASE_MS = 350;   // how quickly the map takes up a new reading (see glMapUpdate)
function glRouteTrim(eng, pos) {
  const r = GL_MAP.route, pts = r && r.points;
  if (!pts || pts.length < 2 || GL_MAP.routeGone) return;
  const now = Date.now();
  if (now - (GL_MAP.trimAt || 0) < 1000) return;
  GL_MAP.trimAt = now;
  const k = Math.cos(pos[0] * Math.PI / 180) * 111320, M = 110540;
  // Nearest segment in [from, to); with `first`, the closest point of the
  // first stretch that comes within 40 m (a route that loops back near its
  // start is cut at the start, not on the way back).
  const near = (from, to, first) => {
    let best = Infinity, bi = -1, bt = 0;
    for (let i = from; i < to; i++) {
      const ax = (pts[i][1] - pos[1]) * k, ay = (pts[i][0] - pos[0]) * M;
      const dx = (pts[i + 1][1] - pts[i][1]) * k, dy = (pts[i + 1][0] - pts[i][0]) * M;
      const L2 = dx * dx + dy * dy;
      const t = L2 ? Math.min(1, Math.max(0, -(ax * dx + ay * dy) / L2)) : 0;
      const ex = ax + t * dx, ey = ay + t * dy, d = ex * ex + ey * ey;
      if (d < best) { best = d; bi = i; bt = t; }
      else if (first && best < 40 * 40) break;   // past the closest point near the car
    }
    return { best, bi, bt };
  };
  const end = pts.length - 1;
  let f;
  if (GL_MAP.cut == null) f = near(0, end, true);
  else {
    // The next stretch first; if the car is not there (the phone slept
    // while the car drove on), the rest of the route.
    const from = Math.max(0, GL_MAP.cut - 2);
    f = near(from, Math.min(end, GL_MAP.cut + 80), false);
    if (f.bi < 0 || f.best > 80 * 80) f = near(from, end, true);
  }
  const { best, bi, bt } = f;
  // Past the line's far end and off it (into the car park, say): the stub
  // left between the last cut and the end is taken off with the rest.
  if (bi === end - 1 && bt >= 1 && best > GL_ROUTE_END_M * GL_ROUTE_END_M) {
    eng.setRoute(null); GL_MAP.routeGone = "end";
    return;
  }
  if (bi < 0 || best > 80 * 80) return;
  GL_MAP.cut = bi;
  const a = pts[bi], b = pts[bi + 1];
  const at = [a[0] + (b[0] - a[0]) * bt, a[1] + (b[1] - a[1]) * bt];
  eng.setRoute([at, ...pts.slice(bi + 1)]);
}

// The car's arrow sits on the navigation line while the car is on the route:
// its place is moved to the nearest point of the line when that is within
// GL_SNAP_M. The car's own fix is often a lane or two off the line's centre
// (8 m at a wide junction, 13 Nov 2026), and between fixes its place is
// carried straight on, which leaves a bend. Further off than that (a side
// road, a missed turn) the arrow shows where the car really is. The map
// only: nothing recorded about the drive uses this.
const GL_SNAP_M = 15;
// How far past the route's last point the car is before its line is taken off.
const GL_ROUTE_END_M = 25;
function glRouteSnap(pos) {
  const r = GL_MAP.route, pts = r && r.points;
  if (!pts || pts.length < 2 || GL_MAP.cut == null || GL_MAP.routeGone) return pos;
  const k = Math.cos(pos[0] * Math.PI / 180) * 111320, M = 110540;
  const from = Math.max(0, GL_MAP.cut - 2), to = Math.min(pts.length - 1, GL_MAP.cut + 30);
  let best = GL_SNAP_M * GL_SNAP_M, at = null;
  for (let i = from; i < to; i++) {
    const ax = (pts[i][1] - pos[1]) * k, ay = (pts[i][0] - pos[0]) * M;
    const dx = (pts[i + 1][1] - pts[i][1]) * k, dy = (pts[i + 1][0] - pts[i][0]) * M;
    const L2 = dx * dx + dy * dy;
    const t = L2 ? Math.min(1, Math.max(0, -(ax * dx + ay * dy) / L2)) : 0;
    const ex = ax + t * dx, ey = ay + t * dy, d = ex * ex + ey * ey;
    if (d <= best) { best = d; at = [pts[i][0] + (pts[i + 1][0] - pts[i][0]) * t, pts[i][1] + (pts[i + 1][1] - pts[i][1]) * t]; }
  }
  return at || pos;
}

function glMapGoogleFailed(why) {
  // A refused key (Google calls gm_authFailure) or no script: the backup map
  // instead, for the rest of this visit, saying why on its credit line.
  if (GL_MAP.gFailed) return;
  GL_MAP.why = typeof why === "string" ? why : "Google refused the key";
  GL_MAP.gFailed = true;
  if (GL_MAP.kind === "google") {
    if (GL_MAP.host) GL_MAP.host.remove();
    GL_MAP.host = null; GL_MAP.eng = null; GL_MAP.kind = null; GL_MAP.zoomKey = null; GL_MAP.routeV = null; GL_ZOOM.cur = null;
  }
  glMapRedraw();
}
window.gm_authFailure = glMapGoogleFailed;
// Map: Google (live traffic, Google's map) or Saver (OpenStreetMap, darkened,
// no traffic): a battery choice made on the Live page, kept on the phone.
// 23 Nov: 36 min of Live on a map that drew almost nothing cost 2%
// (about 3.3%/h) against about 5-6%/h with Google's.
// Google unless Saver is chosen (the default again since 3 Dec; Saver was
// the default from 24 Nov). A new key, so a phone left on Saver by the old
// default, or a test tap, starts on Google once; the chip still switches.
function glMapSaver() { return glPref("glMapEng", "google") === "saver"; }
function glMapEngineSet(saver) {
  glSave("glMapEng", saver ? "saver" : "google");
  if (GL_MAP.host) GL_MAP.host.remove();
  GL_MAP.host = null; GL_MAP.eng = null; GL_MAP.kind = null; GL_MAP.zoomKey = null; GL_MAP.routeV = null; GL_ZOOM.cur = null;
  glMapRedraw();
  if (lastData) renderGlance(lastData);
}
// Off Google only because its script would not download (no signal): back
// online, try Google again rather than keep the backup for the visit.
window.addEventListener("online", () => {
  if (!GL_MAP.gFailed || GL_MAP.why !== "Google map would not download") return;
  GL_MAP.gFailed = false; GL_MAP.gTries = 0; GL_MAP.why = null; GL_MAP.loading.google = false;
  if (GL_MAP.kind === "leaflet") {
    if (GL_MAP.host) GL_MAP.host.remove();
    GL_MAP.host = null; GL_MAP.eng = null; GL_MAP.kind = null; GL_MAP.zoomKey = null; GL_MAP.routeV = null; GL_ZOOM.cur = null;
  }
  glMapRedraw();
});
// Which engine, once the server has said whether it has a Google key; null
// while that question or the library is still on its way.
function glMapReady() {
  // The static demo has no server to ask: CARTO, from its own folder.
  if (GL_MAP.cfg === undefined && STATIC_MODE) GL_MAP.cfg = {};
  if (GL_MAP.cfg === undefined) {
    if (!GL_MAP.cfgAsked) {
      GL_MAP.cfgAsked = true;
      // A failed ask (no signal as the app opened, 23 Nov) is not "no Google
      // key": that read as one kept the backup map for the whole visit. Ask
      // again in 10 s instead.
      fetch("/api/map-config", { credentials: "same-origin" })
        .then((r) => { if (!r.ok) throw new Error(String(r.status)); return r.json(); })
        .then((c) => { GL_MAP.cfg = c || {}; glMapRedraw(); })
        .catch(() => { setTimeout(() => { GL_MAP.cfgAsked = false; glMapRedraw(); }, 10000); });
    }
    return null;
  }
  if (GL_MAP.cfg.google_key && !GL_MAP.gFailed && !glMapSaver()) {
    const vec = !!GL_MAP.cfg.map_id;
    // The marker library (asked for with a Map ID) is used for the destination
    // pin when it loaded; the map does not wait for it.
    if (window.google && window.google.maps && window.google.maps.Map) return "google";
    // With a Map ID the map is Google's vector map, which can turn to face
    // the way the car is heading; its markers come from the marker library.
    glMapScript("google", "https://maps.googleapis.com/maps/api/js?v=weekly&key="
      + encodeURIComponent(GL_MAP.cfg.google_key) + "&language=en&region=MY" + (vec ? "&libraries=marker" : ""));
    return null;
  }
  if (window.L && window.L.map) return "leaflet";
  const vend = STATIC_MODE ? "vendor/" : "/static/vendor/";
  glMapScript("leaflet", vend + "leaflet.js", vend + "leaflet.css");
  return null;
}
// Google's dark "night" style, quieter: the car's map at night.
const GL_GMAP_NIGHT = [
  { elementType: "geometry", stylers: [{ color: "#1b2129" }] },
  { elementType: "labels.text.fill", stylers: [{ color: "#9aa7b8" }] },
  { elementType: "labels.text.stroke", stylers: [{ color: "#11161c" }] },
  { featureType: "administrative.locality", elementType: "labels.text.fill", stylers: [{ color: "#c4ced9" }] },
  { featureType: "poi", elementType: "labels.text.fill", stylers: [{ color: "#7d8a99" }] },
  { featureType: "poi.park", elementType: "geometry", stylers: [{ color: "#17271f" }] },
  { featureType: "poi.park", elementType: "labels.text.fill", stylers: [{ color: "#5f8a6d" }] },
  { featureType: "road", elementType: "geometry", stylers: [{ color: "#323c48" }] },
  { featureType: "road", elementType: "geometry.stroke", stylers: [{ color: "#1d242c" }] },
  { featureType: "road", elementType: "labels.text.fill", stylers: [{ color: "#a9b6c6" }] },
  { featureType: "road.highway", elementType: "geometry", stylers: [{ color: "#4a5768" }] },
  { featureType: "road.highway", elementType: "geometry.stroke", stylers: [{ color: "#232b35" }] },
  { featureType: "road.highway", elementType: "labels.text.fill", stylers: [{ color: "#d3dce6" }] },
  { featureType: "transit", elementType: "geometry", stylers: [{ color: "#252d37" }] },
  { featureType: "transit.station", elementType: "labels.text.fill", stylers: [{ color: "#8f9cad" }] },
  { featureType: "water", elementType: "geometry", stylers: [{ color: "#0d1b2a" }] },
  { featureType: "water", elementType: "labels.text.fill", stylers: [{ color: "#4e6a86" }] },
];
const GL_CAR_ARROW = "M0,-11 L8,9 L0,4 L-8,9 Z";
// The car's arrow and the destination pin as page elements, for the vector
// map's markers (which stay upright on screen while the map turns).
const GL_CAR_LOW = 0.78;   // how far down the turning map the car sits
const GL_CAR_SVG = '<svg viewBox="0 0 34 34" aria-hidden="true"><circle cx="17" cy="17" r="15"/><path d="M17 6 25 26 17 21 9 26Z"/></svg>';
// A trial (12 Nov 2026) to cut the phone's map drawing: on a sharp screen
// (3 pixels to the point on an iPhone) the vector map is drawn in a box 1/K
// the size and magnified K times to fill its place, so the phone paints
// 1/K² of the pixels (44% at 1.5) on every frame. The view is zoomed out by
// log2(K) to show the same ground, so the motion and the car's place are
// unchanged; roads and names come out a little larger and softer. Set to 1
// to draw at full sharpness again.
// 1.25 (64% of the pixels): 1.5 saved more, but the Google logo, drawn 1.5
// times its size, ran into the terms strip on the small side maps.
// Then 1.15 (76%): at 1.25 the logo still touched the strip.
const GL_GMAP_SOFT = 1.15;
// How dark the layer over the bright map is (0 = off).
const GL_MAP_SHADE = 0.25;
// The route's blue, a step lighter than before so it comes through the shade
// as it looked without it (#3b8bff).
const GL_ROUTE_BRIGHT = "#5ea3ff";
// The least a drive must have covered before its own Wh/km sets the range shown.
const GL_RANGE_MIN_KM = 2;
const GL_RANGE_MIN_WH = 60;   // under this is a descent, not a rate to go on at (1300 km at 26 Wh/km)
function glMapGoogle(host) {
  const g = window.google.maps;
  const mapId = GL_MAP.cfg && GL_MAP.cfg.map_id;
  const vec = !!mapId;
  const adv = !!(g.marker && g.marker.AdvancedMarkerElement);
  // Vector (Map ID): Google's own dark scheme, and the map turns with the car,
  // the road ahead up, as the car's screen does. Raster (no Map ID): a dark
  // style of our own, north up.
  // On the turning map the car is drawn by the page, not by Google, low in
  // the map (GL_CAR_LOW of the way down) with the road ahead above it: the
  // view is centred that far ahead of the car, along its heading.
  let mapDiv = host, fixCar = null;
  if (vec) {
    mapDiv = document.createElement("div");
    mapDiv.className = "gl-map-inner";
    fixCar = document.createElement("div");
    fixCar.className = "gl-map-car gl-map-carfix";
    fixCar.innerHTML = GL_CAR_SVG;
    // A darker map (14 Nov 2026, for battery: an iPhone screen draws less on
    // darker pixels): a still, see-through black layer between the map and
    // the car's arrow, so the arrow and the boxes over the map stay bright.
    // A plain layer, not a filter on the map, which the phone would redo on
    // every frame. Off while dimmed, where the map has its own darkening.
    const shade = document.createElement("div");
    shade.className = "gl-map-shade";
    shade.style.setProperty("--shade", GL_MAP_SHADE);
    host.append(mapDiv, shade, fixCar);
  }
  const K = vec && GL_GMAP_SOFT > 1 && (window.devicePixelRatio || 1) >= 2 ? GL_GMAP_SOFT : 1;
  const DZ = Math.log2(K);
  if (K > 1) {
    Object.assign(mapDiv.style, { inset: "auto", left: "0", top: "0", width: (100 / K) + "%", height: (100 / K) + "%",
      transform: `scale(${K})`, transformOrigin: "0 0" });
  }
  const map = new g.Map(mapDiv, Object.assign({ center: { lat: 3.14, lng: 101.69 }, zoom: 3, disableDefaultUI: true,
    gestureHandling: "none", keyboardShortcuts: false, clickableIcons: false, backgroundColor: "#11161c" },
    vec ? { mapId, colorScheme: "DARK", renderingType: "VECTOR", headingInteractionEnabled: false, tiltInteractionEnabled: false }
      : { styles: GL_GMAP_NIGHT }));
  // Live traffic on every road: green, orange, red.
  new g.TrafficLayer().setMap(map);
  let car = null, dest = null, casing = null, line = null, lineDim = null, lastHd;
  let heading = 0, tilt = 0;
  const ll = (p) => ({ lat: p[0], lng: p[1] });
  // z here and below is the zoom the app asks for; the map itself is DZ less.
  const ahead = (p, z) => {
    const mPerPx = 156543.03 * Math.cos(p[0] * Math.PI / 180) / Math.pow(2, z - DZ);
    // The map's own height: its place's height over K, unrounded (the box's
    // whole-pixel height put the car a fraction of a point off at K 1.15).
    const hPx = K > 1 && host.clientHeight ? host.clientHeight / K : (mapDiv.clientHeight || host.clientHeight);
    const m = hPx * (GL_CAR_LOW - 0.5) * mPerPx, rad = heading * Math.PI / 180;
    return [p[0] + (m * Math.cos(rad)) / 111320, p[1] + (m * Math.sin(rad)) / (111320 * Math.cos(p[0] * Math.PI / 180))];
  };
  return {
    setRoute(pts) {
      if (!pts || !pts.length) {
        if (line) { line.setMap(null); casing.setMap(null); line = casing = null; }
        return;
      }
      // Solid blue with a dark edge, over the traffic, as the car draws it.
      if (!line) {
        casing = new g.Polyline({ map, clickable: false, strokeColor: "#0a1a33", strokeOpacity: 0.9, strokeWeight: 10 / K, zIndex: 1 });
        line = new g.Polyline({ map, clickable: false, strokeColor: GL_ROUTE_BRIGHT, strokeOpacity: 1, strokeWeight: 6 / K, zIndex: 2 });
      }
      const path = pts.map(ll);
      casing.setPath(path); line.setPath(path);
      lineDim = null;
    },
    // Dimmed, the map fades and the route brightens and thickens, so it still
    // stands out. The dimming filter covers the route too (Google draws it in
    // the map), so its colour is set paler to come out brighter.
    setDim(dim) {
      if (!line || lineDim === dim) return;
      lineDim = dim;
      line.setOptions(dim ? { strokeColor: "#1fd6ff", strokeWeight: 7 / K } : { strokeColor: GL_ROUTE_BRIGHT, strokeWeight: 6 / K });
      casing.setOptions({ strokeWeight: (dim ? 11 : 10) / K });
    },
    setDest(p) {
      if (!p) { if (dest) { if (dest.setMap) dest.setMap(null); else dest.map = null; dest = null; } return; }
      if (!dest) {
        if (vec && adv) {
          const el = document.createElement("div");
          el.className = "gl-map-dest"; el.innerHTML = "<b></b>";
          el.style.transform = K > 1 ? `translateY(50%) scale(${1 / K})` : "translateY(50%)";
          dest = new g.marker.AdvancedMarkerElement({ map, content: el, zIndex: 900 });
        } else {
          dest = new g.Marker({ map, clickable: false, zIndex: 900, icon: { path: g.SymbolPath.CIRCLE, scale: 8,
            fillColor: "#ff3b6b", fillOpacity: 1, strokeColor: "#ffffff", strokeWeight: 2 } });
        }
      }
      if (vec && adv) dest.position = ll(p); else dest.setPosition(ll(p));
    },
    setCar(p, hd) {
      if (hd != null) heading = hd;
      if (vec) {
        // The map turns with the car, so the arrow points straight up; with
        // no heading yet it is a dot.
        const svg = fixCar.querySelector("svg");
        svg.style.transform = "";
        svg.classList.toggle("nohd", hd == null);
        return;
      }
      if (!car) car = new g.Marker({ map, clickable: false, zIndex: 1000 });
      car.setPosition(ll(p));
      const key = hd == null ? null : Math.round(hd);
      if (key !== lastHd || !car.getIcon()) {
        lastHd = key;
        car.setIcon(hd == null
          ? { path: g.SymbolPath.CIRCLE, scale: 8, fillColor: "#22d3ee", fillOpacity: 1, strokeColor: "#e8fbff", strokeWeight: 2 }
          : { path: GL_CAR_ARROW, scale: 1.4, rotation: hd, fillColor: "#e8fbff", fillOpacity: 1,
            strokeColor: "#22d3ee", strokeWeight: 2, anchor: new g.Point(0, 0) });
      }
    },
    jump(p, z, mode) {
      if (vec) {
        // Flat, so the car's place on screen is exact.
        tilt = 0;
        map.moveCamera({ center: ll(ahead(p, z)), zoom: z - DZ, heading, tilt });
      } else { map.setZoom(z); map.setCenter(ll(p)); }
    },
    // A zoom step on the way to a new zoom (GL_ZOOM): fractional on the
    // vector map, so it glides; the older raster map takes whole levels.
    zoomTo(p, z) {
      if (vec) map.moveCamera({ center: ll(ahead(p, z)), zoom: z - DZ, heading, tilt });
      else if (Math.round(z) !== map.getZoom()) { map.setZoom(Math.round(z)); map.setCenter(ll(p)); }
    },
    // A frame (many a second): an instant move, the frames make the motion.
    // A redraw (once a second, car slow or stopped): a short pan.
    follow(p, frame) {
      if (vec) map.moveCamera({ center: ll(ahead(p, (map.getZoom() || 16 - DZ) + DZ)), heading, tilt });
      else if (frame || document.body.classList.contains("gl-dim")) map.setCenter(ll(p));
      else map.panTo(ll(p));
    },
    resize() {},
  };
}
function glMapLeaflet(host) {
  const L = window.L;
  // CARTO's tiles are flat pictures, so the map turns as a whole: a square
  // big enough to cover the view at any angle, centred on the car's place on
  // screen (GL_CAR_LOW of the way down) and rotated against the car's heading,
  // so the road ahead is up as on Google's map. The car is drawn by the page
  // at that place; the credit line sits outside the turning square.
  const inner = document.createElement("div");
  inner.className = "gl-map-inner gl-map-rot";
  const fixCar = document.createElement("div");
  fixCar.className = "gl-map-car gl-map-carfix";
  fixCar.innerHTML = GL_CAR_SVG;
  const credit = document.createElement("div");
  const tiles = glMapTiles();
  credit.className = "gl-map-credit";
  // On the backup map with a Google key set: why, so it can be told apart
  // from a key problem (fix that in Google Cloud) or a passing signal gap.
  const why = glMapSaver() ? "" : GL_MAP.cfg && GL_MAP.cfg.google_key ? (GL_MAP.why || "") : "no Google key on the server";
  credit.textContent = tiles.credit + (glMapSaver() ? " · Saver map" : why ? ` · backup map: ${why}` : "");
  host.classList.toggle("gl-osm-dark", tiles.dark);
  host.append(inner, fixCar, credit);
  const map = L.map(inner, { zoomControl: false, dragging: false, touchZoom: false, scrollWheelZoom: false,
    doubleClickZoom: false, boxZoom: false, keyboard: false, tap: false, fadeAnimation: false, zoomSnap: 0,
    attributionControl: false });
  // {r} asks CARTO for its sharp @2x tiles on a high-density screen, at the
  // normal label size (detectRetina would also step the zoom up a level,
  // shrinking every street name to half size).
  L.tileLayer(tiles.url, { ...tiles.opts, detectRetina: false }).addTo(map);
  map.setView([0, 0], 2);
  let dest = null, line = null, lineDim = null, rot = 0, sizeKey = "";
  const layout = () => {
    const w = host.clientWidth, h = host.clientHeight;
    if (!w || !h) return;
    const cx = w / 2, cy = h * GL_CAR_LOW;
    const r = Math.ceil(Math.hypot(Math.max(cx, w - cx), Math.max(cy, h - cy))) + 4;
    const key = `${w}x${h}`;
    if (key === sizeKey) return;
    sizeKey = key;
    Object.assign(inner.style, { width: 2 * r + "px", height: 2 * r + "px", left: (cx - r) + "px", top: (cy - r) + "px" });
    map.invalidateSize(false);
  };
  layout();
  return {
    setRoute(pts) {
      if (!pts || !pts.length) { if (line) { line.forEach((l) => l.remove()); line = null; } return; }
      if (!line) {
        line = [L.polyline([], { color: "#0a1a33", weight: 10, opacity: 0.9, interactive: false }).addTo(map),
          L.polyline([], { color: "#3b8bff", weight: 6, opacity: 1, interactive: false }).addTo(map)];
      }
      line.forEach((l) => l.setLatLngs(pts));
      lineDim = null;
    },
    // Dimmed, the tiles fade and the route brightens a little.
    setDim(dim) {
      if (!line || lineDim === dim) return;
      lineDim = dim;
      line[1].setStyle(dim ? { color: "#559fff", weight: 6 } : { color: "#3b8bff", weight: 6 });
      line[0].setStyle({ weight: 10 });
    },
    setDest(p) {
      if (!p) { if (dest) { dest.remove(); dest = null; } return; }
      if (!dest) dest = L.marker(p, { interactive: false, keyboard: false,
        icon: L.divIcon({ className: "gl-map-dest", iconSize: [18, 18], iconAnchor: [9, 9], html: "<b></b>" }) }).addTo(map);
      else dest.setLatLng(p);
    },
    setCar(p, hd) {
      if (hd == null) return;
      // Turn the short way round (350 to 10 degrees is 20, not 340).
      let d = ((-hd - rot) % 360 + 540) % 360 - 180;
      rot += d;
      inner.style.transform = `rotate(${rot.toFixed(1)}deg)`;
    },
    jump(p, z) { layout(); map.setView(p, z, { animate: false }); },
    // Animated: a zoom without it makes Leaflet drop every tile and fetch the
    // new level, a blank map for a moment (about 9 frames each step, the map
    // flickering on + and - and on the speed zoom, 24 Nov). Animated, the old
    // tiles stay, scaled, until the new ones are in.
    zoomTo(p, z) { map.setView(p, z, { animate: true }); },
    // A frame (many a second): an instant move, the frames make the motion.
    // A redraw (once a second, car slow or stopped): a short glide if bright.
    follow(p, frame) {
      if (map._animatingZoom) return;   // the zoom carries the view; a move now would cut it short
      const dx = map.latLngToContainerPoint(p).distanceTo(map.getSize().divideBy(2));
      const glide = !frame && dx < 400 && !document.body.classList.contains("gl-dim");
      if (dx > 0.5) map.panTo(p, { animate: glide, duration: 0.2, easeLinearity: 1, noMoveStart: true });
    },
    resize() { layout(); },
  };
}
// A small note on the map while a destination is set but no route line can
// be drawn, so the reason shows without opening anything.
function glMapRouteNote(text) {
  const host = GL_MAP.host;
  if (!host) { GL_MAP.note = text; return; }
  let el = host.querySelector(".gl-map-note");
  if (text === GL_MAP.note && !!el === !!text) return;   // unchanged: no DOM write (called every frame)
  GL_MAP.note = text;
  if (!text) { if (el) el.remove(); return; }
  if (!el) { el = document.createElement("div"); el.className = "gl-map-note"; host.append(el); }
  el.textContent = text;
}
function glMapMount(root) {
  const slot = root && root.querySelector(".gl-map-slot:not(.gl-numsv)");
  if (!slot) return;
  const kind = glMapReady();
  if (!kind) return;
  if (!GL_MAP.eng || GL_MAP.kind !== kind) {
    if (GL_MAP.host) GL_MAP.host.remove();
    const host = document.createElement("div");
    host.className = "gl-map-host gl-map-" + kind;
    slot.prepend(host);
    GL_MAP.host = host; GL_MAP.kind = kind; GL_MAP.zoomKey = null; GL_MAP.routeV = null; GL_MAP.routeAsk = null; GL_ZOOM.cur = null;
    GL_MAP.eng = kind === "google" ? glMapGoogle(host) : glMapLeaflet(host);
    if (GL_MAP.route && !GL_MAP.routeGone) { GL_MAP.eng.setRoute(GL_MAP.route.points); GL_MAP.trimAt = 0; }
  } else if (GL_MAP.host.parentElement !== slot) {
    slot.prepend(GL_MAP.host);
  }
  GL_MAP.eng.resize();
  glMapUpdate(slot.dataset.map || "full");
}
function glMapUpdate(mode, frame = false) {
  const eng = GL_MAP.eng, D = glLiveState.data;
  if (!eng || !D) return;
  const nw = D.now || {}, nav = D.nav;
  // The route: fetched again only when the car's route changes.
  const rv = nav && nav.route_v;
  if (rv !== GL_MAP.routeV && GL_MAP.routeAsk !== rv && Date.now() >= (GL_MAP.routeRetryAt || 0)) {
    GL_MAP.routeAsk = rv;
    if (!rv) {
      eng.setRoute(null);
      GL_MAP.routeV = null; GL_MAP.route = null; GL_MAP.routeDest = ""; GL_MAP.routeGone = "";
    } else {
      fetch("/api/live/route?" + new URLSearchParams(D.vin ? { vin: D.vin } : {}), { credentials: "same-origin" })
        .then((r) => (r.ok ? r.json() : null)).then((r) => {
          // An error answer: ask again in 5 s (else not until the route changed).
          if (!r) { GL_MAP.routeAsk = null; GL_MAP.routeRetryAt = Date.now() + 5000; return; }
          if (r.v !== GL_MAP.routeAsk || !GL_MAP.eng) return;
          const had = GL_MAP.route && GL_MAP.route.points && GL_MAP.route.points.length;
          const dest = nav && nav.dest_lat != null ? nav.dest_lat.toFixed(4) + "," + nav.dest_lon.toFixed(4) : "";
          // The car's traffic along its route, without the route: the line
          // drawn stands, whatever the destination reads as.
          const trafficOnly = /^traffic only/.test(r.format || "");
          if (!(r.points && r.points.length) && had && (trafficOnly || (dest && dest === GL_MAP.routeDest))
            && !/km from the car/.test(r.format || "")) {
            // An update the app cannot read, mid-route: keep the last good
            // route (still trimmed behind the car) rather than a blank map.
            GL_MAP.routeV = r.v;
            return;
          }
          GL_MAP.routeV = r.v; GL_MAP.route = r; GL_MAP.cut = null; GL_MAP.trimAt = 0;
          GL_MAP.routeGone = "";
          GL_MAP.routeDest = dest;
          GL_MAP.eng.setRoute(r.points || []);
          // A very short RouteLine (a point or two, as near the destination)
          // is nothing to draw, not a fault: no note for it.
          glMapRouteNote(r.points && r.points.length ? ""
            : /km from the car/.test(r.format || "") ? "Route doesn't pass the car"
            : /^traffic only/.test(r.format || "") || (r.raw_chars || 0) <= ROUTE_SHORT_CHARS ? ""
            : `Route unreadable (${r.raw_chars || 0} chars)`);
        }).catch(() => { GL_MAP.routeAsk = null; GL_MAP.routeRetryAt = Date.now() + 5000; });
    }
  }
  // Arrived: the car stops giving a distance and a time to go but keeps its
  // route for a while, and the last stretch of line stayed on the map after
  // the car had turned off it into the car park (13 Nov 2026). With neither
  // figure the line is taken off; it comes back if the car gives them again.
  const navOver = !!nav && nav.km == null && nav.minutes == null;
  if (navOver && GL_MAP.route && !GL_MAP.routeGone) { eng.setRoute(null); GL_MAP.routeGone = "over"; }
  else if (!navOver && GL_MAP.routeGone === "over" && GL_MAP.route) {
    GL_MAP.routeGone = ""; GL_MAP.cut = null; GL_MAP.trimAt = 0;
    eng.setRoute(GL_MAP.route.points || []);
  }
  const destKey = nav && nav.dest_lat != null ? nav.dest_lat + "," + nav.dest_lon : "";
  if (destKey !== GL_MAP.destKey || eng !== GL_MAP.destEng) {
    GL_MAP.destKey = destKey; GL_MAP.destEng = eng;
    eng.setDest(destKey ? [nav.dest_lat, nav.dest_lon] : null);
  }
  if (eng.setDim) eng.setDim(document.body.classList.contains("gl-dim"));
  // Navigating with no route line to draw: say why, on the map.
  if (!nav) glMapRouteNote("");
  else if (!rv) glMapRouteNote("No route from the car yet");
  // No position yet: no arrow (it would claim a place the car is not), and
  // the view on the destination if there is one.
  if (GL_MAP.host) GL_MAP.host.classList.toggle("gl-map-nocar", nw.lat == null);
  if (nw.lat == null) {
    if (nav && nav.dest_lat != null && GL_MAP.zoomKey !== "dest") { eng.jump([nav.dest_lat, nav.dest_lon], 13); GL_MAP.zoomKey = "dest"; }
    else if (!nav && GL_MAP.zoomKey !== "last") {
      // Not the whole region at its starting zoom: where this phone last saw
      // the car (no arrow, and the wait note stays, until the car says).
      let lp = null;
      try { lp = JSON.parse(localStorage.getItem("glLastPos") || "null"); } catch (_) { /* none */ }
      if (Array.isArray(lp) && Number.isFinite(lp[0]) && Number.isFinite(lp[1])) { eng.jump(lp, 15); GL_MAP.zoomKey = "last"; }
    }
    return;
  }
  // Remembered (now and then, not every frame) for the case above.
  if (!GL_MAP.posSavedAt || Date.now() - GL_MAP.posSavedAt > 30000) {
    GL_MAP.posSavedAt = Date.now();
    try { localStorage.setItem("glLastPos", JSON.stringify([+(+nw.lat).toFixed(5), +(+nw.lon).toFixed(5)])); } catch (_) { /* private mode */ }
  }
  // The car: an arrow pointing the way it is heading. Between the car's
  // fixes (one a second) it moves on at the car's speed along its heading,
  // for at most 1.5 s, so the map glides instead of stepping.
  let pos = [nw.lat, nw.lon];
  const fixAt = (glLiveState.recvAt || Date.now()) - (+nw.loc_age_sec || 0) * 1000;
  // Looked ahead by the smoothing's own lag (GL_EASE_MS), so the eased
  // position below sits where the car is now, not a moment behind.
  const ahead = Math.min(Math.max((Date.now() - fixAt + GL_EASE_MS) / 1000, 0), 1.8);
  if (nw.heading != null && +nw.speed_kmh > 3 && ahead > 0 && (+nw.loc_age_sec || 0) < 5) {
    const m = (+nw.speed_kmh / 3.6) * ahead, rad = nw.heading * Math.PI / 180;
    pos = [nw.lat + (m * Math.cos(rad)) / 111320,
      nw.lon + (m * Math.sin(rad)) / (111320 * Math.cos(nw.lat * Math.PI / 180))];
  }
  // On the navigation line while the car is on the route (before the
  // easing below, so coming onto and off the line is eased too).
  pos = glRouteSnap(pos);
  // The way the car points: the car's own figure, else the last one this
  // phone saw (a parked car still faces that way, even after the server has
  // restarted), else north. Always an arrow, never a bare dot.
  let hd = nw.heading != null ? +nw.heading : null;
  if (hd != null) {
    if (hd !== GL_MAP.lastHd) { GL_MAP.lastHd = hd; try { localStorage.setItem("glLastHeading", String(hd)); } catch (_) { /* private mode */ } }
  } else {
    if (GL_MAP.lastHd == null) { try { const v = parseFloat(localStorage.getItem("glLastHeading")); if (Number.isFinite(v)) GL_MAP.lastHd = v; } catch (_) { /* none */ } }
    hd = GL_MAP.lastHd != null ? GL_MAP.lastHd : 0;
  }
  // Eased, never snapped: each step moves the shown place and heading part
  // of the way to the new estimate, so a fresh reading that differs a little
  // from the guess (every second, more in a turn) blends in over about a
  // third of a second instead of jerking the map. A big jump (the phone
  // slept, a long gap) is taken at once.
  const tNow = performance.now(), prev = GL_MAP.disp;
  if (prev && tNow - prev.t < 3000) {
    const dLat = (pos[0] - prev.pos[0]) * 111320, dLon = (pos[1] - prev.pos[1]) * 111320 * Math.cos(pos[0] * Math.PI / 180);
    if (dLat * dLat + dLon * dLon < 200 * 200) {
      const k = 1 - Math.exp(-(tNow - prev.t) / GL_EASE_MS);
      pos = [prev.pos[0] + (pos[0] - prev.pos[0]) * k, prev.pos[1] + (pos[1] - prev.pos[1]) * k];
      const turn = ((hd - prev.hd + 540) % 360) - 180;        // the short way round
      hd = (prev.hd + turn * k + 360) % 360;
    }
  }
  GL_MAP.disp = { pos, hd, t: tNow };
  // A frame that would move the map less than can be seen is not drawn: the
  // map is only moved once the car's place has shifted GL_MAP_MOVE_PX on
  // screen or its heading GL_MAP_TURN_DEG since the last move. In slow
  // traffic most of the 30 frames a second fall under that (at 17 km/h the
  // map shifts about a sixth of a pixel a frame), and each one drawn costs
  // the phone a full repaint of the map. The once-a-second redraw always moves it.
  if (frame && GL_MAP.pushed && mode === GL_MAP.zoomKey && GL_ZOOM.cur != null) {
    const q = GL_MAP.pushed, cosLat = Math.cos(pos[0] * Math.PI / 180);
    const mPerPx = 156543.03 * cosLat / Math.pow(2, GL_ZOOM.cur);
    const dy = (pos[0] - q.pos[0]) * 111320, dx = (pos[1] - q.pos[1]) * 111320 * cosLat;
    const turn = Math.abs(((hd - q.hd + 540) % 360) - 180);
    if (dx * dx + dy * dy < (GL_MAP_MOVE_PX * mPerPx) ** 2 && turn < GL_MAP_TURN_DEG) return;
  }
  GL_MAP.pushed = { pos, hd };
  eng.setCar(pos, hd);
  glRouteTrim(eng, pos);
  // Follow the car, closer in town and further out on the highway; the zoom
  // changes only when the speed crosses a band, so it does not breathe, and
  // a step closer in the last kilometre to the destination. A change glides
  // there (GL_ZOOM); the driver's own zoom (pinch, double tap, the - and +
  // chips) sits on top until it lapses.
  const v = +nw.speed_kmh || 0;
  let z = v < 35 ? 17 : v < 70 ? 16 : v < 100 ? 15 : 14;
  if (nav && nav.km != null && +nav.km < 1) z = Math.min(18, z + 1);
  GL_ZOOM.auto = z;
  if (mode !== GL_MAP.zoomKey || GL_ZOOM.cur == null) {
    GL_MAP.zoomKey = mode;
    GL_ZOOM.cur = glZoomTarget();
    eng.jump(pos, GL_ZOOM.cur, mode);
  } else {
    eng.follow(pos, frame);
    glZoomGo();
  }
}
// The map's zoom: where it is (cur), where speed puts it (auto) and the
// driver's own steps on top (user), which lapse GL_ZOOM_USER_MS after the
// last touch. A change is eased over about a second by a short loop of its
// own, which stops once there; dimmed, it is taken at once.
const GL_ZOOM = { cur: null, auto: 16, user: 0, userAt: 0, raf: 0, last: 0 };
const GL_ZOOM_USER_MS = 10000, GL_ZOOM_MIN = 11, GL_ZOOM_MAX = 19;
function glZoomTarget() {
  if (GL_ZOOM.user && Date.now() - GL_ZOOM.userAt > GL_ZOOM_USER_MS) GL_ZOOM.user = 0;
  return Math.max(GL_ZOOM_MIN, Math.min(GL_ZOOM_MAX, GL_ZOOM.auto + GL_ZOOM.user));
}
function glZoomGo() {
  if (GL_ZOOM.raf || GL_ZOOM.cur == null) return;
  const tgt = glZoomTarget();
  if (Math.abs(tgt - GL_ZOOM.cur) < 0.005) return;
  const eng = GL_MAP.eng, disp = GL_MAP.disp;
  if (!eng || !eng.zoomTo || !disp) return;
  if (document.body.classList.contains("gl-dim") || document.hidden) { GL_ZOOM.cur = tgt; eng.zoomTo(disp.pos, tgt); return; }
  GL_ZOOM.last = performance.now();
  const step = (ts) => {
    const e = GL_MAP.eng, d = GL_MAP.disp, t = glZoomTarget();
    if (!e || !d || GL_ZOOM.cur == null) { GL_ZOOM.raf = 0; return; }
    const k = 1 - Math.exp(-(ts - GL_ZOOM.last) / 260);
    GL_ZOOM.last = ts;
    GL_ZOOM.cur += (t - GL_ZOOM.cur) * k;
    if (Math.abs(t - GL_ZOOM.cur) < 0.01) GL_ZOOM.cur = t;
    e.zoomTo(d.pos, GL_ZOOM.cur);
    GL_ZOOM.raf = GL_ZOOM.cur === t ? 0 : requestAnimationFrame(step);
  };
  GL_ZOOM.raf = requestAnimationFrame(step);
}
// The driver zooms: by whole steps (double tap, the chips) or by a pinch's
// scale; either way the map eases there and the auto zoom resumes later.
function glZoomBy(dz, now = false) {
  if (GL_ZOOM.cur == null) return;
  const base = GL_ZOOM.auto;
  GL_ZOOM.user = Math.max(GL_ZOOM_MIN - base, Math.min(GL_ZOOM_MAX - base, (GL_ZOOM.user || 0) + dz));
  GL_ZOOM.userAt = Date.now();
  if (now && GL_MAP.eng && GL_MAP.disp) { cancelAnimationFrame(GL_ZOOM.raf); GL_ZOOM.raf = 0; GL_ZOOM.cur = glZoomTarget(); GL_MAP.eng.zoomTo(GL_MAP.disp.pos, GL_ZOOM.cur); }
  else glZoomGo();
  clearTimeout(GL_ZOOM.back);
  GL_ZOOM.back = setTimeout(glZoomGo, GL_ZOOM_USER_MS + 50);
}
// Between the car's readings the map moves on by itself, frame by frame,
// while a map is on screen and the car is moving: each frame places the car
// where its speed and heading put it at that moment (eased, see
// glMapUpdate), so the view slides instead of stepping. Frames are capped:
// GL_MAP_FPS while the screen is bright, GL_MAP_FPS_DIM while dimmed (most
// of a drive), since each frame repaints the map. Nothing else is redrawn.
// Bright: 30 a second. 15 was tried (11 Nov 2026) to save battery and showed
// no saving on the phone, so the smoother rate is back.
const GL_MAP_FPS = 30, GL_MAP_FPS_DIM = 4;
// The least movement worth a repaint (see glMapUpdate): half a point on
// screen, or a quarter of a degree of turn (about a point at the map's edge).
// A trial, 12 Nov 2026: set both to 0 to draw every frame again.
const GL_MAP_MOVE_PX = 0.5, GL_MAP_TURN_DEG = 0.25;
let glMapFrameAt = 0;
function glMapFrame(ts) {
  requestAnimationFrame(glMapFrame);
  const D = glLiveState.data, nw = D && D.now;
  if (!GL_MAP.eng || !GL_MAP.host || !GL_MAP.host.isConnected || document.hidden
    || !nw || !(+nw.speed_kmh > 3)) return;
  const fps = document.body.classList.contains("gl-dim") ? GL_MAP_FPS_DIM : GL_MAP_FPS;
  if (ts - glMapFrameAt < 1000 / fps - 4) return;
  glMapFrameAt = ts;
  const slot = GL_MAP.host.parentElement;
  glMapUpdate((slot && slot.dataset.map) || "full", true);
}
requestAnimationFrame(glMapFrame);

// Shrink to fit: any figure or heading wider than the box it sits in gets a
// smaller font until it fits (down to 8 px), so no phone size clips a number or
// a word. Measured after every draw, so it follows the screen and the value.
// The page may have been drawn while hidden (upright), when nothing can be
// measured: fit again once the window has settled after a turn.
let glFitTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(glFitTimer);
  glFitTimer = setTimeout(() => {
    const el = document.getElementById("glance");
    if (el && glanceVisible()) glFit(el);
  }, 150);
});
const GL_FIT = ".gl-rt strong, .gl-rt span, .gl-trip-h, .gl-power-sub, .gl-mini > div, .gl-box-v, .gl-foot .gl-chip";
// Shrink each figure or label that overflows its box. All the measuring is
// done before any size is set, so the page lays out once per redraw instead
// of once per adjusted element: text width scales with font size, so one
// reading gives the size that fits. Run every second on the Live page.
// The bottom line stays one row: optional chips (temperature, climate, ETA)
// step aside from the end until the rest fits.
function glFootFit(root) {
  const f = (root || document).querySelector(".glance .gl-foot");
  if (!f) return;
  const opt = [...f.querySelectorAll(".gl-opt")];
  opt.forEach((e) => { e.style.display = ""; });
  for (let i = opt.length - 1; i >= 0 && f.scrollWidth > f.clientWidth + 1; i--) opt[i].style.display = "none";
}
function glFitRow(row) {
  const opts = [...row.querySelectorAll("[data-opt]")].sort((a, b) => +a.dataset.opt - +b.dataset.opt);
  const texts = [...row.querySelectorAll("span, strong, em, small, i")];
  opts.forEach((e) => { e.style.display = ""; });
  texts.forEach((e) => { e.style.fontSize = ""; });
  const cs = getComputedStyle(row);
  const room = () => row.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
  const need = () => {
    // Children laid out side by side: their widths plus the gaps between.
    const kids = [...row.children].filter((k) => getComputedStyle(k).display !== "none");
    if (!kids.length) return 0;
    const l = Math.min(...kids.map((k) => k.getBoundingClientRect().left));
    let w = 0;
    for (const k of kids) {
      const rg = document.createRange(); rg.selectNodeContents(k);
      w += rg.getBoundingClientRect().width;
    }
    const gap = parseFloat(cs.columnGap) || 0;
    return w + gap * (kids.length - 1) + 4;
  };
  for (const o of opts) {
    if (need() <= room()) break;
    o.style.display = "none";
  }
  const over = need() / room();
  if (over > 1) {
    for (const e of texts) {
      if (e.closest("[data-opt]") && e.closest("[data-opt]").style.display === "none") continue;
      const fs = parseFloat(getComputedStyle(e).fontSize);
      e.style.fontSize = Math.max(6, fs / over * 0.97).toFixed(1) + "px";
    }
  }
}

// Sizes that depend on a box's own height, set once per draw: the Cockpit's
// trip tiles (data-fit on the pager: short, small, tiny) and Mix's speed.
const GL_CUT = { sig: "", n: 0 };
function glFitSized(root) {
  // The Dial's power dial takes the speed dial's drawn size, whichever of its
  // box's height or width limits that (the gear column narrows it on a small
  // phone): the pair always match.
  const tsv = root.querySelector(".gl-twin-spd > svg"), tpw = root.querySelector(".gl-twin-pwr");
  // getBoundingClientRect, not clientHeight: some browsers (older Safari
  // among them) report 0 for an SVG's client size. The 2.7% translate moves
  // the box, not its size.
  const tq = tsv && tsv.getBoundingClientRect();
  if (tq && tpw && tq.height) {
    const d = Math.min(tq.height, tq.width * 224 / 218) * 0.943;
    const v = Math.max(40, Math.round(d)) + "px";
    if (tpw.style.getPropertyValue("--twd") !== v) tpw.style.setProperty("--twd", v);
  }
  // A side box's figures: the least needed give way until the rest fit.
  const box = root.querySelector(".gl-map-mini.gl-numsv");
  if (box) {
    // From the full set each time: after a resize to a taller screen, figures
    // dropped for the shorter one come back.
    const steps = ["cut2", "cut1", "cut0", "cuth", "cutf", "cutg", "cutx"];
    // The answer for this box, screen and set of figures is kept: a redraw
    // (once a second) applies it and checks it still fits, one measurement
    // in place of one per step. A change of screen or figures starts over.
    const sig = [box.dataset.mapflip, innerWidth, innerHeight, box.querySelectorAll("b").length, box.querySelectorAll("em").length].join("|");
    let done = false;
    if (GL_CUT.sig === sig) {
      box.classList.remove(...steps);
      box.classList.add(...steps.slice(0, GL_CUT.n));
      done = box.scrollHeight <= box.clientHeight + 1;
      if (!done) box.classList.remove(...steps);
    }
    if (!done) {
      // From the full set (a fit after a resize runs on markup already cut).
      box.classList.remove(...steps);
      let n = 0;
      for (const step of steps) {
        if (box.scrollHeight <= box.clientHeight + 1) break;
        box.classList.add(step); n++;
      }
      GL_CUT.sig = sig; GL_CUT.n = n;
    }
  }
  const hc = root.querySelector(".gl-hchips");
  if (hc) {
    const chips = [...hc.children];
    for (const c of chips) if (c.style.display) c.style.display = "";
    for (let k = chips.length - 1; k >= 0 && hc.scrollWidth > hc.clientWidth + 1; k--) chips[k].style.display = "none";
  }
  const vp = root.querySelector(".gl-vpages"), t = vp && vp.querySelector(".gl-vpage > .gl-rt");
  if (t && t.clientHeight) {
    const cs = getComputedStyle(t);
    const inner = t.clientHeight - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
    const fit = inner <= 32 ? "tiny" : inner <= 38 ? "small" : inner <= 48 ? "short" : "";
    if ((vp.dataset.fit || "") !== fit) { if (fit) vp.dataset.fit = fit; else delete vp.dataset.fit; }
  }
  const ms = root.querySelector(".gl-mix-speed"), mn = ms && ms.querySelector(".gl-spdn");
  if (mn && ms.clientHeight) {
    mn.style.fontSize = "";
    const cap = Math.max(10, (ms.clientHeight - 20) * 1.3);
    if (parseFloat(getComputedStyle(mn).fontSize) > cap) mn.style.fontSize = cap.toFixed(1) + "px";
  }
}
function glFit(root) {
  glFitSized(root);
  const els = [...root.querySelectorAll(GL_FIT)];
  for (const e of els) if (e.style.fontSize) e.style.fontSize = "";
  const fix = [];
  for (const e of els) {
    const sw = e.scrollWidth, cw = e.clientWidth;
    if (sw > cw + 1 && cw > 0) {
      const fs = parseFloat(getComputedStyle(e).fontSize);
      fix.push([e, Math.max(8, fs * cw / sw * 0.97)]);
    }
  }
  for (const [e, fs] of fix) e.style.fontSize = fs.toFixed(1) + "px";
  // A box title that does not fit takes its short form (Est. range: Range).
  for (const e of root.querySelectorAll("[data-short]")) {
    // Written only when it changes: every write here makes the browser lay
    // the whole page out again at the next measurement (once a second).
    const long = e.dataset.long || e.textContent;
    if (e.textContent !== long) e.textContent = long;
    const rg = document.createRange(); rg.selectNodeContents(e);
    if (rg.getBoundingClientRect().width > e.clientWidth - 0.5) { e.dataset.long = long; e.textContent = e.dataset.short; }
  }
  // A tile label that still runs past its tile: the tile's icon gives way.
  // Measured for every tile together, then written together (and once more
  // for the second step): a write between two measurements makes the browser
  // lay the whole page out again, and tile by tile that was two layouts a
  // tile, every second.
  const tiles = [];
  for (const t of root.querySelectorAll(".gl-rt")) {
    const ic = t.querySelector("i"), lab = t.querySelector("span");
    if (!ic || !lab) continue;
    if (ic.style.display) ic.style.display = "";
    if (lab.style.fontSize) lab.style.fontSize = "";
    const rg = document.createRange(); rg.selectNodeContents(lab);
    tiles.push({ t, ic, lab, rg });
  }
  for (const x of tiles) {
    const r = x.rg.getBoundingClientRect();
    x.edge = x.t.getBoundingClientRect().right - parseFloat(getComputedStyle(x.t).paddingRight || 0);
    x.past = r.right - x.edge; x.w0 = r.width;
    if (x.past > 0.5) x.fs0 = parseFloat(getComputedStyle(x.lab).fontSize);
  }
  // A label a little too wide shrinks (to 85% at most) and keeps its icon;
  // only a label still too wide then loses the icon.
  const again = [];
  for (const x of tiles) {
    if (!(x.past > 0.5)) continue;
    const fit = x.fs0 * (x.w0 - x.past) / x.w0 * 0.98;
    if (fit >= x.fs0 * 0.85) x.lab.style.fontSize = fit.toFixed(1) + "px";
    else x.ic.style.display = "none";
    again.push(x);
  }
  // Still past the edge with the icon gone: the label shrinks to fit.
  for (const x of again) {
    const r = x.rg.getBoundingClientRect();
    x.over = r.right - x.edge; x.w = r.width;
    if (x.over > 0.5) x.fs = parseFloat(getComputedStyle(x.lab).fontSize);
  }
  for (const x of again) {
    if (x.over > 0.5) x.lab.style.fontSize = Math.max(6.5, x.fs * (x.w - x.over) / x.w * 0.97).toFixed(1) + "px";
  }
  // Heading rows (the odometer line, the trace and battery headings, the
  // power line): measured as laid out. Too wide for the box, the optional
  // words go first ([data-opt], lowest number first), then the row's text
  // shrinks just enough. Measured on the text itself, so it holds on any
  // screen and inside any safe-area inset.
  for (const row of root.querySelectorAll(".gl-odo, .gl-trace-h, .gl-battbar-top, .gl-power-top")) glFitRow(row);
  glFootFit(root);
  glKeyFit(root);
  glFootCentre(root);
  glGearAlign(root);
}

document.addEventListener("click", (e) => {
  const tab = e.target.closest("[data-gl-tab]");
  if (tab) {
    glanceTab = tab.dataset.glTab;
    glSave("glanceTab", glanceTab);
    if (lastData) renderGlance(lastData);
    if (glanceTab === "live") glLivePoll(); else glWakeSync();
    return;
  }
  const skinDot = e.target.closest("[data-gl-skin]");
  if (skinDot) { glSkinSet(+skinDot.dataset.glSkin); return; }
  const engBtn = e.target.closest("[data-gl-mapeng]");
  if (engBtn) { glMapEngineSet(engBtn.dataset.glMapeng === "saver"); return; }
  if (e.target.closest("[data-gl-dim]")) {
    glDim.off = !glDim.off;
    glDimArm();
    if (lastData) renderGlance(lastData);
    return;
  }
  if (e.target.closest("[data-gl-swap]")) {
    glSave("glanceRail", glPref("glanceRail", "left") === "left" ? "right" : "left");
    if (lastData) renderGlance(lastData);
    return;
  }
  if (e.target.closest("[data-glance]")) {
    if (lastData) renderGlance(lastData);
    document.body.classList.add("glance-on");
  } else if (e.target.closest("[data-glance-close]")) {
    document.body.classList.remove("glance-on");
    glWakeSync();
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") document.body.classList.remove("glance-on");
});

function renderQuickNav() {
  document.querySelectorAll("#quick-nav .qn-btn[data-target]").forEach((btn) => {
    const target = document.getElementById(btn.dataset.target);
    btn.classList.toggle("hidden", !target || target.offsetParent === null);
  });
}

/* ------------------------------------------------------------------ */
/* Data-source buttons: import file + link account                     */
/* ------------------------------------------------------------------ */

function openModal(id) { document.getElementById(id).classList.remove("hidden"); }
function closeModal(id) { document.getElementById(id).classList.add("hidden"); }

// The Setup Guide's lines to paste elsewhere.
document.addEventListener("click", async (e) => {
  const b = e.target.closest && e.target.closest("[data-copy-line]");
  if (!b) return;
  const code = b.parentElement.querySelector("code");
  let ok = false;
  try { await navigator.clipboard.writeText(code.textContent); ok = true; } catch (_) {
    // Not allowed here: selected, ready for the phone's own Copy.
    const r = document.createRange(); r.selectNodeContents(code);
    const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r);
  }
  b.textContent = ok ? "Copied ✓" : "Selected";
  setTimeout(() => { b.textContent = "Copy"; }, 2000);
});
// The app tour stops when the Setup Guide closes, however it was closed: a
// hidden video would go on talking.
new MutationObserver(() => {
  const v = document.getElementById("tour-video");
  if (v && !v.paused && document.getElementById("setup-modal").classList.contains("hidden")) v.pause();
}).observe(document.getElementById("setup-modal"), { attributes: true, attributeFilter: ["class"] });

// The Google map's key, typed in the app instead of on the server.
async function mapKeyOpen() {
  const say = document.getElementById("mapkey-say"), key = document.getElementById("mapkey-key");
  key.value = ""; key.placeholder = "AIza…"; say.textContent = "";
  document.getElementById("mapkey-id").value = "";
  document.getElementById("mapkey-remove").classList.add("hidden");
  openModal("mapkey-modal");
  try {
    const r = await fetch("/api/map-key", { cache: "no-store" });
    if (!r.ok) throw new Error();
    const m = await r.json();
    if (m.set) { key.placeholder = `Saved, ends in ${m.ends}`; say.textContent = "A key is set. Leave it empty to keep it."; }
    document.getElementById("mapkey-id").value = m.map_id || "";
    document.getElementById("mapkey-remove").classList.toggle("hidden", !m.in_app);
  } catch (_) { say.textContent = "No answer from the server. Check your signal and try again."; }
}
async function mapKeySend(body) {
  const say = document.getElementById("mapkey-say");
  say.textContent = "Saving…";
  try {
    const r = await fetch("/api/map-key", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { say.textContent = d.detail || "Not saved. Try again."; return; }
    // Google's map script takes its key once per page.
    say.textContent = d.set ? "Saved. Loading… A new key can take 5 minutes to work." : "Removed. Loading…";
    setTimeout(() => location.reload(), 1800);
  } catch (_) { say.textContent = "No answer from the server. Check your signal and try again."; }
}
if (!STATIC_MODE) {
  document.querySelectorAll("[data-map-key]").forEach((b) => {
    b.classList.remove("hidden");
    b.addEventListener("click", () => { closeModal("setup-modal"); mapKeyOpen(); });
  });
  document.getElementById("mapkey-form").addEventListener("submit", (e) => {
    e.preventDefault();
    mapKeySend({ key: document.getElementById("mapkey-key").value, map_id: document.getElementById("mapkey-id").value });
  });
  document.getElementById("mapkey-remove").addEventListener("click", () => {
    if (confirm("Remove the Google key saved in the app?")) mapKeySend({ remove: true });
  });
}

// Settings kept in the app (app/app_settings.py): Telegram and alert levels.
const setEl = (id) => document.getElementById(id);
function setSay(t) { setEl("set-say").textContent = t; if (t) setEl("set-say").scrollIntoView({ block: "nearest" }); }
async function setCall(path, body) {
  let r;
  try { r = await fetch("/api" + path, { method: body ? "POST" : "GET", cache: "no-store", ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}) }); }
  catch (_) { throw new Error("No answer from the server. Check your signal and try again."); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Not saved. Try again.");
  return d;
}
function setShow(d) {
  const t = d.telegram;
  setEl("tg-state").textContent = t.on ? `On. Every alert goes to your chat ${t.chat_id}.` : t.token_ends ? "Almost there: find your chat (steps 2 and 3)." : "Off. Three steps, about 3 minutes.";
  setEl("tg-token").value = "";
  setEl("tg-token").placeholder = t.token_ends ? `Saved, ends in ${t.token_ends}` : "123456789:AA…";
  setEl("tg-test").classList.toggle("hidden", !t.on);
  setEl("tg-off").classList.toggle("hidden", !t.token_ends);
  setEl("set-soc").value = d.low_soc_notify_pct;
  setEl("set-sentry").value = d.sentry_drain_notify_pct;
  setEl("set-soon").value = d.charge_soon_min;
  const u = d.usage;
  setEl("set-usage").textContent = u ? `This month${u.since && !u.since.endsWith("-01") ? ` (counted since ${fmtDay(u.since)})` : ""}: ${Math.round(u.readings).toLocaleString("en")} readings, about US$${u.usd.toFixed(2)}. Tesla takes US$${u.free_usd} off each month. An estimate; the bill is at developer.tesla.com.` : "Readings are counted from the next drive on.";
  setEl("set-extras").classList.toggle("hidden", d.extras == null);
  setEl("extras-btn").textContent = d.extras ? "Turn off extra data" : "Turn on extra data";
  setEl("extras-btn").dataset.on = d.extras ? "1" : "";
}
// One thing at a time, the button off meanwhile, and what went wrong in words.
async function setDo(btn, busy, fn) {
  btn.disabled = true; setSay(busy);
  try { setSay((await fn()) || ""); } catch (e) { setSay(e.message); }
  btn.disabled = false;
}
async function tgTest() { await setCall("/settings/telegram-test", {}); return "Sent. Look in Telegram for the test message."; }
if (!STATIC_MODE) {
  setEl("btn-settings").classList.remove("hidden");
  setEl("btn-settings").addEventListener("click", async () => {
    setEl("tg-chats").replaceChildren(); setSay(""); openModal("settings-modal");
    try { setShow(await setCall("/settings")); } catch (e) { setSay(e.message); }
  });
  setEl("set-carpic").addEventListener("click", async () => {
    try {
      const cars = await setCall("/vehicles"), vin = wantVin || (lastData && lastData.vehicle && lastData.vehicle.vin);
      closeModal("settings-modal");
      carPicOpen(cars.find((c) => c.vin === vin) || { vin: "" });
    } catch (e) { setSay(e.message); }
  });
  setEl("tg-find").addEventListener("click", (e) => setDo(e.currentTarget, "Asking Telegram…", async () => {
    const box = setEl("tg-chats"), token = setEl("tg-token").value.trim();
    box.replaceChildren();
    if (token) setShow(await setCall("/settings", { telegram_bot_token: token }));
    const d = await setCall("/telegram/chat-id");
    if (!d.chats.length) return d.hint;
    for (const c of d.chats) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "btn"; b.textContent = `Use: ${c.name || "chat"} (${c.type === "private" ? "you" : c.type})`;
      b.addEventListener("click", () => setDo(b, "Saving…", async () => {
        setShow(await setCall("/settings", { telegram_chat_id: String(c.chat_id) }));
        box.replaceChildren();
        return tgTest();
      }));
      box.appendChild(b);
    }
    return "Tap your chat.";
  }));
  setEl("tg-test").addEventListener("click", (e) => setDo(e.currentTarget, "Sending…", tgTest));
  setEl("tg-off").addEventListener("click", (e) => {
    if (!confirm("Stop sending alerts to Telegram?")) return;
    setDo(e.currentTarget, "Saving…", async () => { setShow(await setCall("/settings", { telegram_bot_token: "", telegram_chat_id: "" })); return "Telegram alerts are off."; });
  });
  setEl("extras-btn").addEventListener("click", (e) => {
    const on = !e.currentTarget.dataset.on;
    if (!on && !confirm("Stop asking the car for the extra data? Your trips, Live and past figures stay.")) return;
    setDo(e.currentTarget, "Saving…", async () => {
      await setCall(`/settings/extras?on=${on}`, {});
      setShow(await setCall("/settings"));
      return on ? "On. The car starts sending it when it is next awake." : "Off. The car stops sending it when it is next awake.";
    });
  });
  setEl("levels-form").addEventListener("submit", (e) => {
    e.preventDefault();
    setDo(e.submitter || e.target.querySelector("[type=submit]"), "Saving…", async () => {
      setShow(await setCall("/settings", { low_soc_notify_pct: setEl("set-soc").value, sentry_drain_notify_pct: setEl("set-sentry").value, charge_soon_min: setEl("set-soon").value }));
      return "Saved.";
    });
  });
}

// Generic close handlers (× button and backdrop click).
document.querySelectorAll(".modal").forEach((m) => {
  m.addEventListener("click", (e) => {
    if (e.target === m || e.target.hasAttribute("data-close")) m.classList.add("hidden");
  });
});

const staticNote =
  "This is the static demo dashboard. Loading your own data or linking your Tesla " +
  "account needs the self-hosted app — see the README to run it locally.";

function setStatus(el, msg, kind) {
  el.textContent = msg;
  el.className = "status" + (kind ? " " + kind : "");
}

// --- Button 1: import ---
const fileInput = document.getElementById("file-input");
const dropzone = document.getElementById("dropzone");
const importSubmit = document.getElementById("import-submit");
const importStatus = document.getElementById("import-status");
let pendingFiles = [];

document.getElementById("btn-import").addEventListener("click", () => {
  openModal("import-modal");
  updateResetButton();
});

// Setup guide: the one-server way, with the older one folded under it (fork → Supabase → Render →
// Tesla dev app → relay VM → sign in & pair → stream → watchdog cron →
// install). Pure static content, works offline.
document.getElementById("btn-guide")?.addEventListener("click", () =>
  openModal("setup-modal"));

// Trip tools (self-hosted only): select individual trips to delete, or clear
// all. "Select" reveals a checkbox on each trip; "Delete selected" removes the
// ticked ones. Charging history and battery-health readings are always kept.
let tripSelectMode = false;

function setSelectMode(on) {
  tripSelectMode = on;
  const show = (id, vis) => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle("hidden", !vis);
  };
  show("select-trips", !on);
  show("reset-locations", !on);
  show("reset-tags", !on);
  show("auto-tag", !on);
  show("clear-trips", !on);
  show("delete-selected", on);
  show("reset-selected-locations", on);
  show("cancel-select", on);
  renderLists(lastData || {});
}

function updateDeleteSelectedLabel() {
  const btn = document.getElementById("delete-selected");
  const resetBtn = document.getElementById("reset-selected-locations");
  const n = document.querySelectorAll(".trip-check:checked").length;
  if (btn) {
    btn.textContent = n ? `Delete selected (${n})` : "Delete selected";
    btn.disabled = !n;
  }
  if (resetBtn) {
    resetBtn.textContent = n ? `Reset locations (${n})` : "Reset locations";
    resetBtn.disabled = !n;
  }
}

document.getElementById("recentTrips")?.addEventListener("change", (e) => {
  if (e.target.classList.contains("trip-check")) updateDeleteSelectedLabel();
});

document.getElementById("select-trips")?.addEventListener("click", () => setSelectMode(true));
document.getElementById("cancel-select")?.addEventListener("click", () => setSelectMode(false));

document.getElementById("delete-selected")?.addEventListener("click", async () => {
  const ids = [...document.querySelectorAll(".trip-check:checked")].map((c) => +c.value);
  if (!ids.length) return;
  if (!confirm(`Delete ${ids.length} selected trip(s)?\n\nThis cannot be undone.`)) return;
  const btn = document.getElementById("delete-selected");
  btn.disabled = true; btn.textContent = "Deleting…";
  try {
    const res = await fetch("/api/data/delete-drives", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body.detail || "Could not delete trips");
    tripSelectMode = false;
    setSelectMode(false);
    await load();
  } catch (e) {
    alert(e.message);
    btn.disabled = false;
  }
});

document.getElementById("reset-selected-locations")?.addEventListener("click", async () => {
  const ids = [...document.querySelectorAll(".trip-check:checked")].map((c) => +c.value);
  if (!ids.length) return;
  if (!confirm(`Reset the location for ${ids.length} selected trip(s)?\n\nAlso clears each trip's ` +
               "Work/Personal tag. Distance, energy and everything else are untouched.")) return;
  const btn = document.getElementById("reset-selected-locations");
  btn.disabled = true; btn.textContent = "Resetting…";
  try {
    const res = await fetch("/api/data/relabel-drives", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body.detail || "Could not reset locations");
    tripSelectMode = false;
    setSelectMode(false);
    await load();
  } catch (e) {
    alert(e.message);
    btn.disabled = false;
    btn.textContent = "Reset locations";
  }
});

const resetLocationsBtn = document.getElementById("reset-locations");
if (resetLocationsBtn) {
  resetLocationsBtn.addEventListener("click", async () => {
    if (!confirm("Re-look-up the location name for every trip?\n\nUseful after defining/changing " +
                 "a Place, or after adding a Google Maps API key — picks up the better name on " +
                 "trips already logged. Also clears every trip's Work/Personal tag. Distance, " +
                 "energy and everything else are untouched.")) return;
    resetLocationsBtn.disabled = true;
    resetLocationsBtn.textContent = "Resetting…";
    try {
      const res = await fetch("/api/data/relabel-all-drives", { method: "POST" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || "Could not reset locations");
      await load();
    } catch (e) {
      alert(e.message);
    } finally {
      resetLocationsBtn.disabled = false;
      resetLocationsBtn.textContent = "🔄 Reset locations";
    }
  });
}

const resetTagsBtn = document.getElementById("reset-tags");
if (resetTagsBtn) {
  resetTagsBtn.addEventListener("click", async () => {
    if (!confirm("Clear the Work/Personal tag on every trip?\n\nAll trips go back to untagged. " +
                 "Distance, energy, location and everything else are untouched.")) return;
    resetTagsBtn.disabled = true;
    resetTagsBtn.textContent = "Resetting…";
    try {
      const res = await fetch("/api/data/reset-tags", { method: "POST" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || "Could not reset tags");
      await load();
    } catch (e) {
      alert(e.message);
    } finally {
      resetTagsBtn.disabled = false;
      resetTagsBtn.textContent = "🏷️ Reset tags";
    }
  });
}

const autoTagBtn = document.getElementById("auto-tag");
if (autoTagBtn) {
  autoTagBtn.addEventListener("click", async () => {
    if (!confirm("Tag every trip Work/Personal from your Office/Home Place?\n\nThis overwrites " +
                 "tags you set by hand too — Places become the single source of truth. A trip " +
                 "matching neither goes back to untagged.")) return;
    autoTagBtn.disabled = true;
    autoTagBtn.textContent = "Tagging…";
    try {
      const res = await fetch("/api/data/auto-tag", { method: "POST" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || "Could not auto-tag trips");
      await load();
      if (!body.office_place && !body.home_place) {
        alert('No Place is named for either — add a Place whose name contains '
          + '"Office" or "Home" (📍 Places at the bottom), then run Auto-tag again.');
      } else if (!body.changed) {
        alert("No trip tags changed — everything already matched your Places.");
      }
    } catch (e) {
      alert(e.message);
    } finally {
      autoTagBtn.disabled = false;
      autoTagBtn.textContent = "🪄 Auto-tag";
    }
  });
}

const clearTripsBtn = document.getElementById("clear-trips");
if (clearTripsBtn) {
  clearTripsBtn.addEventListener("click", async () => {
    if (!confirm("Delete ALL recorded trips?\n\nCharging history and battery-health " +
                 "readings are kept. This cannot be undone.")) return;
    clearTripsBtn.disabled = true;
    clearTripsBtn.textContent = "Clearing…";
    try {
      const res = await fetch("/api/data/clear-drives", { method: "POST" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || "Could not clear trips");
      await load();
    } catch (e) {
      alert(e.message);
    } finally {
      clearTripsBtn.disabled = false;
      clearTripsBtn.textContent = "🗑 Clear all";
    }
  });
}

// Charge tools (self-hosted only): same select/delete/clear-all pattern as
// the trip tools above, just wired against Recent Charges instead. Trip and
// battery-health history are always kept.
let chargeSelectMode = false;

function setChargeSelectMode(on) {
  chargeSelectMode = on;
  const show = (id, vis) => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle("hidden", !vis);
  };
  show("select-charges", !on);
  show("clear-charges", !on);
  show("delete-selected-charges", on);
  show("cancel-select-charges", on);
  renderLists(lastData || {});
}

function updateDeleteSelectedChargesLabel() {
  const btn = document.getElementById("delete-selected-charges");
  if (!btn) return;
  const n = document.querySelectorAll(".charge-check:checked").length;
  btn.textContent = n ? `Delete selected (${n})` : "Delete selected";
  btn.disabled = !n;
}

document.getElementById("recentCharges")?.addEventListener("change", (e) => {
  if (e.target.classList.contains("charge-check")) updateDeleteSelectedChargesLabel();
});

document.getElementById("select-charges")?.addEventListener("click", () => setChargeSelectMode(true));
document.getElementById("cancel-select-charges")?.addEventListener("click", () => setChargeSelectMode(false));

document.getElementById("delete-selected-charges")?.addEventListener("click", async () => {
  const ids = [...document.querySelectorAll(".charge-check:checked")].map((c) => +c.value);
  if (!ids.length) return;
  if (!confirm(`Delete ${ids.length} selected charging session(s)?\n\nThis cannot be undone.`)) return;
  const btn = document.getElementById("delete-selected-charges");
  btn.disabled = true; btn.textContent = "Deleting…";
  try {
    const res = await fetch("/api/data/delete-charges", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body.detail || "Could not delete charges");
    chargeSelectMode = false;
    setChargeSelectMode(false);
    await load();
  } catch (e) {
    alert(e.message);
    btn.disabled = false;
  }
});

const clearChargesBtn = document.getElementById("clear-charges");
if (clearChargesBtn) {
  clearChargesBtn.addEventListener("click", async () => {
    if (!confirm("Delete ALL recorded charging sessions?\n\nTrip and battery-health " +
                 "history are kept. This cannot be undone.")) return;
    clearChargesBtn.disabled = true;
    clearChargesBtn.textContent = "Clearing…";
    try {
      const res = await fetch("/api/data/clear-charges", { method: "POST" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || "Could not clear charges");
      await load();
    } catch (e) {
      alert(e.message);
    } finally {
      clearChargesBtn.disabled = false;
      clearChargesBtn.textContent = "🗑 Clear all";
    }
  });
}

// "Use demo data" reset (static/PWA mode): clears the imported dataset.
function updateResetButton() {
  const btn = document.getElementById("import-reset");
  if (!btn) return;
  btn.classList.toggle("hidden", !(STATIC_MODE && importedDataset()));
}
const resetBtn = document.getElementById("import-reset");
if (resetBtn) {
  resetBtn.addEventListener("click", () => {
    localStorage.removeItem(STORE_KEY);
    setStatus(importStatus, "Reverted to demo data.", "ok");
    updateResetButton();
    setTimeout(() => { closeModal("import-modal"); showHome(); }, 600);
  });
}

dropzone.addEventListener("click", () => fileInput.click());
["dragover", "dragenter"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.add("dragover"); }));
["dragleave", "drop"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.remove("dragover"); }));
dropzone.addEventListener("drop", (e) => { if (e.dataTransfer.files.length) selectFiles(e.dataTransfer.files); });
fileInput.addEventListener("change", () => { if (fileInput.files.length) selectFiles(fileInput.files); });

function selectFiles(files) {
  pendingFiles = Array.from(files);
  document.getElementById("file-name").textContent =
    pendingFiles.map((f) => f.name).join(", ");
  importSubmit.disabled = false;
  setStatus(importStatus, "", "");
}

importSubmit.addEventListener("click", async () => {
  if (!pendingFiles.length) return;
  setStatus(importStatus, "Importing…", "");
  importSubmit.disabled = true;
  try {
    let drivesN, chargesN;
    if (STATIC_MODE) {
      // Parse, merge and analyse entirely in the browser — no backend needed.
      const { drives, charges, vehicle } = await TA.parseFiles(pendingFiles);
      const dataset = {
        vehicle: vehicle || { name: "Imported EV", model: "Imported", trim: "" },
        drives, charges, source: "imported",
      };
      localStorage.setItem(STORE_KEY, JSON.stringify(dataset));
      drivesN = drives.length; chargesN = charges.length;
    } else {
      // Self-hosted: every selected file in ONE request, merged server-side.
      // Posting them one at a time wiped each previous file, keeping only the
      // last. The server refuses (409) when a real car is linked, because an
      // import replaces its whole history; that needs an explicit yes.
      const fd = new FormData();
      for (const f of pendingFiles) fd.append("file", f);
      let res = await fetch("/api/import", { method: "POST", body: fd });
      let body = await res.json();
      if (res.status === 409) {
        if (!confirm(`${body.detail}\n\nErase the linked car's history and import?`)) {
          throw new Error("Import cancelled — nothing was changed.");
        }
        res = await fetch("/api/import?erase_live=yes", { method: "POST", body: fd });
        body = await res.json();
      }
      if (!res.ok) throw new Error(body.detail || "Import failed");
      drivesN = body.imported_drives; chargesN = body.imported_charges;
    }
    setStatus(importStatus, `Imported ${drivesN} drives & ${chargesN} charges.`, "ok");
    setTimeout(() => { closeModal("import-modal"); showHome(); }, 800);
  } catch (e) {
    setStatus(importStatus, e.message, "err");
    importSubmit.disabled = false;
  }
});

// --- Button 2: link account ---
document.getElementById("btn-link").addEventListener("click", async () => {
  openModal("link-modal");
  if (STATIC_MODE) {
    setStatus(document.getElementById("link-status"), staticNote, "warn");
    document.getElementById("oauth-unavailable").classList.remove("hidden");
    const oauthBtn = document.getElementById("oauth-btn");
    oauthBtn.classList.add("disabled");
    oauthBtn.removeAttribute("href");
    return;
  }
  // Reflect server OAuth availability.
  try {
    const h = await (await fetch("/api/health")).json();
    const unavailable = document.getElementById("oauth-unavailable");
    const oauthBtn = document.getElementById("oauth-btn");
    if (!h.oauth_available) {
      unavailable.classList.remove("hidden");
      oauthBtn.classList.add("disabled");
      oauthBtn.removeAttribute("href");
    }
  } catch (_) { /* ignore */ }
});

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    document.querySelectorAll(".tab-panel").forEach((p) =>
      p.classList.toggle("hidden", p.dataset.panel !== tab.dataset.tab));
  });
});

document.getElementById("link-submit").addEventListener("click", async () => {
  if (STATIC_MODE) return;
  const status = document.getElementById("link-status");
  const token = document.getElementById("token-input").value.trim();
  if (!token) { setStatus(status, "Please paste an access token.", "err"); return; }
  setStatus(status, "Linking…", "");
  try {
    const res = await fetch("/api/link/token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        access_token: token,
        refresh_token: document.getElementById("refresh-input").value.trim(),
        base_url: document.getElementById("baseurl-input").value,
      }),
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body.detail || "Linking failed");
    const names = (body.vehicles || []).map((v) => v.name || v.vin).join(", ");
    setStatus(status, `Linked: ${names || "account"}.`, "ok");
    setTimeout(() => { closeModal("link-modal"); showHome(); }, 900);
  } catch (e) {
    setStatus(status, e.message, "err");
  }
});

// --- Sync now (live mode): snapshot the car, log drives/charges since last time ---
// Battery reading on the first line, car condition/remark on the second.
function setSyncStatus(batt, cond, kind) {
  const wrap = document.getElementById("sync-status");
  const b = document.getElementById("sync-batt");
  const c = document.getElementById("sync-cond");
  if (!wrap || !b || !c) return;
  b.textContent = batt || "";
  c.textContent = cond || "";
  wrap.className = "status" + (kind ? " " + kind : "");
  wrap.style.display = batt || cond ? "" : "none";
}

// "42s ago" / "5m ago" / "2h ago" from a unix-seconds timestamp.
function relTime(ts) {
  if (!ts) return "";
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 90) return `${s}s ago`;
  const m = Math.round(s / 60);
  if (m < 90) return `${m}m ago`;
  return `${Math.round(m / 60)}h ago`;
}

// Paint the background cron's last-known status (persisted every /api/sync
// tick, including "asleep") straight from /api/summary — no Tesla call of
// our own; this is the dashboard's only view of car status now that the
// page never pings Tesla itself. A manual Sync (below) overwrites this with
// a fresher line once its own check completes — or, if that fails, falls
// back to re-showing this cached copy rather than losing it to a bare error.
let lastStatusCache = null, chargeEta = 0;
// Car Health: only what the car has sent (app/car_extras.py).
const fmtDay = (iso) => { const d = new Date(iso + "T00:00:00"); return isNaN(d) ? iso : d.toLocaleDateString("en-GB", { day: "numeric", month: "short" }); };
const hEsc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fmtClock = (ts) => new Date(ts * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
function healthRow(name, value, note, tone) {
  return `<div class="hl-row${tone ? " " + tone : ""}"><span class="hl-name">${name}</span><strong>${value}</strong>${note ? `<span class="hl-note">${note}</span>` : ""}</div>`;
}
function renderHealth(h) {
  const card = document.getElementById("health-card"), out = [];
  chargeEta = h.charge ? h.charge.eta : 0;
  if (h.charge) out.push(healthRow("Charging", `Done at ${fmtClock(h.charge.eta)}`, h.charge.minutes ? `in about ${h.charge.minutes >= 60 ? Math.floor(h.charge.minutes / 60) + " h " : ""}${h.charge.minutes % 60} min` : "any moment"));
  if (h.tyres) {
    const e = h.tyres.each, cell = (k, n) => { const t = e[k]; if (!t) return `<div class="hl-tyre"><span>${n}</span><b>—</b></div>`;
      const why = t.warning || (t.lost_bar ? `lost ${t.lost_bar.toFixed(2)} bar` : ""); return `<div class="hl-tyre${why ? " warn" : ""}"><span>${n}</span><b>${t.bar.toFixed(2)}</b><small>${t.psi} psi${why ? " · " + why : ""}</small></div>`; };
    out.push(`<div class="hl-row"><span class="hl-name">Tyres, bar</span><span class="hl-note">as of ${relTime(h.tyres.at)}</span></div><div class="hl-tyres">${cell("fl", "Front left")}${cell("fr", "Front right")}${cell("rl", "Rear left")}${cell("rr", "Rear right")}</div>`);
  }
  if (h.cells) {
    const c = h.cells, word = c.mv <= 30 ? "even" : c.mv <= 60 ? "a little uneven" : "uneven";
    out.push(healthRow("Battery cells", `${c.mv} mV apart`, `${word}, while parked${c.soc != null ? ` at ${Math.round(c.soc)}%` : ""}${c.then_mv != null ? ` · was ${c.then_mv} mV around ${fmtDay(c.since)}` : ""}. A rough guide: a low battery reads wider`, c.mv > 60 ? "warn" : ""));
  }
  if (h.heat) out.push(healthRow("Battery heat", `${h.heat.last_c}°C`, `highest on ${fmtDay(h.heat.last_day)} · 30-day highest ${h.heat.top_c}°C on ${fmtDay(h.heat.top_day)}`));
  if (h.regen) out.push(healthRow("Braking energy", `${h.regen.kwh} kWh`, `recovered in ${h.regen.days} day${h.regen.days === 1 ? "" : "s"}`));
  if (h.software) {
    const s = h.software, cmp = s.before && s.after ? ` · ${s.before} → ${s.after} Wh/km before and after (weather and roads count too)` : "";
    out.push(healthRow("Software", hEsc(s.version || "—"), [s.ready ? `<b>${hEsc(s.ready)} is ready to install</b>` : "", s.since ? `installed ${fmtDay(s.since)}${cmp}` : ""].filter(Boolean).join(" · ")));
  }
  document.getElementById("health-body").innerHTML = out.join("");
  card.style.display = out.length ? "" : "none";
  if (chargeEta && lastStatusCache) renderLastStatus(lastStatusCache);
}
async function loadHealth() {
  if (STATIC_MODE) return;
  try { const r = await fetch("/api/car-extras"); if (r.ok) renderHealth(await r.json()); } catch (_) { /* the card keeps what it shows */ }
}
function renderLastStatus(ls, note) {
  if (!ls || !ls.status) return;
  lastStatusCache = ls;
  // last_status.ts is refreshed by /api/sync every cron tick regardless of
  // whether the car itself was reachable — so a large gap here means the
  // cron has stopped firing, or something is failing before it can even
  // record a status (e.g. a database write failure), not that the car has
  // been busy. Surface this distinctly rather than quietly showing an old
  // status as if it were current.
  if (ls.stale) {
    const batt = ls.soc != null ? `🔋 ${Math.round(ls.soc)}% (last known)` : "";
    setSyncStatus(batt, `⚠️ No sync update in over ${relTime(ls.ts).replace(" ago", "")} — `
      + `check your cron job / Render deploy.${note ? " · " + note : ""}`, "err");
    return;
  }
  const label = {
    charging: `⚡ Charging${chargeEta > Date.now() / 1000 ? ` · done at ${fmtClock(chargeEta)}` : ""}`,
    driving: `🚗 Driving${ls.speed_kmh ? " · " + Math.round(ls.speed_kmh) + " km/h" : ""}`,
    stopped: "🚗 Trip in progress — stopped briefly",
    parked: "🅿️ Parked",
    asleep: "😴 Asleep",
  }[ls.status] || ls.status;
  const batt = ls.soc != null ? `🔋 ${Math.round(ls.soc)}%` : "";
  const kind = ls.status === "asleep" ? "warn" : "ok";
  setSyncStatus(batt, `${label} · as of ${relTime(ls.ts)}${note ? " · " + note : ""}`, kind);
}

let syncBusy = false;
// wake=true (the Sync button) nudges a sleeping car online before reading it;
// the automatic syncs never wake the car.
async function syncNow(wake) {
  if (syncBusy) return;
  syncBusy = true;
  setSyncStatus("", wake ? "Waking car & syncing… (can take ~30 s)" : "Syncing…", "");
  try {
    const res = await fetch(`/api/sync${wake ? "?wake=1" : ""}`, { method: "POST" });
    // Parse defensively: a proxy/5xx can return non-JSON, which must not surface
    // as a scary "Unexpected token" error.
    let body = {};
    try { body = await res.json(); } catch (_) { body = {}; }
    if (!res.ok) throw new Error(body.detail || `Sync unavailable (${res.status}) — try again shortly`);
    // Keep the fallback cache fresh with this live result, so a *later*
    // failed check still has something better than a bare error to fall
    // back on than the page-load snapshot from the database.
    lastStatusCache = {
      status: body.status, ts: Date.now() / 1000,
      soc: body.soc ?? (body.last && body.last.soc),
      odo_km: body.odo_km, speed_kmh: body.speed_kmh,
    };
    if (body.status === "asleep") {
      const batt = body.last && body.last.soc
        ? `🔋 ${Math.round(body.last.soc)}% (last known)` : "";
      setSyncStatus(batt, body.tried_wake
        ? "😴 Couldn't wake the car — it may be offline. Try again in a minute."
        : "😴 Car asleep — tap Sync to wake it, or sync after a drive.", "warn");
    } else {
      const l = body.logged || {};
      const extra = (l.drives || l.charges)
        ? ` · logged ${l.drives} drive(s), ${l.charges} charge(s)`
        : "";
      const statusTxt = {
        charging: "⚡ Charging",
        driving: `🚗 Driving${body.speed_kmh ? " · " + body.speed_kmh + " km/h" : ""}`,
        stopped: "🚗 Trip in progress — stopped briefly",
        parked: "🅿️ Parked",
      }[body.status] || body.status;
      const noLoc = body.location_access === false
        ? " · 📍 no location access — sign in with Tesla again" : "";
      setSyncStatus(`🔋 ${Math.round(body.soc)}%`, `${statusTxt}${extra}${noLoc}`, "ok");
      // Refresh the dashboard when something was logged, or live while a trip
      // is running so the "Current drive" window tracks the car.
      if (l.drives || l.charges || body.trip_in_progress) load();
    }
  } catch (e) {
    // A failed live check shouldn't erase perfectly good info we already
    // have from the database (this tab's last load, or an earlier successful sync
    // this visit) — re-show it with a note instead of a bare error.
    if (lastStatusCache) {
      renderLastStatus(lastStatusCache, `⚠️ live check failed: ${e.message}`);
    } else {
      setSyncStatus("", e.message, "err");
    }
  } finally {
    syncBusy = false;
  }
}
const syncBtnEl = document.getElementById("btn-sync");
if (syncBtnEl) syncBtnEl.addEventListener("click", () => syncNow(true));

// --- Export all data as a ZIP of CSVs (drives.csv + charges.csv) ---
function csvOf(rows, headers) {
  const esc = (v) => {
    const s = String(v ?? "");
    return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  };
  return headers.join(",") + "\n" +
    rows.map((r) => headers.map((h) => esc(r[h])).join(",")).join("\n") + "\n";
}
// Hand a file to the phone without leaving the app. Opened as a page (the
// old window.location download), a ZIP on an installed iPhone app took over
// the whole screen with no way back: a home-screen app has no browser back
// button. The share sheet instead offers Save to Files, AirDrop, WeChat and
// the rest, and closing it returns to the dashboard. Browsers without file
// sharing get an ordinary download link.
async function saveFile(source, fallbackName) {
  let blob = source, name = fallbackName;
  if (typeof source === "string") {
    const r = await fetch(source, { credentials: "same-origin" });
    if (!r.ok) { alert(`Export failed (${r.status}).`); return; }
    const cd = r.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i);
    if (m) name = decodeURIComponent(m[1]);
    blob = await r.blob();
  }
  const file = new File([blob], name, { type: blob.type || "application/octet-stream" });
  if (navigator.canShare && navigator.canShare({ files: [file] })) {
    try {
      await navigator.share({ files: [file], title: name });
      return;
    } catch (e) {
      if (e && e.name === "AbortError") return;   // closed the sheet
      // Anything else (no user gesture left after the fetch): download instead.
    }
  }
  const a = document.createElement("a");
  a.href = URL.createObjectURL(file);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

async function exportCsv() {
  // Ask which scope: OK = everything, Cancel = only the current window.
  const rawRange = document.getElementById("range").value;
  const sinceCharge = rawRange === "charge";
  const currentDrive = rawRange === "drive";
  const windowTxt = currentDrive ? "current drive"
    : sinceCharge ? "since last charge" : `last ${rawRange} day(s)`;
  const all = confirm(
    `Export ALL data?\n\nOK — everything\nCancel — current window only (${windowTxt})`
  );

  if (!STATIC_MODE) {
    const q = all ? "" : currentDrive ? "?current_drive=1"
      : (sinceCharge ? "?since_charge=1" : `?days=${rawRange}`);
    await saveFile("/api/export/csv" + q, "ev-analyzer.zip");
    return;
  }

  // Static/PWA: build the same ZIP in the browser from the local dataset.
  const ds = importedDataset() || (await demoDataset());
  let drives = ds.drives || [];
  let charges = ds.charges || [];
  if (!all) {
    let since = 0;
    if (currentDrive) {
      const starts = drives.map((d) => new Date(d.start_time).getTime()).filter(isFinite);
      since = starts.length ? Math.max(...starts) : 0;
    } else if (sinceCharge) {
      const ends = charges.map((c) => new Date(c.end_time || c.start_time).getTime())
        .filter(isFinite);
      since = ends.length ? Math.max(...ends) : 0;
    } else {
      since = Date.now() - (+rawRange) * 86400000;
    }
    drives = drives.filter((d) => new Date(d.start_time).getTime() >= since);
    charges = charges.filter((c) => new Date(c.start_time).getTime() >= since);
  }
  const zip = new JSZip();
  zip.file("drives.csv", csvOf(drives, [
    "start_time", "end_time", "distance_km", "duration_min", "start_soc",
    "end_soc", "energy_used_kwh", "avg_speed_kmh", "max_speed_kmh",
    "outside_temp_c", "start_location", "end_location"]));
  zip.file("charges.csv", csvOf(charges, [
    "start_time", "end_time", "duration_min", "start_soc", "end_soc",
    "energy_added_kwh", "charge_type", "max_power_kw", "location",
    "cost", "outside_temp_c"]));
  const blob = await zip.generateAsync({ type: "blob" });
  await saveFile(blob, all ? "ev-analyzer-all.zip"
    : `ev-analyzer-${currentDrive ? "current-drive" : sinceCharge ? "since-charge" : rawRange + "d"}.zip`);
}
const exportBtn = document.getElementById("btn-export");
if (exportBtn) exportBtn.addEventListener("click", exportCsv);

// Per-card CSV download. Each exportable card carries data-export="<section>"
// (see index.html); one button is injected into its <h2> here rather than
// repeating markup twelve times. Server-side only — static mode has no
// per-section endpoint, and the whole-dataset ZIP button still works there.
function wireSectionExports() {
  if (STATIC_MODE) return;
  document.querySelectorAll(".card[data-export]").forEach((card) => {
    const h2 = card.querySelector("h2");
    if (!h2 || h2.querySelector(".sec-export")) return;
    const btn = document.createElement("button");
    btn.className = "sec-export";
    btn.type = "button";
    btn.title = "Download this section as CSV";
    btn.setAttribute("aria-label", "Download this section as CSV");
    btn.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">'
      + '<path d="M12 3v12M7.5 10.5 12 15l4.5-4.5"/><path d="M4 20h16"/></svg>';
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const raw = document.getElementById("range").value;
      const q = raw === "drive" ? "current_drive=1"
        : raw === "charge" ? "since_charge=1" : `days=${raw}`;
      saveFile(`/api/export/section?name=${encodeURIComponent(card.dataset.export)}&${q}`,
        `ev-analyzer-${card.dataset.export}.csv`);
    });
    h2.appendChild(btn);
  });
}
wireSectionExports();

// Printable summary report: build a clean report DOM from the data already
// on screen, then hand it to the browser's print flow (Save as PDF on
// phones). Print CSS shows only the report while printing.
function buildReport(d) {
  const drv = d.driving || {}, chg = d.charging || {}, eff = d.efficiency || {};
  const b = d.battery || {}, v = d.vehicle || {}, cur = d.currency || "";
  const bal = d.battery_balance;
  const windowText = d.window_label || `last ${d.window_days} days`;
  const row = (k, val) => val != null && val !== ""
    ? `<tr><td>${k}</td><td>${val}</td></tr>` : "";
  const trips = (drv.recent_trips || []).slice(0, 5).map((t) =>
    `<tr><td>${tripWhen(t.start_time)}</td><td>${t.distance_km} km</td>` +
    `<td>${t.wh_per_km != null ? t.wh_per_km + " Wh/km" : "—"}</td>` +
    `<td>${t.cost != null ? cur + " " + fmt(t.cost, 2) : "—"}</td></tr>`).join("");
  // Same kWh figure as the Avg Efficiency KPI card (see renderKpis) —
  // eff.total_energy_kwh, the exact number efficiency_analysis.analyze()
  // divided to get the Avg efficiency Wh/km row right below this one, so
  // the two always multiply out exactly against each other.
  const repUsedKwh = drv.available ? (eff.total_energy_kwh ?? null) : null;
  const repUsedPct = drv.available && bal && bal.full_charge_kwh > 0 && repUsedKwh != null
    ? repUsedKwh / bal.full_charge_kwh * 100 : null;
  // km per 1% battery: deliberately the GROSS % (trip + idle), same
  // ground-truth total as Battery Used when available — see renderKpis'
  // km / 1% Battery card for the matching fix/reasoning.
  const repSocPct = drv.available ? (bal && bal.used_pct != null ? bal.used_pct : drv.soc_used_pct) : null;
  const repKmPerSoc = repSocPct != null && repSocPct >= 0.2 && drv.total_distance_km
    ? drv.total_distance_km / repSocPct : null;
  return `
    <h1>EV Analyzer — ${windowText}</h1>
    <p class="rep-sub">${h([v.year, v.model, v.name].filter(Boolean).join(" · "))}
      · generated ${footerDateFmt.format(new Date())}</p>
    <h2>Driving</h2>
    <table>${
      row("Distance", drv.available ? fmt(drv.total_distance_km) + " km · " + fmt(drv.total_drives) + " drives" : null)
    }${row("Energy used", repUsedKwh != null
      ? fmt(repUsedKwh, 1) + " kWh" + (repUsedPct != null ? " (" + (repUsedPct <= 100
          ? fmt(repUsedPct, 1) + "% battery" : "≈ " + fmt(repUsedPct / 100, 1) + " full charges") + ")" : "")
      : null)
    }${row("Avg efficiency", eff.avg_efficiency_wh_per_km ? fmt(eff.avg_efficiency_wh_per_km) + " Wh/km" : null)
    }${row("Driving cost", drv.total_cost != null ? cur + " " + fmt(drv.total_cost, 2) + (drv.cost_per_km != null ? " (" + cur + " " + fmt(drv.cost_per_km, 3) + "/km)" : "") : null)
    }${row("km per 1% battery", repKmPerSoc ? fmt(repKmPerSoc, 1) + " km" : null)}</table>
    <h2>Charging</h2>
    <table>${
      row("Energy added", chg.available ? fmt(chg.total_energy_kwh, 1) + " kWh · " + fmt(chg.total_sessions) + " sessions" : null)
    }${row("Cost", chg.total_cost ? cur + " " + fmt(chg.total_cost, 2) + (chg.cost_per_100km != null ? " (" + cur + " " + fmt(chg.cost_per_100km, 2) + "/100km)" : "") : null)
    }${row("AC / DC split", chg.available ? fmt(chg.ac_energy_kwh, 0) + " / " + fmt(chg.dc_energy_kwh, 0) + " kWh" : null)}</table>
    <h2>Battery Health</h2>
    <table>${
      row("Health", b.available ? fmt(b.health_pct, 1) + "% (" + fmt(b.degradation_pct, 1) + "% degradation)" : null)
    }${row("Est. full range", b.available ? fmt(b.est_full_range_km) + " km vs " + fmt(b.reference_km) + " km reference" : null)}</table>
    ${trips ? `<h2>Recent Trips</h2>
    <table><tr><th>When</th><th>Distance</th><th>Efficiency</th><th>Cost</th></tr>${trips}</table>` : ""}`;
}

// A separate stylesheet for the standalone fallback below: the report's
// print rules in style.css are gated behind @media print, which the new tab
// this opens does not need — it should look like the report immediately,
// not only once print() (or the user's own Share > Print) fires.
const REPORT_STANDALONE_CSS = `
  body { font: 12pt/1.5 Georgia, serif; margin: 8mm; color: #111; }
  h1 { font-size: 18pt; margin: 0 0 2mm; }
  h2 { font-size: 13pt; margin: 6mm 0 2mm; border-bottom: 1px solid #999; }
  .rep-sub { color: #555; margin: 0 0 4mm; font-size: 10pt; }
  table { width: 100%; border-collapse: collapse; }
  td, th { padding: 1mm 2mm; text-align: left; border-bottom: 1px solid #ddd; }
  td:first-child { color: #555; width: 38%; }
`;

const reportBtn = document.getElementById("btn-report");
if (reportBtn) reportBtn.addEventListener("click", () => {
  if (!lastData) return;
  const html = buildReport(lastData);
  // iOS: a PWA opened from the Home Screen ("standalone" — no Safari chrome)
  // gives window.print() nowhere to put a dialog, and it silently does
  // nothing at all there — confirmed against a real build with no error,
  // no output, the button just looking broken. window.open() still escapes
  // to a real Safari tab from standalone, so the report opens there instead
  // and prints itself as soon as it loads, where print() actually works.
  const standalone = window.navigator.standalone === true
    || window.matchMedia("(display-mode: standalone)").matches;
  if (standalone) {
    const page = `<!DOCTYPE html><html><head><meta charset="utf-8">
      <title>EV Analyzer report</title>
      <style>${REPORT_STANDALONE_CSS}</style></head>
      <body>${html}<script>
        window.onload = () => setTimeout(() => window.print(), 200);
      <\/script></body></html>`;
    const url = URL.createObjectURL(new Blob([page], { type: "text/html" }));
    window.open(url, "_blank");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    return;
  }
  const holder = document.getElementById("print-report");
  holder.innerHTML = html;
  window.print();
});

// Pull-to-refresh: drag down from the top of the page and release to reload
// the app (fresh data AND the newest deployed version, thanks to the
// network-first service worker). iOS standalone PWAs have no native one.
(function setupPullToRefresh() {
  if (!("ontouchstart" in window)) return;
  const el = document.createElement("div");
  el.id = "ptr";
  el.textContent = "↓ Pull down to refresh";
  document.body.appendChild(el);
  const THRESHOLD = 80;
  let startY = null, armed = false;
  window.addEventListener("touchstart", (e) => {
    const modalOpen = document.querySelector(".modal:not(.hidden)");
    // Not on the Glance page: a swipe down there changes the Live design, and
    // it must not pull the whole app into a reload.
    const inGlance = e.target.closest && e.target.closest("#glance");
    startY = (!modalOpen && !inGlance && window.scrollY <= 0) ? e.touches[0].clientY : null;
    armed = false;
  }, { passive: true });
  window.addEventListener("touchmove", (e) => {
    if (startY === null) return;
    const dy = e.touches[0].clientY - startY;
    if (dy > 20) {
      el.classList.add("show");
      armed = dy >= THRESHOLD;
      el.textContent = armed ? "↻ Release to refresh" : "↓ Pull down to refresh";
    } else {
      el.classList.remove("show");
      armed = false;
    }
  }, { passive: true });
  window.addEventListener("touchend", () => {
    if (startY !== null && armed) {
      el.textContent = "Refreshing…";
      window.location.reload();
    } else {
      el.classList.remove("show");
    }
    startY = null;
    armed = false;
  });
})();

// Register the service worker so the app installs and works offline on iOS.
// Self-hosted serves it at /sw.js (root scope); the static Pages build serves
// it next to index.html (relative scope under the project subpath).
let swReg = null, swCheckedAt = Date.now(), swPendingReload = false;
if ("serviceWorker" in navigator) {
  const swUrl = STATIC_MODE ? "./sw.js" : "/sw.js";
  // Auto-reload once when a NEW service worker takes over, so a fresh deploy's
  // updated JS/CSS is actually applied instead of the bundle already running
  // in this tab. Without this, a new version installs and activates in the
  // background but the *visible* page keeps its old code until the user
  // happens to reload again by hand — which is exactly why an updated KPI can
  // look "not deployed" long after it shipped. Only armed when a controller
  // already exists (i.e. this is an update, not the first-ever install, where
  // claiming control is normal and no reload is wanted), and guarded so it can
  // fire at most one reload, never a loop.
  if (navigator.serviceWorker.controller) {
    let reloading = false;
    // Not in the middle of a drive on the Live page, nor while Auto Spot's
    // camera is out: the reload waits for the next moment that is not (the
    // app brought back, the car parked and no camera).
    const busy = () => !!(spotAuto.run || (glLiveState.data && glLiveState.data.driving
      && glanceVisible() && document.visibilityState === "visible"));
    const go = () => { if (reloading) return; reloading = true; window.location.reload(); };
    navigator.serviceWorker.addEventListener("controllerchange", () => {
      if (!busy()) { go(); return; }
      swPendingReload = true;
      const wait = setInterval(() => { if (!busy()) { clearInterval(wait); go(); } }, 5000);
    });
  }
  window.addEventListener("load", () =>
    // update() forces an immediate check for a new sw.js rather than waiting
    // for the browser's own periodic poll, so updates land on the next load.
    navigator.serviceWorker.register(swUrl)
      .then((reg) => { swReg = reg; return reg.update().catch(() => {}); })
      .catch(() => {})
  );
  // And on every return to the app, at most every 5 min. A home-screen app
  // is resumed, not reloaded, so it kept the code it started with for days:
  // on 12 Dec the phone ran an Auto Spot several fixes old (no status chip,
  // no photo by the navigation's destination).
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible" || !swReg) return;
    if (Date.now() - swCheckedAt < 300000) return;
    swCheckedAt = Date.now();
    swReg.update().catch(() => {});
  });
  // And hourly while it stays open on screen.
  setInterval(() => { if (swReg && document.visibilityState === "visible") { swCheckedAt = Date.now(); swReg.update().catch(() => {}); } }, 3600000);
}

// Web push: needs the self-hosted backend (subscriptions are stored there
// and it's what sends the pushes), so the button stays hidden in the
// on-device/GitHub Pages build, same as the Tesla-account link button.
function urlBase64ToUint8Array(base64) {
  const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
  const raw = atob(padded.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
}

async function setupPushButton() {
  const btn = document.getElementById("btn-notify");
  if (!btn || STATIC_MODE || !("serviceWorker" in navigator) || !("PushManager" in window)) return;

  let vapidKey;
  try {
    const resp = await fetch("/api/push/vapid-public-key");
    if (!resp.ok) return;   // not configured server-side — stay hidden
    vapidKey = (await resp.json()).key;
  } catch (e) {
    return;
  }

  btn.classList.remove("hidden");
  const reg = await navigator.serviceWorker.ready;

  const testBtn = document.getElementById("btn-notify-test");

  async function refresh() {
    const sub = await reg.pushManager.getSubscription();
    const on = !!sub && Notification.permission === "granted";
    btn.textContent = on ? "🔔 Notifications on" : "🔕 Enable notifications";
    btn.title = on ? "Tap to turn off charge/battery alerts on this device"
                   : "Get alerts here for charge complete and low battery";
    // "Send test" only makes sense once this device is subscribed.
    if (testBtn) testBtn.classList.toggle("hidden", !on);
    return sub;
  }

  let current = await refresh();

  if (testBtn) testBtn.addEventListener("click", async () => {
    testBtn.disabled = true;
    const orig = testBtn.textContent;
    testBtn.textContent = "Sending…";
    try {
      const res = await fetch("/api/push/test", { method: "POST" });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || "Couldn't send the test.");
      testBtn.textContent = body.sent > 0 ? "✅ Sent — check your notifications" : "No subscribed devices";
    } catch (e) {
      testBtn.textContent = "⚠️ " + e.message;
    }
    setTimeout(() => { testBtn.textContent = orig; testBtn.disabled = false; }, 3500);
  });

  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      if (current) {
        await current.unsubscribe();
        await fetch("/api/push/unsubscribe", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ endpoint: current.endpoint }),
        });
      } else {
        const permission = await Notification.requestPermission();
        if (permission !== "granted") { btn.disabled = false; return; }
        const sub = await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(vapidKey),
        });
        await fetch("/api/push/subscribe", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(sub.toJSON()),
        });
      }
    } catch (e) {
      // Permission denied, or the browser/OS blocked it — leave the button
      // as-is rather than claim a state that didn't actually take.
    }
    current = await refresh();
    btn.disabled = false;
  });
}
if (!STATIC_MODE) {
  window.addEventListener("load", () => setupPushButton().catch(() => {}));
}

// Named places (Home/Office geofences): needs the self-hosted backend to
// persist against, same as push notifications and the Tesla-account link
// button, so the whole feature stays hidden in the static/demo build.
async function savePlace(coords, name, radiusKm) {
  const [lat, lon] = coords.split(",").map((s) => parseFloat(s.trim()));
  if (!isFinite(lat) || !isFinite(lon) || !name || !name.trim()) return false;
  try {
    const resp = await fetch("/api/places", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: name.trim(), lat, lon, radius_km: radiusKm ?? 0.15 }),
    });
    return resp.ok;
  } catch (e) {
    return false;
  }
}

// A pin's coords come straight from a logged trip, so no prompt is needed
// for the *location* — just the name — matching the tag chip's one-tap feel.
function wirePlacePins(root) {
  root.querySelectorAll(".place-pin[data-coords]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const name = window.prompt("Name this place (e.g. Home, Office):", "");
      if (!name || !name.trim()) return;
      // Naming a place relabels every matching trip, not just this one —
      // a full reload (not a cached re-render) picks all of them up.
      if (await savePlace(btn.dataset.coords, name)) load();
    });
  });
}

async function renderPlacesList() {
  const listEl = document.getElementById("places-list");
  listEl.innerHTML = '<li class="places-empty">Loading…</li>';
  let places = [];
  try {
    places = await (await fetch("/api/places")).json();
  } catch (e) {
    // leave the loading message — the modal is still usable to add a place
  }
  if (!places.length) {
    listEl.innerHTML = '<li class="places-empty">No named places yet — tap 📍 next to '
      + 'a trip below, or "Use my location" here.</li>';
    return;
  }
  // Names are free text from a prompt — escape them both as markup and inside
  // the data-name attribute. Unescaped, a name like `Ah Ma's "Kopitiam"` would
  // truncate at the quote, and since saving upserts *by name*, editing that
  // place's radius would silently create a new wrongly-named place instead.
  const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  listEl.innerHTML = places.map((p) =>
    `<li><span>${esc(p.name)}<span class="place-meta"> · ${p.radius_km} km radius</span></span>` +
    `<span class="place-actions">` +
    `<button class="place-edit" data-id="${p.id}" data-name="${esc(p.name)}" data-lat="${p.lat}" ` +
    `data-lon="${p.lon}" data-radius="${p.radius_km}" title="Edit radius">✏️</button>` +
    `<button class="place-del" data-id="${p.id}" title="Remove this place">✕</button>` +
    `</span></li>`
  ).join("");
  listEl.querySelectorAll(".place-del").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await fetch(`/api/places/${btn.dataset.id}`, { method: "DELETE" });
      renderPlacesList();
      load();   // trips this place used to relabel go back to their geocoded name
    });
  });
  listEl.querySelectorAll(".place-edit").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const { name, lat, lon, radius } = btn.dataset;
      const input = window.prompt(
        `Radius for "${name}", in km (0.02–5):`, radius,
      );
      if (input === null) return;
      const km = parseFloat(input);
      if (!isFinite(km) || km <= 0) {
        alert("Enter a number of km, e.g. 0.15");
        return;
      }
      const ok = await savePlace(`${lat}, ${lon}`, name, km);
      if (!ok) { alert("Couldn't save — try again."); return; }
      renderPlacesList();
      load();   // trips within the new radius pick it up (or drop out of it)
    });
  });
}

function setupPlacesButton() {
  const btn = document.getElementById("btn-places");
  if (!btn) return;
  btn.classList.remove("hidden");
  btn.addEventListener("click", () => {
    openModal("places-modal");
    renderPlacesList();
  });
  const useLocationBtn = document.getElementById("places-use-location");
  const statusEl = document.getElementById("places-status");
  useLocationBtn.addEventListener("click", () => {
    if (!("geolocation" in navigator)) {
      setStatus(statusEl, "Geolocation isn't available in this browser.", "err");
      return;
    }
    setStatus(statusEl, "Locating…", "");
    navigator.geolocation.getCurrentPosition(
      async (pos) => {
        setStatus(statusEl, "", "");
        const name = window.prompt("Name this place (e.g. Home, Office):", "");
        if (!name || !name.trim()) return;
        const ok = await savePlace(`${pos.coords.latitude}, ${pos.coords.longitude}`, name);
        setStatus(statusEl, ok ? `Saved "${name.trim()}".` : "Couldn't save — try again.", ok ? "ok" : "err");
        renderPlacesList();
        if (ok) load();
      },
      () => setStatus(statusEl, "Location permission denied.", "err"),
      { enableHighAccuracy: true, timeout: 8000 },
    );
  });
}
if (!STATIC_MODE) setupPlacesButton();

// Service & tyre tracker: same self-hosted-only gating as Places/push.
const SERVICE_STATUS_LABEL = {
  ok: "OK", due_soon: "Due soon", overdue: "Overdue", unknown: "Not logged",
};

function fmtServiceDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

async function renderServicePanel() {
  const dueEl = document.getElementById("service-due");
  const listEl = document.getElementById("service-list");
  const typeSelect = document.getElementById("service-type");
  dueEl.innerHTML = '<li class="places-empty">Loading…</li>';
  let data;
  try {
    data = await (await fetch("/api/service")).json();
  } catch (e) {
    dueEl.innerHTML = '<li class="places-empty">Couldn’t load — try again.</li>';
    return;
  }

  // Populate the type dropdown once per open (keeps any free-text option a
  // user typed before a refresh from being clobbered mid-edit).
  if (typeSelect.options.length <= 1) {
    data.types.forEach((t) => {
      const opt = document.createElement("option");
      opt.value = t; opt.textContent = t;
      typeSelect.appendChild(opt);
    });
  }
  if (data.current_odo_km != null) {
    const odoInput = document.getElementById("service-odo");
    if (!odoInput.value) odoInput.value = Math.round(data.current_odo_km);
  }

  dueEl.innerHTML = data.due.map((r) => {
    const meta = r.status === "unknown"
      ? "never logged"
      : `last ${fmtServiceDate(r.last_date)}` +
        (r.due_date ? ` · due ${fmtServiceDate(r.due_date)}` : "") +
        (r.due_odo_km != null ? ` · due ${fmt(r.due_odo_km)} km` : "");
    return `<li><span>${h(r.type)}<span class="svc-meta"><br>${meta}</span></span>` +
      `<span class="svc-status ${r.status}">${SERVICE_STATUS_LABEL[r.status]}</span></li>`;
  }).join("");

  if (!data.records.length) {
    listEl.innerHTML = '<li class="places-empty">No service history logged yet.</li>';
  } else {
    listEl.innerHTML = data.records.map((r) =>
      `<li><span>${h(r.type)} · ${fmtServiceDate(r.date)}` +
      `<span class="place-meta">${r.odo_km ? ` · ${fmt(r.odo_km)} km` : ""}` +
      `${r.cost ? ` · ${fmt(r.cost, 2)}` : ""}${r.notes ? ` · ${h(r.notes)}` : ""}</span></span>` +
      `<button class="place-del" data-id="${r.id}" title="Remove this record">✕</button></li>`
    ).join("");
    listEl.querySelectorAll(".place-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await fetch(`/api/service/${btn.dataset.id}`, { method: "DELETE" });
        renderServicePanel();
      });
    });
  }
}

function setupServiceButton() {
  const btn = document.getElementById("btn-service");
  if (!btn) return;
  btn.classList.remove("hidden");
  btn.addEventListener("click", () => {
    openModal("service-modal");
    renderServicePanel();
  });

  const form = document.getElementById("service-form");
  const statusEl = document.getElementById("service-status");
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const type = document.getElementById("service-type").value;
    const date = document.getElementById("service-date").value;
    if (!type || !date) return;
    const payload = {
      type, date,
      odo_km: +document.getElementById("service-odo").value || 0,
      cost: +document.getElementById("service-cost").value || 0,
      notes: document.getElementById("service-notes").value || "",
    };
    try {
      const resp = await fetch("/api/service", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) throw new Error(await resp.text());
      setStatus(statusEl, "Logged.", "ok");
      form.reset();
      renderServicePanel();
    } catch (err) {
      setStatus(statusEl, "Couldn't save — try again.", "err");
    }
  });
}
if (!STATIC_MODE) setupServiceButton();

// Manually log a charge the sync loop never caught (before the car was
// linked, or dropped by a since-fixed bug) — additive only, same
// self-hosted-only gating as the other data-entry buttons.
function setupAddChargeButton() {
  const btn = document.getElementById("btn-add-charge");
  if (!btn) return;
  btn.classList.remove("hidden");
  btn.addEventListener("click", () => openModal("add-charge-modal"));

  const form = document.getElementById("add-charge-form");
  const statusEl = document.getElementById("add-charge-status");
  const costInput = document.getElementById("charge-cost");
  document.getElementById("charge-free").addEventListener("change", (e) => {
    costInput.disabled = e.target.checked;
    if (e.target.checked) costInput.value = "";
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const start = document.getElementById("charge-start").value;
    const end = document.getElementById("charge-end").value;
    const energy = document.getElementById("charge-energy").value;
    if (!start || !end || !energy) return;
    const isFree = document.getElementById("charge-free").checked;
    const payload = {
      start_time: start, end_time: end, energy_added_kwh: +energy,
      charge_type: document.getElementById("charge-type").value,
      start_soc: +document.getElementById("charge-start-soc").value || 0,
      end_soc: +document.getElementById("charge-end-soc").value || 0,
      location: document.getElementById("charge-location").value || "",
      is_free: isFree,
    };
    const costVal = document.getElementById("charge-cost").value;
    if (costVal && !isFree) payload.cost = +costVal;
    try {
      const resp = await fetch("/api/charges/manual", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) throw new Error((await resp.json()).detail || "Failed");
      setStatus(statusEl, "Added.", "ok");
      form.reset();
      costInput.disabled = false;   // form.reset() unchecks "Free" but doesn't re-enable this
      load();   // refresh KPIs/lists so the new session shows immediately
    } catch (err) {
      setStatus(statusEl, err.message, "err");
    }
  });
}
if (!STATIC_MODE) setupAddChargeButton();
if (!STATIC_MODE) setupEditChargeModal();
if (!STATIC_MODE) setupRenameChargeModal();
if (!STATIC_MODE) setupEditDriveModal();
if (!STATIC_MODE) setupRatesModal();
if (!STATIC_MODE) setupMatrixModal();
if (!STATIC_MODE) setupDefaultSourceButton();
if (!STATIC_MODE) loadPricingPrefs();

// Wire the static chart "!" explainers once (dynamic panels wire themselves).
wireInfoButtons(document);

// First load lands on the home (garage) page for car selection.
showHome();

// No zoom. iOS Safari ignores user-scalable=no in the viewport tag, so the
// pinch gesture itself is cancelled here; touch-action in style.css covers
// double-tap and every other browser. One-finger scrolling is untouched.
(() => {
  const stop = (e) => e.preventDefault();
  ["gesturestart", "gesturechange", "gestureend"].forEach((t) =>
    document.addEventListener(t, stop, { passive: false }));
  document.addEventListener("touchmove", (e) => {
    if (e.touches && e.touches.length > 1) e.preventDefault();
  }, { passive: false });
})();

// Pages of tiles that scroll inside the page (the Cockpit's trip computer):
// two rows in view, dragged up or down a row at a time. The page is rebuilt
// up to five times a second, which would cut a native scroll off mid-drag,
// so the position lives here (0 = first page, 1 = last) and every redraw
// draws the pages where they were. Each page is a 2 x 2 grid stacked in one
// cell and moved by its own height, so no size has to be measured.
const GL_VSCROLL = { f: 0, drag: null };
function glVPages(pages) {
  const f = GL_VSCROLL.f, N = pages.length;
  const steps = (N - 1) * 2;
  return `<div class="gl-vpages${f > 0.02 ? " up" : ""}${f < 0.98 ? " down" : ""}" data-vscroll data-steps="${steps}" style="--f:${f.toFixed(3)};--n:${N - 1}">
    ${pages.map((p, i) => `<div class="gl-rts gl-vpage" style="--i:${i}">${p.join("")}</div>`).join("")}
    <span class="gl-vdots">${pages.map((_, i) => `<i class="${Math.round(f * (N - 1)) === i ? "on" : ""}"></i>`).join("")}</span></div>`;
}
function glVScrollSet(f, snap) {
  const box = document.querySelector("#glance [data-vscroll]");
  const steps = (box && +box.dataset.steps) || 1;
  f = Math.max(0, Math.min(1, f));
  if (snap) f = Math.round(f * steps) / steps;
  GL_VSCROLL.f = f;
  if (!box) return;
  box.classList.toggle("glide", !!snap);
  box.style.setProperty("--f", f.toFixed(3));
  box.classList.toggle("up", f > 0.02);
  box.classList.toggle("down", f < 0.98);
  const dots = [...box.querySelectorAll(".gl-vdots i")];
  const on = Math.round(f * (dots.length - 1));
  dots.forEach((d, i) => d.classList.toggle("on", i === on));
}
document.addEventListener("pointerdown", (e) => {
  const box = e.target.closest && e.target.closest("#glance [data-vscroll]");
  // One full drag of the box's height moves one page.
  GL_VSCROLL.drag = box ? { x: e.clientX, y: e.clientY, f0: GL_VSCROLL.f, span: (box.clientHeight + 8) * Math.max(1, (+box.dataset.steps || 2) / 2), id: e.pointerId } : null;
}, { passive: true });
document.addEventListener("pointermove", (e) => {
  const d = GL_VSCROLL.drag;
  if (!d || e.pointerId !== d.id) return;
  // A mostly sideways drag is a swipe to another design: the tiles stay put.
  if (d.x != null && Math.abs(e.clientX - d.x) > 12 && Math.abs(e.clientX - d.x) > Math.abs(e.clientY - d.y) * 1.3) {
    if (GL_VSCROLL.f !== d.f0) glVScrollSet(d.f0, false);
    return;
  }
  glVScrollSet(d.f0 - (e.clientY - d.y) / d.span, false);
}, { passive: true });
const glVScrollEnd = (e) => {
  const d = GL_VSCROLL.drag;
  if (!d || e.pointerId !== d.id) return;
  GL_VSCROLL.drag = null;
  // A short flick still moves a row: snapping to the nearest row alone sent
  // anything under half a box's drag back where it was, as if ignored.
  const box = document.querySelector("#glance [data-vscroll]");
  const steps = (box && +box.dataset.steps) || 1;
  const dy = e.clientY - d.y, from = Math.round(d.f0 * steps);
  if (e.type === "pointerup" && Math.abs(dy) >= 24 && Math.round(GL_VSCROLL.f * steps) === from
      && !(d.x != null && Math.abs(e.clientX - d.x) > Math.abs(dy) * 1.3)) {
    glVScrollSet((from + (dy < 0 ? 1 : -1)) / steps, true);
    return;
  }
  glVScrollSet(GL_VSCROLL.f, true);
};
document.addEventListener("pointerup", glVScrollEnd, { passive: true });
document.addEventListener("pointercancel", glVScrollEnd, { passive: true });
document.addEventListener("wheel", (e) => {
  const box = e.target.closest && e.target.closest("#glance [data-vscroll]");
  if (!box) return;
  e.preventDefault();
  glVScrollSet(GL_VSCROLL.f + Math.sign(e.deltaY) / ((+box.dataset.steps) || 1), true);
}, { passive: false });

// Set by the swipe handler below: drops a swipe in progress (a second finger
// has come down, so it is a pinch).
let glSwipeCancel = () => {};
// Swipe across the Live page to change its design: left or right for the
// single designs, up or down for the combinations. A swipe has to be mostly
// along one axis and a good length, and not start at a screen edge (where the
// browser's own back and home gestures live).
{
  let sw = null;
  glSwipeCancel = () => { if (sw) { if (sw.dragged) unfollow(sw.el); sw = null; } };
  // The map (or its figures) follows a finger dragging up or down, a little,
  // so a swipe is seen to take; let go short and it springs back.
  const follow = (dy) => {
    const el = sw && sw.el;
    if (!el || !el.isConnected) return;
    el.style.transition = "none";
    el.style.translate = `0 ${Math.max(-34, Math.min(34, dy * 0.35)).toFixed(1)}px`;
    el.style.opacity = String(1 - Math.min(0.35, Math.abs(dy) / 260));
  };
  const unfollow = (el) => {
    if (!el || !el.isConnected) return;
    el.style.transition = "translate .18s ease-out, opacity .18s ease-out";
    el.style.translate = ""; el.style.opacity = "";
  };
  const moved = (x, y) => {
    if (!sw) return;
    sw.lx = x; sw.ly = y;
    const now = Date.now();
    sw.hist.push([x, y, now]); if (sw.hist.length > 8) sw.hist.shift();
    const dx = x - sw.x, dy = y - sw.y;
    if (sw.el && !sw.vs && Math.abs(dy) > 8 && Math.abs(dy) >= Math.abs(dx)) { sw.dragged = true; follow(dy); }
    else if (sw.dragged && Math.abs(dx) > Math.abs(dy)) { sw.dragged = false; unfollow(sw.el); }
  };
  document.addEventListener("pointerdown", (e) => {
    // A second finger makes it a pinch (see the zoom below), not a swipe.
    if (!e.isPrimary) { glSwipeCancel(); return; }
    const g = e.target.closest && e.target.closest("#glance");
    const edge = 24;
    const fl = g && e.target.closest("[data-mapflip]");
    sw = g && glanceTab === "live" && !e.target.closest("button, a, input, select")
      && e.clientX > edge && e.clientX < innerWidth - edge && e.clientY > edge && e.clientY < innerHeight - edge
      ? { x: e.clientX, y: e.clientY, lx: e.clientX, ly: e.clientY, t: Date.now(), id: e.pointerId,
          hist: [[e.clientX, e.clientY, Date.now()]], el: fl || null,
          // On the trip tiles an up or down drag scrolls them; only a sideways
          // swipe there changes the design.
          vs: !!e.target.closest("[data-vscroll]"),
          flip: fl ? fl.dataset.mapflip : null } : null;
  }, { passive: true });
  document.addEventListener("pointermove", (e) => {
    if (sw && e.pointerId === sw.id) moved(e.clientX, e.clientY);
  }, { passive: true });
  const end = (e, x, y) => {
    if (!sw || e.pointerId !== sw.id) return;
    const dx = x - sw.x, dy = y - sw.y, dt = Date.now() - sw.t, { flip, vs, el, dragged } = sw;
    // How fast the finger was going as it lifted (px per ms, over the last
    // tenth of a second or so): a quick flick needs less distance.
    // Measured from the last point before that tenth of a second: the lift
    // comes where the last move was, so a window holding only that point
    // would read a flick as standing still.
    const now = Date.now(), i = sw.hist.findIndex((p) => now - p[2] <= 120);
    const h = sw.hist[Math.max(0, (i < 0 ? sw.hist.length : i) - 1)];
    const vy = Math.abs(y - h[1]) / Math.max(16, now - h[2]);
    sw = null;
    const ax = Math.abs(dx), ay = Math.abs(dy);
    const quick = vy >= 0.35;
    let did = false;
    if (dt < 1500) {
      if (ax >= 50 && ax > ay * 1.3) { glHoldRelease(); GL_VSCROLL.drag = null; glSkinStep("h", dx < 0 ? 1 : -1); did = true; }
      // Up or down on a map (or its figures) flips between the two: 36px,
      // or 24px when flicked, and anything steeper than about 45 degrees.
      else if (flip && !vs && (ay >= 36 || (ay >= 24 && quick)) && ay > ax) {
        glHoldRelease(); GL_FLIPIN.key = flip; GL_FLIPIN.dir = dy < 0 ? 1 : -1; glMapFlip(flip); did = true;
      } else if (!flip && !vs && (ay >= 45 || (ay >= 30 && quick)) && ay > ax * 1.3) { glHoldRelease(); glSkinStep("v", dy < 0 ? 1 : -1); did = true; }
    }
    if (dragged && !did) unfollow(el);
  };
  document.addEventListener("pointerup", (e) => end(e, e.clientX, e.clientY), { passive: true });
  // A cancelled touch (the phone took the gesture over, which Safari does a
  // few px into a drag) still counts. Its pointer events stop there, but its
  // touch events carry on: follow the finger through those and decide when
  // it lifts, so a flick that was cancelled early is not cut short. If no
  // touch end comes, decide on where it had got.
  document.addEventListener("pointercancel", (e) => {
    if (!sw || e.pointerId !== sw.id || sw.cancelled) return;
    sw.cancelled = true;
    const id = sw.id;
    sw.timer = setTimeout(() => { if (sw && sw.cancelled && sw.id === id) end({ pointerId: id }, sw.lx, sw.ly); }, 1300);
  }, { passive: true });
  document.addEventListener("touchmove", (e) => {
    if (sw && sw.cancelled && e.touches[0]) moved(e.touches[0].clientX, e.touches[0].clientY);
  }, { capture: true, passive: true });
  document.addEventListener("touchend", (e) => {
    if (!sw || !sw.cancelled) return;
    const t = e.changedTouches && e.changedTouches[0];
    clearTimeout(sw.timer);
    end({ pointerId: sw.id }, t ? t.clientX : sw.lx, t ? t.clientY : sw.ly);
  }, { capture: true, passive: true });
  // Once a tap's click has landed there is nothing to wait for: draw at once.
  document.addEventListener("click", (e) => {
    if (e.target.closest && e.target.closest("#glance")) GL_HOLD.until = 0;
  }, { capture: true, passive: true });
}

// Zoom the map by hand: two fingers apart or together, or a double tap to
// come in a step. Only on a map showing (not its figures). The driver's zoom
// sits on top of the auto zoom and lapses after GL_ZOOM_USER_MS (glZoomBy).
{
  const pts = new Map();
  let pinch = null, lastTap = null;
  const onMap = (e) => { const s = e.target.closest && e.target.closest("#glance .gl-map-slot[data-mapflip]:not(.gl-numsv)"); return s && glanceTab === "live" ? s : null; };
  const dist = () => { const [a, b] = [...pts.values()]; return Math.hypot(a.x - b.x, a.y - b.y); };
  document.addEventListener("pointerdown", (e) => {
    // A first finger means no other is down: forget any whose lift was never
    // heard, or the next touch would be taken for a pinch and drop a swipe.
    if (e.isPrimary) { pts.clear(); pinch = null; }
    if (!onMap(e)) return;
    pts.set(e.pointerId, { x: e.clientX, y: e.clientY, t: Date.now() });
    if (pts.size === 2 && GL_ZOOM.cur != null) {
      glSwipeCancel();
      pinch = { d0: Math.max(20, dist()), u0: GL_ZOOM.user || 0 };
    }
  }, { capture: true, passive: true });
  document.addEventListener("pointermove", (e) => {
    const p = pts.get(e.pointerId); if (!p) return;
    p.x = e.clientX; p.y = e.clientY;
    if (pinch && pts.size === 2) {
      const dz = Math.log2(dist() / pinch.d0);
      const base = GL_ZOOM.auto;
      GL_ZOOM.user = Math.max(GL_ZOOM_MIN - base, Math.min(GL_ZOOM_MAX - base, pinch.u0 + dz));
      GL_ZOOM.userAt = Date.now();
      if (GL_MAP.eng && GL_MAP.disp) { cancelAnimationFrame(GL_ZOOM.raf); GL_ZOOM.raf = 0; GL_ZOOM.cur = glZoomTarget(); GL_MAP.eng.zoomTo(GL_MAP.disp.pos, GL_ZOOM.cur); }
    }
  }, { capture: true, passive: true });
  const up = (e) => {
    const p = pts.get(e.pointerId); if (!p) return;
    pts.delete(e.pointerId);
    if (pinch) { if (!pts.size) { pinch = null; glZoomBy(0); } return; }
    // A tap: short and still. Two within 320ms in the same place: zoom in.
    if (e.type !== "pointerup" || Date.now() - p.t > 250 || Math.hypot(e.clientX - p.x, e.clientY - p.y) > 12) { lastTap = null; return; }
    const now = Date.now();
    if (lastTap && now - lastTap.t < 320 && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 30) { lastTap = null; glZoomBy(1); }
    else lastTap = { t: now, x: e.clientX, y: e.clientY };
  };
  document.addEventListener("pointerup", up, { capture: true, passive: true });
  document.addEventListener("pointercancel", up, { capture: true, passive: true });
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("[data-gl-zoom]");
    if (b) { e.preventDefault(); glZoomBy(+b.dataset.glZoom); }
  });
}

// Touch the Live page and the panels tilt towards your finger, a little, for
// as long as it is down. The tilt is kept on #glance itself, which the page
// does not rebuild, so it survives each new reading.
{
  const root = () => document.getElementById("glance");
  const clear = () => { const r = root(); if (r) { r.style.removeProperty("--rx"); r.style.removeProperty("--ry"); } };
  document.addEventListener("pointermove", (e) => {
    if (!e.buttons && e.pointerType !== "touch") return;
    const alt = e.target.closest && e.target.closest(".gl-alt");
    const r = root();
    if (!alt || !r || document.body.classList.contains("gl-dim")) return;
    const b = alt.getBoundingClientRect();
    const nx = Math.max(-1, Math.min(1, (e.clientX - b.left - b.width / 2) / (b.width / 2)));
    const ny = Math.max(-1, Math.min(1, (e.clientY - b.top - b.height / 2) / (b.height / 2)));
    r.style.setProperty("--ry", (nx * 5).toFixed(1) + "deg");
    r.style.setProperty("--rx", (-ny * 4).toFixed(1) + "deg");
  }, { passive: true });
  document.addEventListener("pointerup", clear, { passive: true });
  document.addEventListener("pointercancel", clear, { passive: true });
}


// Trips or charges an unattended run would not add (see promote_waiting in the
// summary). The previews say exactly what would be written; nothing is added
// until that list has been shown and confirmed.
document.getElementById("promote-review").addEventListener("click", async () => {
  const btn = document.getElementById("promote-review");
  btn.disabled = true;
  try {
    const [t, c] = await Promise.all([
      fetch("/api/telemetry/promote").then((r) => r.json()),
      fetch("/api/telemetry/promote-charges").then((r) => r.json()),
    ]);
    const trips = (t.trips || []).filter((x) => x.action === "add");
    const chList = Array.isArray(c) ? c : (c.charges || c.sessions || []);
    const charges = chList.filter((x) => x && x.action === "add");
    if (!trips.length && !charges.length) {
      alert("Nothing is waiting any more.");
      load();
      return;
    }
    const day = (s) => String(s || "").replace("T", " ").slice(0, 16);
    const lines = [
      ...trips.map((x) => `Trip ${day(x.start)} · ${fmt((x.now || {}).km, 1)} km`),
      ...charges.map((x) => `Charge ${day(x.start)} · ${fmt(x.kwh, 1)} kWh`),
    ];
    if (!confirm(`Add these to your history?\n\n${lines.join("\n")}`)) return;
    if (trips.length) await fetch("/api/telemetry/promote?apply=true", { method: "POST" });
    if (charges.length) await fetch("/api/telemetry/promote-charges?apply=true", { method: "POST" });
    load();
  } catch (e) {
    alert("Could not reach the app. Try again in a moment.");
  } finally {
    btn.disabled = false;
  }
});
