# Staff Sales & Individual Cashier Billing

This module gives each staff member a separate cashier identity. The owner provisions a worker and sets a billing PIN; the worker verifies that PIN before opening the cashier screen. Invoices are attributed by the backend from the verified session, never from a client-supplied worker ID.

## Identity and credentials

- Reuse the existing shop-scoped `Worker` row.
- Keep the attendance PIN separate from the cashier billing PIN. The attendance PIN is exactly four digits and unique per worker within a shop; the billing PIN remains a separate 6–8 digit bcrypt-hashed credential.
- Billing uses a separate bcrypt-hashed 6–8 digit PIN.
- No public worker registration is provided. Only the authenticated owner can enable, reset, disable, deactivate, or reactivate billing access.
- A cashier access token lasts 8 hours and is accepted only on the explicitly supported staff-sales/catalog and invoice write routes. It is not an OWNER or generic WORKER JWT.
- The login response also includes a 7-day `offline_attribution_token`. This separate proof can only be used at `POST /api/staff-sales/offline-sync` to attribute queued invoices to the original worker. It cannot access catalogues, reports, payments, or other API routes.
- Both token types are bound to a database session row and worker auth version. PIN reset, disable, deactivation, and server-side logout revoke that session and its offline proof.

## Owner endpoints

All owner endpoints require the normal owner bearer token.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/staff-sales/workers` | Shop worker roster and `billing_enabled` status |
| PUT | `/api/staff-sales/workers/{worker_id}/billing-pin` | Set/reset a billing PIN; revokes previous sessions |
| DELETE | `/api/staff-sales/workers/{worker_id}/billing-pin` | Disable billing access and revoke sessions |
| POST | `/api/staff-sales/workers/{worker_id}/deactivate` | Deactivate worker and revoke access |
| POST | `/api/staff-sales/workers/{worker_id}/reactivate` | Reactivate worker; owner must set a billing PIN again |
| GET | `/api/staff-sales/leaderboard?days=7` | Owner's verified staff ranking |
| GET | `/api/staff-sales/leaderboard?start_date=2026-12-01&end_date=2026-12-16` | Ranking for an explicit date range |
| GET | `/api/staff-sales/workers/{worker_id}/products?days=30` | Products sold by one worker |

Create the Worker record using the owner-only `POST /api/attendance/workers` endpoint first. Worker creation requires a salary greater than zero and a unique four-digit attendance PIN within that shop. The same validation is enforced by the legacy `POST /workers` route and worker PIN reset/update routes. An inactive/deleted worker has its attendance PIN and billing credentials cleared; historical attendance, payroll and sales records remain. Then enable billing using:

```http
PUT /api/staff-sales/workers/42/billing-pin
Authorization: Bearer <owner_access_token>
Content-Type: application/json

{"pin":"638251"}
```

The PIN is never returned from the API.

## Worker login and session

```http
POST /api/staff-sales/login
Content-Type: application/json

{
  "worker_id": 42,
  "pin": "638251",
  "device_id": "cash-counter-tablet-1"
}
```

Successful login returns `access_token`, `expires_at`, public worker details, and:
- `offline_attribution_token`
- `offline_attribution_expires_at`
- `offline_attribution_valid_days` (7)

Keep the two tokens in separate secure-storage keys. Never use the offline proof as the normal API bearer.

Worker session endpoints:

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/staff-sales/me` | Current cashier identity |
| POST | `/api/staff-sales/logout` | Revoke current session (also revokes its offline proof) |
| GET | `/api/staff-sales/me/summary?days=7` | Own bills, sales, units and average bill |
| GET | `/api/staff-sales/me/invoices?limit=50` | Own invoice summaries |
| GET | `/api/staff-sales/catalog/products?search=rice&skip=0&limit=100` | Shop-scoped product/price/stock catalogue |
| GET | `/api/staff-sales/catalog/customers?search=9876&limit=50` | Shop-scoped customer name/phone lookup |

The cashier product response includes `id`, `product_name`, `sku`, `category`, `unit`, `unit_price`, `current_stock`, and `is_active`. It deliberately omits purchase cost. A barcode scanner can use the scanned code as the `search` parameter; the backend searches the SKU field as well as product name.

The customer response includes only `id`, `customer_name`, and `phone`; it does not expose email, address, or credit-limit details.

## Creating and syncing invoices

For an online cashier session, use the existing:

