/* ============================================
   SFAAM NEWS V6 - Service Worker
   Offline Support + Push Notifications
   ============================================ */
const CACHE_NAME = 'sfaam-v6';
const STATIC_ASSETS = [
  '/',
  '/static/css/style.css',
  '/static/js/app.js',
  '/static/js/config.js',
  '/static/logo.png',
  '/static/images/placeholder.jpg',
  '/static/index.html',
  '/static/article.html',
  '/static/search.html',
  '/static/about.html',
  '/static/contact.html',
  '/static/world-news.html',
  '/static/usa-news.html',
  '/static/uk-news.html',
  '/static/pakistan-news.html',
  '/static/india-news.html'
];

// Install: Cache static assets
self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(STATIC_ASSETS))
      .then(() => self.skipWaiting())
      .catch(err => console.log('[SW] Cache install error:', err))
  );
});

// Activate: Clean old caches
self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(
        keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

// Fetch: Cache-first strategy for static, network-first for API
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;

  const url = new URL(e.request.url);

  // API calls: Network only, no caching
  if (url.pathname.startsWith('/api/')) {
    return;
  }

  // Static assets: Cache first, then network
  e.respondWith(
    caches.match(e.request).then(cached => {
      if (cached) return cached;

      return fetch(e.request).then(res => {
        if (res.ok && res.type === 'basic') {
          const clone = res.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(e.request, clone));
        }
        return res;
      }).catch(() => {
        // Offline fallback
        if (e.request.mode === 'navigate') {
          return caches.match('/static/index.html');
        }
        return new Response('Offline', { status: 503 });
      });
    })
  );
});

// Push Notifications
self.addEventListener('push', e => {
  const data = e.data?.json() || {};
  e.waitUntil(
    self.registration.showNotification(data.title || 'SFAAM NEWS', {
      body: data.body || 'Breaking news update',
      icon: '/static/logo.png',
      badge: '/static/logo.png',
      data: { url: data.url || '/' },
      tag: data.tag || 'breaking-news',
      requireInteraction: false
    })
  );
});

// Notification click
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = e.notification.data?.url || '/';
  e.waitUntil(clients.openWindow(url));
});
