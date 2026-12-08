# Deployment Guide

## Overview
This project is a Django backend intended to run behind HTTPS with static files served by WhiteNoise and media stored either locally (dev) or on S3-compatible storage (Cloudflare R2 in current settings).

## 1. Required Environment Configuration

At minimum for production startup:
- `DEBUG=False`
- `SECRET_KEY=<strong random key>`

Strongly recommended:
- `ENFORCE_STRONG_SECRET_KEY=True`
- SSL/cookie/HSTS env values aligned with your domain and proxy setup.

### Core Environment Variables
Set values for the variables used by settings and integrations:

- App/runtime:
  - `APP_ENV`, `RENDER_ENVIRONMENT`, `DJANGO_ADMIN_URL`
- Security:
  - `SECRET_KEY`, `ENFORCE_STRONG_SECRET_KEY`
  - `SECURE_SSL_REDIRECT`, `SECURE_HSTS_SECONDS`, `SECURE_HSTS_INCLUDE_SUBDOMAINS`, `SECURE_HSTS_PRELOAD`
  - `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SESSION_COOKIE_SAMESITE`, `CSRF_COOKIE_SAMESITE`
- Caching/throttling:
  - `CACHE_REDIS_URL` or `REDIS_URL`
  - `REQUIRE_SHARED_THROTTLE_CACHE`
  - `THROTTLE_FAIL_OPEN`
- Auth cookie mode (if enabled):
  - `JWT_USE_HTTPONLY_COOKIES`, `JWT_COOKIE_SECURE`, `JWT_COOKIE_SAMESITE`, `JWT_COOKIE_DOMAIN`
  - `JWT_COOKIE_CSRF_PROTECTION`, `JWT_CSRF_COOKIE_NAME`, `JWT_CSRF_HEADER_NAME`
- Storage:
  - `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `R2_ENDPOINT_URL`
  - `R2_PRIVATE_BUCKET_NAME`, `R2_PRIVATE_ACCESS_KEY_ID`, `R2_PRIVATE_SECRET_ACCESS_KEY`
  - `R2_CUSTOM_DOMAIN`
- Email:
  - `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`
  - `DEFAULT_FROM_EMAIL`
  - `LICENSING_FROM_EMAIL` (optional, falls back to `DEFAULT_FROM_EMAIL`)
  - `LICENSOR_CONTACT_EMAIL` (optional, falls back to `LICENSING_FROM_EMAIL`)
  - `REALESTATE_NOTIFICATION_EMAIL` (defaults to `shoots@openeire.ie`)
  - `REALESTATE_REPLY_TO_EMAIL` (defaults to `shoots@openeire.ie`)
  - `BUSINESS_DISPLAY_NAME` (defaults to `OpenÉire Studios`)
  - `BUSINESS_SIGNATORY_NAME` (defaults to `Gerry Deely`; private legal documents only)
  - `SHOW_SIGNATORY_ON_LEGAL_DOCUMENTS` (defaults to `true`)
  - `BUSINESS_ADDRESS`, `BUSINESS_EMAIL`, `BUSINESS_PHONE`
  - `BUSINESS_REGISTRATION_NUMBER`
  - `REALESTATE_STRIPE_INVOICE_DUE_DAYS` (defaults to `7`)

`BUSINESS_LEGAL_NAME` is reserved private configuration and is not rendered by
customer documents. Enabling legal-name output requires a separate, explicitly
approved document policy after accountant/legal confirmation.
  - `REALESTATE_ADMIN_BASE_URL` (optional; used to build absolute admin links in internal enquiry emails)
  - `LICENCE_ADMIN_NOTIFICATION_RECIPIENTS`
  - `BREVO_ENABLED`
  - `BREVO_API_KEY`
  - `BREVO_NEWSLETTER_LIST_ID`
  - `BREVO_REAL_ESTATE_LIST_ID` (optional: a distinct Brevo list for real-estate tips; if absent or equal to the print list, tips sign-ups stay local and can be pushed later with `sync_newsletter_subscribers_to_brevo`)
  - `BREVO_CONNECT_TIMEOUT_SECONDS` (optional)
  - `BREVO_READ_TIMEOUT_SECONDS` (optional)
- Newsletter rollout: apply the API migration and confirm the API is live before enabling the
  property-tips frontend. Configure automations by list membership, not the shared Brevo
  contact's source attribute. Disable the frontend popup first if rolling back the feature.
  Keep the migrated API/schema to preserve independent opt-ins; the old API assumes one row
  per email and must not be redeployed after an email has subscribed to both audiences.
- For a pre-release browser test, set `NEWSLETTER_PREVIEW_ORIGIN` on the API service to the
  exact HTTPS preview origin, without a path or trailing slash (for PR #240:
  `https://openeire-next-pr-240.onrender.com`). This grants browser access only for POST
  to the public newsletter signup, not for the rest of the API, and leaves the production
  frontend origin unchanged. Keep it unset outside the test window; remove the variable
  and redeploy after verifying the preview sign-up and Brevo list/automation.
