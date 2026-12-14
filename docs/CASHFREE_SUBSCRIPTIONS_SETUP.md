# Cashfree Subscriptions setup for Retail Mind

## Merchant readiness

Cashfree merchant onboarding, KYC, recurring-payment enablement and payout-bank verification must be completed by the legally responsible business owner or an adult authorised to operate the business. Use only accurate business and bank details. Do not use another person's identity or bank details without their authorization.

Ask Cashfree to enable Subscriptions / UPI AutoPay for the merchant account and to confirm that the selected mandate method supports the configured refundable authorization amount.

## AWS credential storage

The backend reads its allowlisted runtime configuration from AWS Systems Manager Parameter Store before importing the email and billing services. It does not read Cashfree credentials from Flutter, Amplify build variables or GitHub source.

For the existing staging environment, use this prefix:

`/retailmind/staging/`

Store these parameter names:

| Parameter | Type | Purpose |
|---|---|---|
| `EMAIL_PROVIDER` | String | `brevo` |
| `BREVO_API_KEY` | SecureString | Brevo server-side API key |
| `BREVO_SENDER_EMAIL` | String | Verified sender address |
| `BREVO_SENDER_NAME` | String | Sender display name |
| `CASHFREE_ENV` | String | `sandbox` until merchant production approval |
| `CASHFREE_APP_ID` | SecureString | Cashfree API App ID |
| `CASHFREE_SECRET_KEY` | SecureString | Cashfree API Secret Key |
| `CASHFREE_WEBHOOK_SECRET` | SecureString | Dedicated webhook signing secret |
| `CASHFREE_API_VERSION` | String | `2025-01-01` |
| `CASHFREE_AUTHORIZATION_AMOUNT` | String | Approved authorization amount in INR |
| `CASHFREE_SUBSCRIPTION_RETURN_URL` | String | HTTPS API Gateway return endpoint |
| `CASHFREE_SUBSCRIPTION_FRONTEND_RETURN_URL` | String | Approved HTTPS Amplify frontend URL receiving the return redirect |

The Elastic Beanstalk instance role needs narrowly scoped `ssm:GetParameter` permission for the parameters used by that environment. SecureString values are fetched with decryption enabled. The application logs parameter names only, never their values.

For a separate production Elastic Beanstalk environment, set `RETAIL_MIND_AWS_SSM_PREFIX=/retailmind/production/` and create a separate parameter set under that prefix. Do not point production at staging credentials.

## Sandbox verification

1. Have the authorized merchant operator obtain sandbox API credentials from Cashfree.
2. Store the sandbox App ID, Secret Key and dedicated webhook secret in the staging SSM parameters listed above. Keep `CASHFREE_ENV=sandbox`.
3. Deploy the backend from the `aws-staging` branch. The startup log should report the names of successfully loaded parameters, without printing values.
4. In Cashfree's sandbox dashboard, configure the Subscriptions webhook endpoint:

   `https://retailmind-api-staging.ap-southeast-2.elasticbeanstalk.com/api/billing/cashfree/webhook`

5. Subscribe to these events:
   - `SUBSCRIPTION_AUTH_STATUS`
   - `SUBSCRIPTION_STATUS_CHANGED`
   - `SUBSCRIPTION_PAYMENT_SUCCESS`
   - `SUBSCRIPTION_PAYMENT_FAILED`
   - `SUBSCRIPTION_PAYMENT_CANCELLED`

6. From the Retail Mind Android app, sign in as an OWNER, open Plans, and initiate a sandbox Basic, Pro or Business subscription.
7. Confirm the mandate authorization webhook is accepted but the paid plan remains pending. A signed `SUBSCRIPTION_PAYMENT_SUCCESS` with `payment_type: "AUTH"` records mandate authorization only. Only a signed `SUBSCRIPTION_PAYMENT_SUCCESS` with `payment_type: "CHARGE"`, a payment ID, the exact expected plan amount and matching currency may activate paid entitlements.
8. Verify that missing payment evidence, a mismatched amount, an invalid signature, or a duplicate webhook cannot activate or double-record a plan.
9. Verify renewals, failed renewals, the configured grace period, cancellation, plan changes and paid-through dates.

Cashfree's webhook API version must match the backend configuration (`CASHFREE_API_VERSION=2025-01-01`).

For `PERIODIC` plans, Cashfree also exposes the optional `subscription_first_charge_time` field. It controls when the first plan charge is scheduled after authorisation. Retail Mind currently leaves this field unset; confirm the provider's default first-charge schedule and the intended billing start date in sandbox before production. Do not assume the refundable authorisation date is the first paid billing date.


**Important: `SUBSCRIPTION_PAYMENT_SUCCESS` may describe two distinct payment types:**
- `payment_type: "AUTH"` is the refundable mandate authorisation. Retail Mind records the mandate status only; it does not create a plan-payment record, start a paid period, or grant paid features.
- `payment_type: "CHARGE"` is the actual subscription charge. Retail Mind requires a non-empty Cashfree payment ID, the exact plan amount and the expected currency before recording the payment and activating the paid period.
- Missing or unknown payment types, incorrect amounts, and currency mismatches do not activate paid access.

The refundable authorization amount is separate from the plan payment. Authorization alone must never grant paid features. The backend sets `authorization_amount_refund=true`; do not proceed until Cashfree confirms that this behavior is enabled for the merchant's selected mandate method.

## Production go-live checklist

Only after sandbox tests pass and Cashfree has approved the merchant for live Subscriptions / UPI AutoPay:

1. The authorized merchant operator obtains the production App ID, Secret Key and separate webhook signing secret from Cashfree.
2. Create the production SSM parameters under `/retailmind/production/`. Set `CASHFREE_ENV=production`.
3. Configure the production Elastic Beanstalk environment with `RETAIL_MIND_AWS_SSM_PREFIX=/retailmind/production/`, and grant its instance role read access only to that prefix's required parameter ARNs.
4. Register the production webhook endpoint in Cashfree and subscribe to the same subscription events.
5. Confirm the production frontend points to the intended production backend, not the staging-only API Gateway or staging Elastic Beanstalk hostname.
6. Run a controlled live subscription with the authorized business operator's consent. Verify the exact payment amount, signed webhook, payment record, renewal, cancellation and refund behavior before opening checkout to customers.

Never treat a Flutter SDK callback or browser redirect as proof of payment. Cashfree's signed webhook and the backend's amount and payment-ID checks are the source of truth for paid-plan activation.

## Email OTP

Email OTP delivery is server-side through Brevo. The backend loads `EMAIL_PROVIDER`, `BREVO_API_KEY`, `BREVO_SENDER_EMAIL` and `BREVO_SENDER_NAME` from the same AWS SSM prefix before importing the notification service. Keep the sender verified in Brevo. Do not add an SMTP password or API key to the Flutter app.
