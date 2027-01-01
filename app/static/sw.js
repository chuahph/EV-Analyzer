/* EV Analyzer service worker.
 *
 * Uses runtime caching (no hard-coded precache list) so the same file works
 * whether the app is served from "/" (self-hosted) or "/EV-Analyzer/"
 * (GitHub Pages). Strategy:
 *   - navigations & data  -> network-first; the kept copy when there is no
 *     connection, when nothing comes within a few seconds (a signal too weak
 *     to answer can hang for a minute without failing), or while the server
 *     restarts (502)
 *   - app.js?v=<build>     -> the kept copy at once: that address never changes
 *   - other assets         -> cache-first, fall back to network
 */
const CACHE = "ev-analyzer-v625"; // bump to invalidate cached assets on update
const HOME = new URL("./", self.registration ? self.registration.scope : self.location).href;
const PAGE_WAIT_MS = 3000, ASSET_WAIT_MS = 10000, DATA_WAIT_MS = 4000, SUMMARY_WAIT_MS = 8000;
// Once one request has had no answer in time, the next ones wait only this
// long, for half a minute or until something is answered: the waits would
// otherwise add up, page, car, figures.
const WEAK_WAIT_MS = 1000, WEAK_FOR_MS = 30000;
let weakAt = 0;
// An answer that came after the page was given its kept copy. The page is told
// (ev-late), asks again, and is given that answer at once.
const LATE_MS = 15000, lateAt = new Map();
// Requests still waited for after the kept copy was given. Asked again within
// JOIN_MS, the same one is waited for: a second would only queue behind it in
// the browser and add to what a slow server has to do. Older, it is replaced.
const JOIN_MS = 10000, pending = new Map();
const tell = (type, url) => self.clients.matchAll({ type: "window", includeUncontrolled: true })
  .then((all) => { for (const c of all) c.postMessage({ type, path: url.pathname, url: url.href }); }).catch(() => {});

// The page and its scripts are fetched before this version takes over, so the
// app opens with no signal straight after an update too. A failed download
// leaves the version before in charge; it is tried again at the next check.
self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const page = await fetch(HOME, { cache: "no-cache", credentials: "same-origin" });
    if (page.ok && !page.redirected) {        // not signed in: nothing to keep yet
      const cache = await caches.open(CACHE), html = await page.clone().text();
      const urls = [...html.matchAll(/(?:src|href)="([^"]+\.(?:js|css)(?:\?[^"]*)?)"/g)].map((m) => new URL(m[1], HOME))
        .filter((u) => u.origin === self.location.origin);
      await Promise.all([...new Set(urls.map((u) => u.href))].map(async (u) => {
        const r = await fetch(u, { cache: "no-cache" });
        if (!r.ok) throw new Error(`${u}: ${r.status}`);
        await cache.put(u, r);
      }));
      await cache.put(HOME, page);
      // The first page's own data; without it, only the page itself.
      await Promise.all(["api/health", "api/vehicles"].map(async (u) => {
        try { const r = await fetch(HOME + u); if (r.status === 200) await cache.put(HOME + u, r); } catch (_) { /* at the next visit */ }
      }));
    }
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    for (const k of await caches.keys()) {
      if (k === CACHE) continue;
      // The figures last seen come along: they are all there is to show if the
      // signal goes before the next load.
      const old = await caches.open(k);
      for (const req of await old.keys()) {
        if (isKeptData(new URL(req.url)) && !(await cache.match(req))) {
          const r = await old.match(req);
          if (r) await cache.put(req, r);
        }
      }
      await caches.delete(k);
    }
    await self.clients.claim();
  })());
});

function isData(url) {
  return url.pathname.includes("/api/") || /summary-\d+\.json$|demo\.json$/.test(url.pathname);
}

// What the first page and the dashboard are drawn from: an older copy is
// better than none, and the page says how old it is.
function isKeptData(url) {
  return /\/api\/(health|vehicles|summary|driving-matrix|pricing-prefs|charger-profile|places|car-extras|car-photo\/.*)$/.test(url.pathname);
}

// App UI files change often — fetch them network-first so a single reload picks
// up a new deploy. Heavy, rarely-changing bundles (vendor/, icons) stay
// cache-first for speed/offline.
function isAppAsset(url) {
  return /\.(css|js)$/.test(url.pathname) && !url.pathname.includes("/vendor/");
}
const isBuild = (url) => /^[0-9a-f]{7,40}$/.test(url.searchParams.get("v") || "");

// A kept copy, marked as one so the page can say so: "wait" while the answer
// may still come, "1" when it failed.
function kept(r, how = "1") {
  const headers = new Headers(r.headers);
  headers.set("x-ev-kept", how);
  return new Response(r.body, { status: r.status, statusText: r.statusText, headers });
}