- Stripe:
  - `STRIPE_PUBLIC_KEY`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`
- Launch welcome discount:
  - `WELCOME_DISCOUNT_ENABLED`
  - `WELCOME_DISCOUNT_CODE` (defaults to `WELCOME10`)
  - `WELCOME_DISCOUNT_PERCENT` (defaults to `10`)
- Prodigi:
  - `PRODIGI_API_KEY`, `PRODIGI_SANDBOX`, `SITE_URL`
  - `PRODIGI_CALLBACK_BASE_URL`
  - `PRODIGI_CALLBACK_TOKEN` (recommended; appended to the callback URL automatically when set)
  - The backend sends the callback destination per order using Prodigi's `callbackUrl` payload field. This is not a separate dashboard-only webhook configured in this codebase.
  - `SITE_URL` is a fallback only. In production, physical print assets should resolve through the private storage backend so Prodigi receives a short-lived signed URL instead of a permanent public media URL.
- Internal worker:
  - `AI_WORKER_SECRET` (+ optional IP allowlist vars)

If a variable is not set in code defaults and your environment requires it, treat it as `Configuration Required`.

## 2. Database Setup

Authentication uses Simple JWT's blacklist tables. Run `python manage.py migrate
--noinput` in the release/pre-deploy phase before serving the new application.
Access tokens expire after 20 minutes; refresh tokens rotate and the previous
refresh token is revoked. Run `python manage.py flushexpiredtokens` daily as
database housekeeping (it removes only expired token records).

Current `settings.py` uses SQLite:
- Engine: `django.db.backends.sqlite3`
- File: `db.sqlite3`

For production relational DB (e.g., PostgreSQL):
- `Configuration Required` in `settings.py` to read external DB connection settings.
- CI already provisions PostgreSQL service, but application runtime config is not switched automatically.

## 3. Redis and Throttling Setup

The app supports a shared Redis cache via Django cache backend:
- Configure `CACHE_REDIS_URL` (or `REDIS_URL`).
- Set `REQUIRE_SHARED_THROTTLE_CACHE=True` in non-debug environments to prevent accidental local-memory throttling.
- Throttle state uses cache alias `throttle` (`THROTTLE_CACHE_ALIAS`).

Without Redis:
- Cache falls back to local-memory backend (per-process counters), unless shared cache is required.

## 4. Celery Setup

Celery tasks/config are not present in this repository.
- Celery worker/beat deployment is `Configuration Required` if async task queueing is added later.
- Current async-like workflow for AI drafts uses internal protected HTTP endpoints instead.

## 5. Build and Release Steps

Observed from `build.sh`:
```bash
pip install -r requirements.txt
python manage.py collectstatic --no-input
```

Database migrations run in Render's pre-deploy command with
`python manage.py migrate --noinput`, never during the image build.

Recommended release sequence:
1. Deploy code + environment variables.
2. Run `python manage.py check`.
3. Run `python manage.py migrate --noinput`.
4. Run `python manage.py collectstatic --no-input`.
5. Start/restart app process.

## 6. Static and Media Configuration

Static:
- Served via WhiteNoise.
- `STATIC_ROOT=staticfiles`.

Media:
- Debug/test: local filesystem (`MEDIA_ROOT`).
- Non-debug: S3-compatible storage backend through `django-storages`.
- Private digital assets use custom `PrivateAssetStorage` and separate private bucket settings.
- Prodigi print fulfillment prefers the storage backend URL for private `high_res_file` assets. With private R2 configured correctly, this should produce a temporary signed URL that Prodigi can fetch without exposing the original file publicly.

## 7. Deployment Platform Notes (Render)

This repository is compatible with Render-style deployment (environment-driven settings).
- Set all production env vars in Render dashboard (not in committed `.env`).
- Ensure Redis service URL is injected to `CACHE_REDIS_URL`/`REDIS_URL`.
- Configure HTTPS and trusted host/origin envs for frontend domain(s).

## 8. Post-Deploy Validation Checklist
- `GET /api/home/testimonials/` returns `200`.
- `POST /api/home/newsletter-signup/` saves a subscriber locally whether or not Brevo is enabled.
- If Brevo is enabled, confirm new subscribers show `brevo_sync_status=synced` in Django admin.
- `POST /api/real-estate/enquiries/` returns `201`, creates a `RealEstateEnquiry`, and sends both emails.
- Auth login/refresh flow works in your selected mode (header token and/or cookie mode).
- Throttled public endpoints enforce expected `429` behavior across multiple instances.
- `POST /api/checkout/validate-discount/` accepts `WELCOME10` only for eligible physical print carts.
- `POST /api/checkout/create-payment-intent/` stores `discount_code` / `discount_amount` in Stripe metadata and returns the discounted total.
- Stripe webhook endpoint receives signed events successfully.
- Order flow creates order records and sends confirmation email.
- Prodigi callback endpoint is reachable at `/api/checkout/prodigi/callback/` from the public backend origin.
- If callback protection is enabled, confirm the generated Prodigi callback URL includes the expected `token` query parameter.
- License delivery token downloads expire/one-time-use behavior works.

### Scheduled Prodigi shipment sync fallback
Keep the existing Prodigi callback enabled, but add a scheduled fallback so missed callbacks do not block shipping emails.

Manual run from Render Shell:
- `python manage.py sync_prodigi_shipments`
- optional lookback override: `python manage.py sync_prodigi_shipments --days 90`

Recommended Render schedule:
- Use a Render Cron Job or equivalent scheduled task.
- Command: `python manage.py sync_prodigi_shipments`
- Frequency: every 30 to 60 minutes

What to verify in Render:
- The web service still receives normal requests and, when available, Prodigi callbacks at `/api/checkout/prodigi/callback/`
- Scheduled job logs show:
  - candidate count
  - per-order `order_number`
  - `prodigi_order_id`
  - old/new `prodigi_status`
  - whether the shipping email was sent or skipped

Sandbox verification steps:
1. Place a physical sandbox order and confirm the local order has a `prodigi_order_id`.
2. Let the Prodigi sandbox order move to shipped/dispatched.
3. If no callback arrives, open Render Shell and run `python manage.py sync_prodigi_shipments`.
4. In Django admin, confirm the order now shows:
   - updated `prodigi_status`
   - updated `prodigi_shipments`
   - `prodigi_last_polled_at`
   - `tracking_email_sent_at`
5. Confirm the customer receives the shipping/dispatched email exactly once.

## 9. Newsletter Backfill to Brevo

Manual run from Render Shell:
- `python manage.py sync_newsletter_subscribers_to_brevo`
- preview only: `python manage.py sync_newsletter_subscribers_to_brevo --dry-run`

Behavior:
- Local subscribers remain the source of truth.
- Only subscribers not yet marked `synced` are retried.
- Duplicate contacts already present in Brevo are treated as already synced.

## 10. Launch Discount Notes

- `WELCOME10` is validated and applied by the backend only.
- The discount applies to physical art print variants only.
- Shipping, digital downloads, commercial licences, and unrelated future services are excluded.
- One successful paid order is allowed per normalized email address.

## 11. Real Estate Enquiry Launch Steps

1. Run migrations:
   - `python manage.py migrate --noinput`
2. Configure Render env vars:
   - `REALESTATE_NOTIFICATION_EMAIL=shoots@openeire.ie`
   - `REALESTATE_REPLY_TO_EMAIL=shoots@openeire.ie`
3. Submit one test enquiry to:
   - `POST /api/real-estate/enquiries/`
4. Verify:
   - the enquiry appears in Django admin
   - the internal notification arrives at `shoots@openeire.ie`
   - the client confirmation email is sent with `Reply-To: shoots@openeire.ie`
