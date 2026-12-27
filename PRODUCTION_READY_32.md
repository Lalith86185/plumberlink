# NammaWork Production-Ready Audit — 32 + 16 prompts

Date: 27 Dec 2026. Scope: Django backend (`~/workspace/plumberlink`),
static customer frontend (`~/workspace/nammawork-static/index.html`),
PWA shells (`core/static/core/customer.js`, `pro.js`, `app.css`).
**Nothing deployed/pushed/uploaded. Changes are in the working tree only.**

## Payment change (owner instruction, 27 Dec 2026)

- **Razorpay removed completely**: `core/razorpay_api.py` deleted, its
  3 URLs removed, test-simulate endpoint removed, IFSC external lookup
  removed (format validation only), docs updated. Repo-wide grep for
  "razorpay" in code/UI/docs: **0 matches** (migrations excluded — none
  mentioned it).
- **Free UPI instead** (no gateway commission):
  1. Worker taps Request Online Payment → dynamic UPI QR /
     `upi://pay` intent, exact amount, order id as `tn`/`tr` reference
     (`core/payments.py: upi_qr_payload`, `create_online_payment`).
  2. Customer pays in any UPI app, submits UTR:
     `POST /api/v1/bookings/<ref>/submit-utr/` (customer phone must match
     booking, or assigned worker). Worker dues: same via
     `POST /api/v1/provider/pay-dues/submit-utr/`.
  3. Payment status becomes `utr_review` — **still pending**. Job cannot
     be Completed on a UTR claim alone (tested).
  4. Finance verifies UTR in the bank statement, then
     `POST /api/v1/admin/payments/<order_id>/verify-utr/`
     (`action=paid|rejected`, finance role, audit-logged). Only then:
     booking paid, worker earning (80% + materials, 20% commission)
     credited to wallet — same ledger logic as before. Duplicate UTR
     and duplicate verify are rejected/idempotent (tested).
  5. Optional auto-verify: signed webhook `POST /api/v1/payments/webhook/`
     (HMAC-SHA256 `X-Signature`) from the self-hosted open-source
     **UPI Gateway** (github.com/mynkdev-21/upi-gateway, Laravel 12/PHP/
     MySQL). Without `UPI_GATEWAY_WEBHOOK_SECRET` set, the webhook
     refuses every call (503, tested) — no fake verification, no default
     secret.
- **UPI ID not set yet**: owner's UPI ID is not on file and was not
  invented. Until set, QR uses `demo@invalid`, labelled TEST, no real
  money can be collected. Set it either way:
  - Render env `NAMMAWORK_UPI_ID=name@bank` (+ optional
    `NAMMAWORK_UPI_NAME`), or
  - Admin settings API `upi_id` / `upi_payee_name`
    (`PlatformSettings`, migration 0020).
  Never use a personal phone number as the UPI ID by default.
- **UPI Gateway (Laravel) not deployed** — it needs separate PHP/MySQL
  hosting plus the owner's UPI ID and Paytm/PhonePe merchant
  verification credentials, none of which have been provided. Setup
  when ready: (1) PHP 8.2+/MySQL hosting, clone repo, `composer install`,
  `.env` with DB + merchant credentials, `php artisan migrate`;
  (2) in NammaWork Render env set `UPI_GATEWAY_WEBHOOK_SECRET` to the
  shared secret configured in the gateway; (3) point gateway webhook to
  `https://plumberlink.onrender.com/api/v1/payments/webhook/` sending
  `{order_id, gateway_txn_id, status, amount, utr}` with
  `X-Signature: hex(HMAC-SHA256(raw body, secret))`;
  (4) test with a ₹1 payment before trusting auto-verify.
  Manual UTR verification is the free fallback until then.

## Counts

| Set | Done | Partial | Missing | Total |
|---|---|---|---|---|
| Part 1 (32) | 18 | 9 | 5 | 32 |
| Part 2 (16) | 7 | 7 | 2 | 16 |
| **Total** | **25** | **16** | **7** | **48** |

"Partial" = real foundation in code, needs paid infra / owner input /
more work to finish. Nothing below is claimed done without code evidence.

