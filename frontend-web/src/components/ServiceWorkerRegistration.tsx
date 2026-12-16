'use client';

import { useEffect } from 'react';

export default function ServiceWorkerRegistration() {
  useEffect(() => {
    if (process.env.NODE_ENV !== 'production') return;
    if (!('serviceWorker' in navigator)) return;

    // This worker enables installability and promptly replaces the old
    // next-pwa/Workbox worker. It deliberately does not cache requests,
    // authenticated pages, checkout responses, or customer data.
    void navigator.serviceWorker.register('/retail-mind-customer-v3.js', {
      scope: '/',
    }).catch(() => {
      // The site remains fully usable when service workers are unavailable.
    });
  }, []);

  return null;
}