```http
POST /api/invoices/create
Authorization: Bearer <worker_access_token>
Content-Type: application/json
```

For a queued/offline invoice, sync using the original login's offline attribution proof:

```http
POST /api/staff-sales/offline-sync
Authorization: Bearer <offline_attribution_token>
Content-Type: application/json
```

The JSON body is the same invoice payload used by `POST /api/invoices/sync`. Example:

```json
{
  "invoice_number": "BILL-0105",
  "offline_id": "c0be0f35-8d33-4fe1-85d5-49bf4b052ed3",
  "customer_name": "Walk-in Customer",
  "customer_phone": "9876543210",
  "total_amount": 240.00,
  "paid_amount": 240.00,
  "tax": 0,
  "payment_status": "PAID",
  "is_borrow": false,
  "payment_method": "CASH",
  "invoice_date": "2026-12-16",
  "sale_timestamp": "2026-12-16T14:35:00+05:30",
  "line_items": [
    {
      "product_id": 12,
      "product_name": "Rice 5kg",
      "quantity": 2,
      "unit_price": 120.00,
      "discount_amount": 0,
      "stock_tracked": true
    }
  ]
}
```

Do not send `sold_by_worker_id`. The backend assigns:
- `sold_by_worker_id` from the verified cashier session.
- `seller_attribution_source=AUTHENTICATED_WORKER` for cashier sales.
- `seller_attribution_source=OWNER` for owner-created sales.

Legacy records whose source marker is missing are not retroactively trusted. They appear in the owner's unattributed total.

### Offline queue rules

1. At invoice creation time, save the original `offline_attribution_token` alongside that invoice's local queue record. Do not save only a worker ID.
2. When the network returns, submit each queued invoice to `/api/staff-sales/offline-sync` with that saved proof in its Authorization header.
3. The access token lasts 8 hours; the offline proof lasts up to 7 days. It is a sync-only credential, not general API access.
4. The proof is revoked when its server session is explicitly logged out, its PIN is reset/disabled, or the worker is deactivated. Therefore, block normal logout/worker-switching while there are pending invoices whenever online; sync pending bills first.
5. If a device is offline with pending invoices, retain each invoice and its proof securely until sync succeeds or the proof expires. Never rewrite an invoice's seller to whoever is currently signed in.
6. After 7 days, or after a session has been revoked, do not silently reassign the sale. Show a reconciliation-required state for the owner.

## Payments

Cashiers can use the billing endpoints with their 8-hour access token:

- `POST /api/invoices/payments` to record an owner-reported collection against an invoice.
- `PUT /api/invoices/update_payment` to update the paid amount without reducing previous receipts.
- `POST /api/invoices/payment-intents` with `{"invoice_id":123}` to request a bill-bound UPI intent.

Use canonical payment method values `CASH`, `ONLINE`, `CARD`, `TRANSFER`, or `CHEQUE`. The API treats cashier-entered receipts as owner-reported. Only a signed provider webhook can mark UPI provider-verified. Do not label a UPI receipt verified merely because the UPI app returned to Retail Mind or an SMS/notification was received.

## Performance definitions

The owner leaderboard is ranked by total invoice value after discounts. It also returns bill count, average bill value, total item quantity, and unique products. Draft and cancelled invoices are excluded; online-order invoices count only when recognized as delivered sales.

Only invoices with `seller_attribution_source=AUTHENTICATED_WORKER` count toward a worker. Owner-created, legacy self-attributed, and otherwise unverified invoices are grouped as `unattributed`. Older records are not guessed or reassigned.

## Error handling

- `401`: invalid/expired/revoked session or wrong worker PIN. Return to the worker PIN screen.
- `403`: cashier token was used on an unsupported owner/general endpoint, or the shop is read-only. Do not retry with a different role token.
- `429`: PIN lockout/rate limit. Tell the worker to ask the owner if access remains locked.
- `404`: worker/product/customer/invoice no longer exists in this shop.
- `409`: invoice number/offline ID conflict or a business-state conflict; preserve the local invoice and show a reconciliation warning.
- `503`: backend/database temporarily unavailable; preserve and retry queued writes using the same offline ID.

## Important frontend boundary

The cashier app is not an owner app with a different name. Keep the owner token and cashier token in separate storage and networking contexts. Do not expose owner analytics, salary, worker management, purchase cost, customer email/address, or unrelated ERP routes to the cashier screen. The backend remains the authorization boundary; hiding buttons in Flutter is not security.