## Part 1 — FAST

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Redis caching | Partial | Django cache (LocMem) for categories/localities 5 min + rate limits (`settings.CACHES`, `core/api.py`); `Cache-Control: public, max-age=300` already on those endpoints. Redis = roadmap (below). |
| 2 | Debounce search | Done | 400 ms debounce: static `index.html` search input, `customer.js` search input. |
| 3 | Lazy-load images | Done | `loading="lazy" decoding="async"` on problem/deal images in static frontend. |
| 4 | WebP photos | Partial | Some external problem photos are WebP; uploaded worker/service photos are stored as-is (no conversion pipeline). Roadmap: convert on upload with Pillow (already a dependency) when real photos arrive. |
| 5 | Paginate API | Done | `_paginate` max 50/page (`core/api.py`), used by providers/deals/bookings/notifications; admin lists capped. |
| 6 | Fix N+1 | Done | `select_related/prefetch_related` across API/admin/views; fixed provider-search N+1 (`p.categories` query per worker → derived from prefetched services, `_category_slugs`); wallet entries `select_related("booking")`. |
| 7 | Brotli | Done | `brotli` added to requirements; WhiteNoise `CompressedManifestStaticFilesStorage` serves `.br` when present. Verify `.br` files appear in Render build log on deploy. |

## Part 1 — LOOKS

| # | Item | Status | Evidence |
|---|---|---|---|
| 8 | Skeleton loaders | Done | `.skeleton` CSS + used in provider search (static + PWA) and pro jobs list. |
| 9 | Optimistic UI | Partial | Pro status tap shows instant "Updating…" + booking button disables with "Booking…"; full optimistic list mutation with rollback not done. |
| 10 | No layout shifts | Partial | Fixed 118×118 image boxes + `width/height` attrs + fixed-height skeletons; external hotlinked images can still vary. |
| 11 | Responsive | Done | Mobile-first, `max-width:480px` app shell, viewport-fit, works phone→desktop (centred column; desktop-wide layout is a design choice, not done). |
| 12 | Empty states | Done | `.empty` states for providers/jobs/bookings/reviews in static, PWA and templates. |
| 13 | Page transitions | Done | `.view` rise animation 0.28 s; `prefers-reduced-motion` respected. |

## Part 1 — SECURE (caption advice: secure first — done first)

| # | Item | Status | Evidence |
|---|---|---|---|
| 14 | Argon2id | Done | `argon2-cffi` in requirements, `Argon2PasswordHasher` first, PBKDF2 kept so old hashes verify and upgrade on login. Tested hash round-trip. Note: login now ~200 ms by design. |
| 15 | API keys server-side | Partial | Razorpay/UPI/OTP/KYC secrets are env-only server-side. Pre-existing exception: MSG91 OTP widget token sits in static frontend JS (widget tokens are client-side by design, but rotate/restrict it in MSG91 dashboard). |
| 16 | RBAC | Done | Admin roles owner/verifier/support/finance with per-endpoint permission checks + audit log (`core/admin_api.py`); worker/customer endpoints check ownership in API, not UI. |
| 17 | No SQL injection | Done | Django ORM everywhere; no `raw()`/`extra()`/cursor SQL in app code (grep clean). |
| 18 | Rate limiting | Done | New `core/ratelimit.py` (cache-based, hashed identifiers, 429 + Retry-After): provider/customer/admin login 10/5 min, OTP send 5/10 min, OTP verify 10/10 min, direct login 20/hr, booking create 20/hr, payment/payout/UTR limits. Per-worker counting until Redis (limit ≈ ×2 gunicorn workers). |
| 19 | Secure cookies | Done | Prod: `Secure` + `SameSite=None` (cross-site static frontend needs it), session `HttpOnly`, HSTS 1 yr, SSL redirect, nosniff, referrer policy, `X-Frame-Options: DENY`, proxy SSL header. `manage.py check --deploy` with DEBUG=0: only HSTS-preload warning left. |

## Part 1 — SCALABLE

