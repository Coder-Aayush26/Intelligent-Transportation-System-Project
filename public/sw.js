/**
 * ITS Service Worker (sw.js)
 * Handles background Web Push notifications and lockscreen action buttons.
 */

const SW_DB_NAME = 'its-sw-auth';
const SW_STORE_NAME = 'session';

function openSwDb() {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('IndexedDB unavailable'));
      return;
    }
    const req = indexedDB.open(SW_DB_NAME, 1);
    req.onupgradeneeded = () => {
      if (!req.result.objectStoreNames.contains(SW_STORE_NAME)) {
        req.result.createObjectStore(SW_STORE_NAME);
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function setSwToken(token) {
  try {
    const db = await openSwDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(SW_STORE_NAME, 'readwrite');
      const store = tx.objectStore(SW_STORE_NAME);
      if (token) store.put(token, 'token');
      else store.delete('token');
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // ignore storage errors
  }
}

async function getSwToken() {
  try {
    const db = await openSwDb();
    return await new Promise((resolve) => {
      const tx = db.transaction(SW_STORE_NAME, 'readonly');
      const req = tx.objectStore(SW_STORE_NAME).get('token');
      req.onsuccess = () => resolve(req.result || null);
      req.onerror = () => resolve(null);
    });
  } catch {
    return null;
  }
}

const SHELL_CACHE = 'its-shell-v1';
const TILE_CACHE = 'its-tiles-v1';
const SHELL_PRECACHE_URLS = ['/', '/index.html'];

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'ITS_AUTH_TOKEN') {
    event.waitUntil(setSwToken(event.data.token || null));
  }
});

self.addEventListener('install', (event) => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_PRECACHE_URLS).catch(() => {}))
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      await Promise.all(
        keys
          .filter((key) => key.startsWith('its-') && key !== SHELL_CACHE && key !== TILE_CACHE)
          .map((key) => caches.delete(key))
      );
      await self.clients.claim();
    })()
  );
});

function isMapTileRequest(url) {
  return (
    url.hostname.includes('tile.openstreetmap.org') ||
    url.hostname.includes('basemaps.cartocdn.com') ||
    url.hostname.includes('arcgisonline.com')
  );
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  let url;
  try {
    url = new URL(request.url);
  } catch {
    return;
  }

  if (url.protocol !== 'http:' && url.protocol !== 'https:') return;

  // Never intercept live backend API, realtime streams, or media uploads
  if (
    url.pathname.startsWith('/api/') ||
    url.hostname.includes('cloudinary.com') ||
    url.hostname.includes('router.project-osrm.org') ||
    url.hostname.includes('routing.openstreetmap.de')
  ) {
    return;
  }

  // Map tile caching: serve cached tiles immediately and refresh in background
  if (isMapTileRequest(url)) {
    event.respondWith(
      caches.open(TILE_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        const networkPromise = fetch(request)
          .then((res) => {
            if (res && (res.status === 200 || res.type === 'opaque')) {
              cache.put(request, res.clone()).catch(() => {});
            }
            return res;
          })
          .catch(() => null);
        return cached || (await networkPromise) || Response.error();
      })
    );
    return;
  }

  // Same-origin SPA navigation: network-first with cached shell fallback offline
  if (request.mode === 'navigate' && url.origin === self.location.origin) {
    event.respondWith(
      fetch(request)
        .then((res) => {
          if (res && res.status === 200) {
            const copy = res.clone();
            caches.open(SHELL_CACHE).then((c) => c.put(request, copy).catch(() => {}));
          }
          return res;
        })
        .catch(async () => {
          const cache = await caches.open(SHELL_CACHE);
          return (await cache.match('/index.html')) || (await cache.match('/')) || Response.error();
        })
    );
    return;
  }

  // Same-origin static assets: cache-first / background revalidate
  if (url.origin === self.location.origin) {
    event.respondWith(
      caches.open(SHELL_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        const fetchPromise = fetch(request)
          .then((res) => {
            if (res && res.status === 200) {
              cache.put(request, res.clone()).catch(() => {});
            }
            return res;
          })
          .catch(() => null);
        return cached || (await fetchPromise) || Response.error();
      })
    );
  }
});

