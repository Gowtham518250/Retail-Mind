/* Retail Mind customer storefront worker v3.
 * Intentionally no fetch handler: do not cache authenticated, order, checkout,
 * or customer API responses. This worker only activates and removes the
 * previous Retail Mind Workbox cache namespace.
 */
const LEGACY_CACHE_PREFIX = 'retail-mind-customer-v2';

self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const cacheNames = await caches.keys();
    await Promise.all(
      cacheNames
        .filter((name) => name.startsWith(LEGACY_CACHE_PREFIX))
        .map((name) => caches.delete(name)),
    );
    await self.clients.claim();
  })());
});
