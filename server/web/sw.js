// Service worker: makes the app installable and keeps its shell (HTML, CSS, JS, icons)
// available offline. API answers are never cached: offline, the app says so instead of
// showing stale cards.
const CACHE = "cardfactory-shell-v6";
const SHELL = ["/", "/static/app.css", "/static/app.js", "/static/api.js", "/static/ui.js", "/static/masks.js", "/static/cardpop.js", "/static/viewer.js", "/static/icon.svg",
  "/static/fonts/inter.woff2", "/static/fonts/space-grotesk.woff2"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).catch(() => {}));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))));
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/")) return;
  // Network first (fresh code after an update), cache as a fallback when offline.
  event.respondWith(
    fetch(event.request)
      .then((response) => {
        // Not a redirect: "/" answers the login page when the session expired.
        if (response.ok && !response.redirected && (url.pathname === "/" || url.pathname.startsWith("/static/"))) {
          const copy = response.clone();
          caches.open(CACHE).then((c) => c.put(event.request, copy));
        }
        return response;
      })
      .catch(() => caches.match(event.request).then((r) => r || caches.match("/"))),
  );
});
