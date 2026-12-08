import { readFileSync } from 'node:fs';

function read(path) {
  return readFileSync(new URL(path, import.meta.url), 'utf8');
}

const trackingPage = read('../src/app/orders/[orderId]/page.tsx');
if (!trackingPage.includes('${API_BASE}/store/order/${encodeURIComponent(orderId)}/track')) {
  throw new Error('Order tracking must call /store/order/{order_id}/track.');
}
if (trackingPage.includes('/store/orders/${orderId}')) {
  throw new Error('Obsolete /store/orders/{id} order tracking endpoint remains.');
}
if (trackingPage.includes('Total Paid') || trackingPage.includes('Paid via {order.payment_method.toUpperCase()}')) {
  throw new Error('Order tracking must not label unpaid COD orders as paid.');
}

const aiProxy = read('../src/app/api/ai-shopping/route.ts');
if (aiProxy.includes('retail-mind-hpx3.onrender.com')) {
  throw new Error('AI proxy contains an obsolete backend hostname.');
}
const seo = read('../src/lib/seo.ts');
if (seo.includes('retail-mind-1.onrender.com')) {
  throw new Error('SEO defaults contain an obsolete customer website hostname.');
}
const capacitor = read('../capacitor.config.ts');
if (capacitor.includes('retail-mind-1.onrender.com')) {
  throw new Error('Capacitor defaults contain an obsolete customer website hostname.');
}

console.log('Customer web API and deployment contracts are valid.');
