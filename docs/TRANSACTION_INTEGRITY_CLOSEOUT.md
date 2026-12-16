# Transaction integrity and daily closeout

This change adds backend support for a more trustworthy counter workflow. It is additive and must be deployed with the Alembic migration.

## Database migration

Run the normal migration step before deploying the new backend:

```bash
alembic upgrade head
```

Migration `069_transaction_integrity_closeout` adds invoice void metadata, payment provenance, and additional daily-report totals. Its downgrade intentionally preserves the new columns because they contain financial/audit evidence.

## Initial receipts are now ledger rows

When a manual invoice or offline-synced invoice is created with a non-zero `paid_amount`, the same database transaction now inserts a `Payment` row with a shop-scoped idempotency key. This prevents the invoice balance from diverging from its payment ledger on newly created bills.

The row is marked:

- `verification_status=OWNER_RECORDED` for receipts declared by the shop app/cashier.
- `verification_status=PROVIDER_VERIFIED` only when the signed payment-provider webhook accepts the exact intent, amount, destination, and transaction reference.

A client-supplied `source` or UPI notification cannot set provider verification. Historical payment rows are conservatively backfilled as owner-recorded unless their stored note matches the server-authored signed-webhook confirmation format.

## Daily closeout API

Authenticated endpoint:

```http
GET /api/reports/daily-close
GET /api/reports/daily-close?report_date=2026-12-16
```

The date uses the India business timezone (`Asia/Kolkata`). The response includes:

- Bill revenue and collection totals by cash, UPI, card, bank transfer, and cheque.
- UPI split into provider-verified and owner-reported amounts.
- Outstanding credit on invoices created on the selected date.
- `unmatched_receipts`: paid amounts not backed by Payment rows for those invoices.
- `payment_ledger_overage`: payment rows exceeding the invoice's paid amount.
- `reconciliation_status`: `REVIEW_REQUIRED` when a mismatch or owner-reported UPI remains.

The existing `GET /api/reports/daily` endpoint also accepts `report_date` and returns the same additional fields. The report is recalculated from the source ledgers on each request, so late offline syncs and payments become visible.

**This is a live reconciliation summary, not an immutable/finalized accounting close and not a bank-statement reconciliation.** A `BALANCED` result means the selected invoice/payment ledger checks pass; it does not independently prove cash in the till or bank settlement. The `profit_is_complete` flag remains false because unrecorded cost of goods sold is not included.

## Invoice voiding and audit history

The existing owner-only `DELETE /api/invoices/{invoice_id}` action now voids eligible unpaid invoices instead of physically deleting them.

- Online-order invoices remain controlled by the order cancellation/rejection workflow.
- Invoices with any Payment row or non-zero paid amount cannot be voided until the payment is reversed/reconciled.
- Stock is restored only from persisted outbound StockMovement rows, with a stable reversal key.
- The invoice, its line items, stock movements, expenses, and journal rows are retained.
- The invoice is marked `CANCELLED` with void metadata and an audit record; repeated requests are idempotent.
- Direct `PUT` attempts to set `CANCELLED` are rejected so callers cannot bypass the stock/audit flow.

Invoice note/status/due-date edits also write old/new snapshots to the audit log.

## Payment-provider rollout dependency

The signed normalized callback route already exists. To treat UPI as provider-verified in production, configure a strong `PAYMENT_VERIFICATION_WEBHOOK_SECRET` and complete a real bank/PSP adapter that:
1. Creates or maps a real bill-bound UPI intent.
2. Sends the provider transaction result to the normalized callback.
3. Signs the exact raw callback body with the configured secret.
4. Retries callbacks safely and validates amount, INR currency, destination VPA, intent reference, expiry, and unique provider transaction ID.

Do not mark a bill paid merely because the app returned from a UPI application or received an SMS/notification.

## Scope not included in this backend change

The keyboard-first scanner/counter interaction is Flutter UI work. This repository branch updates the invoice/payment API contract and tests but does not change the separate Flutter application. A real-shop pilot and PSP sandbox credentials are also still required before claiming production readiness.