async function networkFirst(event, url) {
  const { request } = event, cache = await caches.open(CACHE);
  const page = request.mode === "navigate", asset = isAppAsset(url);
  const late = lateAt.get(url.href);
  lateAt.delete(url.href);
  if (late && Date.now() - late < LATE_MS) {
    const r = await cache.match(request, { ignoreVary: true });
    if (r) return r;
  }
  const before = pending.get(url.href);
  if (before) {
    const r = Date.now() - before.at < JOIN_MS && await cache.match(request, { ignoreVary: true });
    if (r && pending.get(url.href) === before) return kept(r, "wait");
    if (pending.get(url.href) === before) { pending.delete(url.href); before.ctl.abort(); }
  }
  const ctl = new AbortController();
  let gaveKept = false, mine = null;
  const over = () => { const was = mine && pending.get(url.href) === mine; if (was) pending.delete(url.href); return was; };
  const net = (page ? fetch(request) : fetch(request, { signal: ctl.signal })).then(async (fresh) => {
    if (fresh.status === 200) {
      const copy = fresh.clone();
      await cache.put(request, copy);
      // One build of each file is enough.
      if (asset) for (const k of await cache.keys()) { const u = new URL(k.url); if (u.pathname === url.pathname && u.search !== url.search) await cache.delete(k); }
    }
    return fresh;
  });
  event.waitUntil(net.then((r) => {           // a late answer is still kept
    if (!gaveKept || !over()) return;
    weakAt = 0;
    if (r.status === 200) { lateAt.set(url.href, Date.now()); return tell("ev-late", url); }
    return tell("ev-none", url);
  }, () => (gaveKept && over() ? tell("ev-none", url) : undefined)));
  let cached = await cache.match(request, { ignoreVary: true });
  if (!cached && (asset || (page && url.origin + url.pathname === HOME))) cached = await cache.match(request, { ignoreSearch: true, ignoreVary: true });
  const may = cached && (page || asset || isKeptData(url));
  const wait = Date.now() - weakAt < WEAK_FOR_MS ? WEAK_WAIT_MS : page ? PAGE_WAIT_MS : asset ? ASSET_WAIT_MS : url.pathname.endsWith("/summary") ? SUMMARY_WAIT_MS : DATA_WAIT_MS;
  try {
    const got = await (may ? Promise.race([net, new Promise((ok) => setTimeout(ok, wait, null))]) : net);
    // Given up on after a while more: requests that hang use up the few
    // connections a browser opens, and hold up the ones after the signal is back.
    if (got) weakAt = 0;
    else {
      gaveKept = true; weakAt = Date.now();
      pending.set(url.href, mine = { at: weakAt, ctl });
      setTimeout(() => ctl.abort(), url.pathname.endsWith("/summary") ? 30000 : 15000);
      return kept(cached, "wait");
    }
    if (got && !(may && got.status >= 502 && got.status <= 504)) return got;
    return kept(cached);
  } catch (err) {
    if (cached) return kept(cached);
    // For navigations, fall back to any cached page so the app still opens.
    if (page) {
      const any = await cache.match(HOME, { ignoreSearch: true, ignoreVary: true });
      if (any) return any;
    }
    throw err;
  }
}

async function cacheFirst(event) {
  const { request } = event, cache = await caches.open(CACHE);
  const cached = await cache.match(request, { ignoreVary: true });
  if (cached) return cached;
  const fresh = await fetch(request);
  if (fresh && fresh.status === 200) event.waitUntil(cache.put(request, fresh.clone()));
  return fresh;
}

// Web push: show the notification the server's payload describes. The
// payload shape is {title, body, tag} (see app/notifications.py).
self.addEventListener("push", (event) => {
  let data = { title: "EV Analyzer", body: "" };
  try {
    if (event.data) data = { ...data, ...event.data.json() };
  } catch (err) {
    data.body = event.data ? event.data.text() : "";
  }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      tag: data.tag || "ev-analyzer",
      icon: "/static/icons/icon-192.png",
      badge: "/static/icons/icon-192.png",
    })
  );
});

// Tapping a notification focuses an already-open tab if there is one,
// otherwise opens a new one at the app root.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ("focus" in client) return client.focus();
      }
      if (self.clients.openWindow) return self.clients.openWindow("/");
    })
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return; // don't touch the Chart.js CDN etc.
  // The live page's feed is a stream that never ends and changes every
  // second: caching it would hold the stream open inside the cache write.
  // Video is fetched in byte ranges, which a cached whole file cannot answer
  // on iOS (the keep-awake clip would not play). The network handles both.
  if (url.pathname.startsWith("/api/live") || url.pathname.endsWith(".mp4")) return;
  // Spot photos: the browser's own cache keeps them; copies here were never
  // cleared when a photo was deleted.
  if (url.pathname.startsWith("/api/park-photo")) return;
  // How an update or a restart is going: an old answer would be a wrong one.
  if (url.pathname.startsWith("/api/server") || url.pathname.startsWith("/api/map-key")
    || url.pathname.startsWith("/api/settings") || url.pathname.startsWith("/api/telegram")) return;

  // The car's own photo has a new address when it changes, like a build.
  if ((isAppAsset(url) && isBuild(url)) || url.pathname.includes("/api/car-photo/")) {
    event.respondWith(cacheFirst(event).catch(() => networkFirst(event, url)));
  } else if (request.mode === "navigate" || isData(url) || isAppAsset(url)) {
    event.respondWith(networkFirst(event, url));
  } else {
    event.respondWith(cacheFirst(event));
  }
});