| # | Item | Status | Evidence / roadmap |
|---|---|---|---|
| 20 | Horizontal scaling | Partial | Stateless-ish API + gunicorn 2 workers; blocked by SQLite fallback + LocMem cache + local media. Trigger: paid Postgres + Redis + object storage, then add Render instances. |
| 21 | Job queues | Missing | Notifications/OTP are synchronous/in-app. Roadmap: Celery+Redis when notification volume hurts response time; needs Redis (paid) + worker dyno. |
| 22 | Stateless | Partial | Bearer-token auth for apps; Django sessions still used for web/admin; SQLite fallback resets on redeploy. |
| 23 | Load balancing | Missing | Single free Render instance. Render load-balances automatically once >1 paid instance exists. |
| 24 | Circuit breakers | Partial | All external calls have timeouts (8–20 s) and fail soft; no breaker state machine. Add only when a flaky dependency actually causes cascades. |
| 25 | Idempotency keys | Done | Booking: `Booking.idempotency_key` unique (migration 0019), header/body key, replay returns same booking (tested); frontend generates key and reuses it on wake-up retry. Payments: open txn reused, UTR unique, verify/webhook idempotent (tested). |

## Part 1 — RELIABLE

| # | Item | Status | Evidence / roadmap |
|---|---|---|---|
| 26 | Automated backups | Missing | Free Postgres expires ~30 days, SQLite fallback is ephemeral — **biggest data risk**. Roadmap: paid Render Postgres (automated backups) before real customers, or scheduled `pg_dump` to object storage. Do not launch real bookings on free DB. |
| 27 | Structured logs | Done | `core/middleware.py`: one JSON line per API request (method, path without query, status, duration_ms, request id) to stdout; no bodies/phones/tokens. |
| 28 | OpenTelemetry | Missing | Roadmap: add only with a collector/backend (Grafana Cloud free tier) when log-based p95 is not enough. |
| 29 | API timeouts | Done | Frontend fetch `AbortController` 60 s (Render wake-up) in static + both PWAs; server external calls 8–20 s. |
| 30 | Integration tests | Done | 6 suites, see Test results. |
| 31 | Auto rollbacks | Partial | Render manual rollback exists on paid plans; no automated health-gated rollback. Health endpoint ready for it. |
| 32 | Monitor p95 | Partial | `duration_ms` in structured logs + `X-Response-Time-ms`/`X-Request-Id` headers make p95 computable; no dashboard/alert yet. Next free step: weekly log aggregate or Grafana Cloud free. |

## Part 2 — FAST

| # | Item | Status | Evidence / roadmap |
|---|---|---|---|
| 33 | CDN | Partial | Static frontend on liveblog365 + WhiteNoise compressed static + cache headers; no real CDN in front of API/media. Roadmap: Cloudflare free tier in front of a custom domain when domain is bought. |
| 34 | Database indexes | Done | 12 indexes/db_index in models (provider search, booking provider/status/phone, notifications, complaints, audit) + unique constraints. |
| 35 | Split code by page | Partial | Customer/pro/admin are separate apps/files; customer static is one 70 KB HTML file (inline CSS/JS). Split only if it grows past ~150 KB. |
| 36 | Connection pooling | Done | Postgres `CONN_MAX_AGE=60` + `CONN_HEALTH_CHECKS`. PgBouncer only when many instances share one DB. |

## Part 2 — LOOKS

| # | Item | Status | Evidence |
|---|---|---|---|
| 37 | Dark mode | Done | `prefers-color-scheme: dark` in static frontend + PWA `app.css` (follows phone setting; no manual toggle). |
| 38 | Toast messages | Done | `.msg` is now sticky toast with shadow, auto-hides (existing msg() in all frontends). |
| 39 | Clear form errors | Partial | Booking name/phone: red border (`aria-invalid`) + focus + message; other forms still message-only. |
| 40 | Undo button | Missing | No undo (booking cancel/status revert). Add for worker status taps first if misclicks happen; needs API revert rules. |

## Part 2 — SECURE

| # | Item | Status | Evidence / roadmap |
|---|---|---|---|
| 41 | Two-factor login | Partial | **Admin TOTP 2FA already exists** (setup/confirm/disable, encrypted secret, audit). Customer/worker login has no 2FA (OTP parked by owner). |
| 42 | Row level security | Partial | App-level row filtering everywhere (own bookings only, finance role, etc., tested). Postgres RLS policies not used; add only if direct DB access is ever shared. |
| 43 | Verify webhook signatures | Done | UPI gateway webhook HMAC-SHA256, constant-time compare, amount check, duplicate-safe; refuses when secret unset (tested). |
| 44 | Keep dependencies updated | Partial | Audit 27 Dec 2026 (`pip list --outdated`): Django 6.1.1→6.1.4, gunicorn 26.2.0→27.0.1, pillow 12.3.0→13.0.0, PyJWT 2.10.1→2.15.1, qrcode 8.2→8.3.1, asgiref/sqlparse minor. Not auto-upgraded here — upgrade + full tests in one deliberate change, monthly. |

