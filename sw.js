/* IPTV service worker: offline app shell only.
 *
 * Static assets are cache-first. Data files (channels.json, playlists,
 * EPG, reports) are network-first with a cache fallback so fresh automated
 * data wins when online. Third-party stream URLs are never intercepted or
 * cached (only same-origin GET requests are handled).
 */
var SHELL_CACHE = "iptv-shell-v3";
var DATA_CACHE = "iptv-data-v3";

var SHELL_ASSETS = [
  "./",
  "index.html",
  "player.html",
  "404.html",
  "assets/css/style.css",
  "assets/js/channels.js",
  "assets/js/verify.js",
  "assets/js/app.js",
  "assets/js/player.js",
  "assets/js/guide.js",
  "assets/js/playlists.js",
  "assets/manifest.webmanifest",
  "assets/icons/favicon.svg",
  "assets/icons/icon-192.png",
  "assets/icons/icon-512.png",
  "assets/icons/apple-touch-icon.png"
];

var DATA_PATHS = [
  "channels.json",
  "playlist.m3u",
  "playlist-all.m3u",
  "epg.xml",
  "data/catalog.json",
  "data/epg.json",
  "data/sources.json",
  "reports/stream-status.json",
  "reports/health-report.json",
  "reports/epg-report.json"
];

function isDataRequest(url) {
  return DATA_PATHS.some(function (path) {
    return url.pathname.endsWith("/" + path) || url.pathname === "/" + path;
  });
}

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(SHELL_CACHE).then(function (cache) {
      return cache.addAll(SHELL_ASSETS);
    }).then(function () {
      return self.skipWaiting();
    })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys.filter(function (key) {
          return key !== SHELL_CACHE && key !== DATA_CACHE;
        }).map(function (key) {
          return caches.delete(key);
        })
      );
    }).then(function () {
      return self.clients.claim();
    })
  );
});

self.addEventListener("fetch", function (event) {
  var request = event.request;
  if (request.method !== "GET") return;

  var url;
  try {
    url = new URL(request.url);
  } catch (err) {
    return;
  }
  if (url.origin !== self.location.origin) return; // never proxy/cache streams or CDNs

  if (isDataRequest(url) || request.mode === "navigate") {
    event.respondWith(
      fetch(request).then(function (response) {
        if (response && response.ok) {
          var copy = response.clone();
          caches.open(DATA_CACHE).then(function (cache) {
            cache.put(request, copy);
          });
        }
        return response;
      }).catch(function () {
        return caches.match(request).then(function (cached) {
          return cached || caches.match("index.html");
        });
      })
    );
    return;
  }

  event.respondWith(
    caches.match(request).then(function (cached) {
      if (cached) return cached;
      return fetch(request).then(function (response) {
        if (response && response.ok) {
          var copy = response.clone();
          caches.open(SHELL_CACHE).then(function (cache) {
            cache.put(request, copy);
          });
        }
        return response;
      });
    })
  );
});
