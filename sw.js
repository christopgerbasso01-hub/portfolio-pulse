/**
 * Portfolio Pulse — Service Worker
 * Strategy:
 *   HTML documents        → Network-first, fall back to cache (offline only)
 *   API calls (/api/*)    → Network-first, fall back to last cached response
 *   Static assets / icons → Cache-first, update in background
 *
 * NOTE: HTML must NOT be cache-first. index.html carries all the app's JS
 * inline, so a cache-first document response pins the user to the previously
 * deployed build — a new deploy would only appear on the load *after* the
 * next one, and a hard refresh does not bypass the service worker.
 */

const CACHE     = 'portfolio-pulse-v115';
const bootSeen  = new Set();   // API paths already answered since the app was last opened
const API_CACHE = 'portfolio-pulse-api-v28';

// Icon URLs carry the same ?v= as index.html/manifest.json reference, so the
// precached entries actually match what the page asks for offline.
const APP_SHELL = [
  '/',
  '/manifest.json',
  '/icon-192.png?v=2',
  '/icon-512.png?v=2',
];

// ── Install: cache the app shell ─────────────────────────────────────────────
self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE).then(c =>
      c.addAll(APP_SHELL.map(url => new Request(url, { cache: 'reload' })))
    )
  );
  self.skipWaiting();
});

// ── Activate: remove old caches ───────────────────────────────────────────────
self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys().then(keys =>
      Promise.all(
        keys
          .filter(k => k !== CACHE && k !== API_CACHE)
          .map(k => caches.delete(k))
      )
    )
  );
  self.clients.claim();
});

// ── Fetch: route requests ─────────────────────────────────────────────────────
self.addEventListener('fetch', e => {
  const { request } = e;
  const url = new URL(request.url);

  // Don't intercept non-GET or cross-origin non-API requests
  if (request.method !== 'GET') return;

  // The two read-only calls behind the headline numbers. On the FIRST request after the app is
  // opened, if the host is still waking up (free hosts sleep) and a saved answer exists, show the
  // saved numbers after API_WAIT_MS instead of dashes; the network request carries on and refreshes
  // the saved answer, and the page's own polling picks the fresh data up. Later polls wait normally.
  if (url.pathname === '/api/market' || url.pathname === '/api/snapshot') {
    const API_WAIT_MS = 2500;
    const first = !bootSeen.has(url.pathname);
    bootSeen.add(url.pathname);
    const network = fetch(request).then(resp => {
      if (resp.ok) {
        const clone = resp.clone();
        caches.open(API_CACHE).then(c => c.put(request, clone));
      }
      return resp;
    });
    e.respondWith(
      caches.match(request).then(saved => {
        if (!saved) return network.catch(() => caches.match(request));
        if (!first) return network.catch(() => saved);
        const slow = new Promise(res => setTimeout(() => res(saved), API_WAIT_MS));
        return Promise.race([network.catch(() => saved), slow]);
      })
    );
    e.waitUntil(network.catch(() => {}));
    return;
  }

  // API calls: network-first, stale fallback (shows last known data offline)
  if (url.pathname.startsWith('/api/')) {
    e.respondWith(
      fetch(request)
        .then(resp => {
          // Cache successful API responses for offline fallback
          if (resp.ok) {
            const clone = resp.clone();
            caches.open(API_CACHE).then(c => c.put(request, clone));
          }
          return resp;
        })
        .catch(() => caches.match(request))
    );
    return;
  }

  // HTML documents: network-first. The cached copy is an offline fallback only,
  // never the primary response — otherwise a fresh deploy stays invisible.
  if (request.mode === 'navigate' || request.destination === 'document') {
    // A free host that has gone to sleep takes up to a minute to answer, which a standalone
    // home-screen app shows as a blank dark screen. So if the network has not answered
    // within NAV_WAIT_MS and a saved copy exists, open the saved copy now; the network
    // request carries on and refreshes the saved copy for next time.
    const NAV_WAIT_MS = 3500;
    bootSeen.clear();                                    // a fresh app open: allow one saved answer per API again
    const network = fetch(request).then(resp => {
      if (resp.ok) {
        const clone = resp.clone();
        caches.open(CACHE).then(c => c.put(request, clone));
      }
      return resp;
    });
    const saved = () => caches.match(request).then(r => r || caches.match('/'));
    e.respondWith(
      caches.match(request).then(r => r || caches.match('/')).then(have => {
        if (!have) return network;                       // first ever visit: nothing saved, just wait
        const slow = new Promise(res => setTimeout(() => res(have), NAV_WAIT_MS));
        return Promise.race([network.catch(() => saved()), slow]);
      })
    );
    e.waitUntil(network.catch(() => {}));                // keep the worker alive until the refresh lands
    return;
  }

  // CDN resources (fonts, Chart.js, etc.): network-first with cache fallback
  if (!url.hostname.includes('portfolio-pulse')) {
    e.respondWith(
      fetch(request).catch(() => caches.match(request))
    );
    return;
  }

  // App shell: cache-first, revalidate in background (stale-while-revalidate)
  e.respondWith(
    caches.open(CACHE).then(cache =>
      cache.match(request).then(cached => {
        const networkFetch = fetch(request).then(resp => {
          if (resp.ok) cache.put(request, resp.clone());
          return resp;
        });
        return cached || networkFetch;
      })
    )
  );
});

// ── Push notifications ────────────────────────────────────────────────────────
self.addEventListener('push', e => {
  if (!e.data) return;
  let payload;
  try {
    payload = e.data.json();
  } catch {
    payload = { title: 'Portfolio Pulse', body: e.data.text() };
  }

  e.waitUntil(
    // Show the notification
    self.registration.showNotification(payload.title || 'Portfolio Pulse', {
      body:    payload.body  || '',
      icon:    '/icon-192.png',
      badge:   '/icon-192.png',
      tag:     payload.tag   || 'portfolio-pulse',
      data:    payload.data  || {},
      vibrate: [100, 50, 100],
    }).then(() => {
      // Set app icon badge — only if the app isn't currently in the foreground
      return clients.matchAll({ type: 'window', includeUncontrolled: true })
        .then(wins => {
          const appOpen = wins.some(w => w.visibilityState === 'visible');
          if (!appOpen && 'setAppBadge' in self.registration) {
            return self.registration.setAppBadge(1);
          }
        });
    })
  );
});

// ── Notification click: open/focus the app + clear badge ────────────────────
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then(wins => {
      // Clear badge when user taps the notification
      if ('clearAppBadge' in self.registration) {
        self.registration.clearAppBadge().catch(() => {});
      }
      const existing = wins.find(w => w.url.includes(self.location.origin));
      if (existing) return existing.focus();
      return clients.openWindow('/');
    })
  );
});
