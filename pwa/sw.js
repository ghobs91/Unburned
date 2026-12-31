/* The Unburned · service worker
 * Offline shell only: the interface opens without a connection, while the API and
 * every file request stay live (never cached) so data is never stale or shared by mistake.
 */
const CACHE = "unburned-shell-v3";
const SHELL = [
  "/",
  "/manifest.webmanifest",
  "/manifest-dark.webmanifest",
  "/pwa/icon-192.png",
  "/pwa/icon-512.png",
  "/pwa/icon-maskable-512.png",
  "/pwa/apple-touch-icon.png",
  "/pwa/favicon-32.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => Promise.all(SHELL.map((url) => cache.add(url).catch(() => null))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key.startsWith("unburned-") && key !== CACHE).map((key) => caches.delete(key))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // App shell: network first (so a new build shows up right away), cached copy when offline.
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((res) => {
          // Never cache the login page under "/" (when a session is required).
          if (res && res.ok && new URL(res.url).pathname === "/") {
            const copy = res.clone();
            caches.open(CACHE).then((cache) => cache.put("/", copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match("/").then((hit) => hit || Response.error()))
    );
    return;
  }

  // Static PWA assets: stale-while-revalidate.
  if (url.pathname === "/manifest.webmanifest" || url.pathname === "/manifest-dark.webmanifest" || url.pathname.startsWith("/pwa/")) {
    event.respondWith(
      caches.match(req).then((hit) => {
        const net = fetch(req)
          .then((res) => {
            if (res && res.ok) {
              const copy = res.clone();
              caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
            }
            return res;
          })
          .catch(() => hit || Response.error());
        return hit || net;
      })
    );
  }
  // Everything else (API, books, covers, downloads): untouched, straight to the app.
});