self.addEventListener('sync', (event) => {
  if (event.tag === 'its-sync-reports') {
    event.waitUntil(
      self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
        clients.forEach((client) => {
          client.postMessage({ type: 'ITS_FLUSH_OFFLINE_QUEUE' });
        });
      })
    );
  }
});

/**
 * Push Event Listener
 * Displays native OS notification when encrypted push arrives from server.
 */
self.addEventListener('push', (event) => {
  let data = {
    title: '🚨 ITS Emergency Hazard Alert',
    body: 'A high-severity road incident has been reported near your area.',
    icon: '/vite.svg',
    badge: '/vite.svg',
    tag: 'its-incident-alert',
    data: {
      url: '/app/map',
      incidentId: null,
    },
    actions: [
      { action: 'confirm', title: 'Confirm Active' },
      { action: 'view', title: 'View on Map' },
    ],
    vibrate: [200, 100, 200, 100, 200],
  };

  if (event.data) {
    try {
      const payload = event.data.json();
      data = Object.assign(data, payload);
      if (payload.data) {
        data.data = Object.assign(data.data, payload.data);
      }
    } catch {
      data.body = event.data.text();
    }
  }

  const notificationOptions = {
    body: data.body,
    icon: data.icon || '/vite.svg',
    badge: data.badge || '/vite.svg',
    tag: data.tag || 'its-alert',
    data: data.data || {},
    actions: data.actions || [],
    vibrate: data.vibrate || [200, 100, 200, 100, 200],
    requireInteraction: true,
  };

  event.waitUntil(self.registration.showNotification(data.title, notificationOptions));
});

/**
 * Notification Click Listener
 * Handles button clicks ('confirm', 'view') and notification body clicks.
 */
self.addEventListener('notificationclick', (event) => {
  event.notification.close();

  const action = event.action;
  const notifData = event.notification.data || {};
  const incidentId = notifData.incidentId;
  const targetUrl = notifData.url || (incidentId ? `/app/incidents/${incidentId}` : '/app/map');

  // Case 1: Commuter tapped "Confirm Active" lockscreen action button
  if (action === 'confirm' && incidentId) {
    event.waitUntil(
      (async () => {
        try {
          const token = await getSwToken();
          const headers = { 'Content-Type': 'application/json' };
          if (token) {
            headers['Authorization'] = `Bearer ${token}`;
          }
          // Cast direct background verification vote to correct endpoint
          await fetch(`/api/incidents/${incidentId}/verify`, {
            method: 'POST',
            headers,
            body: JSON.stringify({
              verdict: 'confirm',
              user_lat: notifData.lat ?? null,
              user_lng: notifData.lng ?? null,
              comments: 'Verified directly via lockscreen push alert',
            }),
          });
        } catch (err) {
          console.warn('Background verification from SW failed:', err);
        }

        // Open/focus window to show confirmed incident
        return openOrFocusWindow(targetUrl);
      })()
    );
    return;
  }

  // Case 2: Commuter tapped "View on Map" or clicked the notification body
  event.waitUntil(openOrFocusWindow(targetUrl));
});

/**
 * Helper to focus existing app window or open a new one.
 */
async function openOrFocusWindow(url) {
  const windowClients = await self.clients.matchAll({
    type: 'window',
    includeUncontrolled: true,
  });

  for (const client of windowClients) {
    if ('focus' in client) {
      if (client.url && client.url.includes('/app/')) {
        client.navigate(url);
        return client.focus();
      }
    }
  }

  if (self.clients.openWindow) {
    return self.clients.openWindow(url);
  }
}

