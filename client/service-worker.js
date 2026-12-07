const CACHE_NAME = "pwa-heizung-v37";
const STATIC_ASSETS = [
  "/",
  "/index.html",
  "/manifest.json",
  "/assets/app.css?v=37",
  "/assets/app.js?v=37",
  "/assets/js/analytics.js?v=37",
  "/assets/js/curve.js?v=37",
  "/assets/js/dialogs.js?v=37",
  "/assets/js/help.js?v=37",
  "/assets/js/hydraulics.js?v=37",
  "/assets/js/live.js?v=37",
  "/assets/js/push.js?v=37",
  "/assets/js/schedule.js?v=37",
  "/assets/js/state.js?v=37",
  "/assets/js/theme.js?v=37",
  "/assets/theme-init.js?v=37",
  "/assets/vendor/uPlot.min.css",
  "/assets/vendor/uPlot.iife.min.js",
  "/assets/icons/weishaupt-flame.svg",
  "/assets/icons/apple-touch-icon.png",
  "/assets/icons/icon-192.png",
  "/assets/icons/icon-512.png",
  "/assets/icons/icon-maskable-512.png",
  "/assets/icons/favicon-16x16.png",
  "/assets/icons/favicon-32x32.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") {
    return;
  }
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith("/api/")) {
    return;
  }
  event.respondWith(
    fetch(event.request)
      .then((networkResponse) => {
        if (networkResponse && networkResponse.status === 200 && networkResponse.type === "basic") {
          const copy = networkResponse.clone();
          event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy)));
        }
        return networkResponse;
      })
      .catch(async () => {
        const cached = await caches.match(event.request, { ignoreSearch: true });
        if (cached) {
          return cached;
        }
        if (event.request.mode === "navigate") {
          const fallback = await caches.match("/index.html", { ignoreSearch: true });
          if (fallback) {
            return fallback;
          }
        }
        return new Response("Offline", { status: 503, statusText: "Offline" });
      })
  );
});

self.addEventListener("push", (event) => {
  let payload = {
    title: "Weishaupt WTC Telemetry",
    body: "Status-Update empfangen.",
    tag: "wtc-telemetry",
    url: "/",
  };

  if (event.data) {
    try {
      payload = Object.assign(payload, event.data.json());
    } catch (e) {
      payload.body = event.data.text();
    }
  }

  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      tag: payload.tag || "wtc-telemetry",
      icon: "/assets/icons/apple-touch-icon.png",
      badge: "/assets/icons/favicon-32x32.png",
      data: { url: payload.url || "/" },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        if ("focus" in client) {
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});