## Part 2 — RELIABLE

| # | Item | Status | Evidence / roadmap |
|---|---|---|---|
| 45 | Error tracking | Partial | Structured exception log line (`http_exception`, type only, no PII) + request logs. Roadmap: Sentry free tier (5k errors/mo) — needs owner's Sentry account/DSN env; caption advice says error tracking right after secure. |
| 46 | Feature flags | Done | Env flags `NAMMAWORK_FLAGS` (`core/flags.py`), exposed in health; default `upi_manual` on. |
| 47 | Health checks | Done | `GET /api/v1/health/` liveness + `?deep=1` DB readiness (503 if DB down). Point Render health check here. |
| 48 | Staging site | Missing | Roadmap: second free Render service + separate DB from same repo, deploy there first. Free tier sleeps; fine for testing. Needs owner's yes (new service). |

## What was implemented in this change (working tree only)

Backend: rate limiting (`core/ratelimit.py`), structured request/
exception logging + timing headers (`core/middleware.py`), Argon2id,
secure prod settings, LocMem cache + categories/localities caching,
provider-search N+1 fix, booking idempotency (migration 0019), UPI
payment + UTR flow (migration 0020, `PlatformSettings.upi_id`),
Razorpay removal, admin UPI settings, feature flags, deep health,
Postgres connection pooling, upload size caps, brotli + argon2-cffi in
requirements.
Frontend: skeleton loaders, debounced search, lazy/async images with
fixed dimensions, booking idempotency key, UTR submit button/flow
(static), fetch timeouts (PWAs), dark mode, toast messages, form-error
highlighting, optimistic pro status message.
Tests: `test_production.py` new (6 checks), `test_payments.py` UTR flow
added.

## Test results (27 Dec 2026, local venv)

| Suite | Result |
|---|---|
| test_production.py | 6 passed, 0 failed |
| test_payments.py | 31 passed, 0 failed |
| test_api_v1.py | 20 passed, 0 failed |
| test_apps.py | 32 passed, 0 failed |
| test_admin_api.py | 76 passed, 0 failed |
| test_nammawork.py | 2 pre-existing failures (`profile: Call Now button`, `booking: created -> redirect`) — in web views/templates not touched by this change; verify before relying on that suite |

## Roadmap with trigger / cost (not done, honestly)

1. **Paid Postgres + backups** — before first real customer booking.
   Render paid Postgres from ~$7/mo. Biggest risk today.
2. **Set NammaWork UPI ID** — free, owner input needed; until then UPI
   is TEST/demo only. Then ₹1 real test + finance UTR verify drill.
3. **Sentry free tier** — owner creates account, DSN in Render env.
4. **Staging Render service** — free, needs owner's yes to create.
5. **Redis** (cache/rate-limit exactness/queues) — when >1 instance or
   notification latency matters; Upstash/Render Redis paid tiers.
6. **Dependency upgrades** — one deliberate PR-style change + tests,
   monthly (list in #44).
7. **UPI Gateway auto-verify** — PHP/MySQL hosting + merchant
   credentials (see Payment change); manual UTR until then.
8. **CDN/custom domain, PgBouncer, OpenTelemetry, load balancing** —
   only at real traffic; see items 20–23, 28, 33, 36.

## Exact next deploy step (needs Lalith's yes)

Nothing is deployed. On his yes, in order:
1. Backend: commit working tree → push → Render deploy (migrations
   0019/0020 run in `start_render.sh`; new deps argon2-cffi/brotli
   install from requirements). Verify `/api/v1/health/?deep=1`,
   provider login, booking, UTR submit on a test booking.
2. Set `NAMMAWORK_UPI_ID` in Render env (his UPI ID) — or leave TEST.
3. Static frontend: upload updated `nammawork-static/index.html` to
   liveblog365 customer site; hard-refresh check on his phone
   (search debounce, skeleton, dark mode, UTR button).
4. Worker/admin static sites were not in this repo change — UTR verify
   UI for finance still needs adding to admin site (API is ready);
   worker request-payment screen should show QR + "customer submits
   UTR" wording.
