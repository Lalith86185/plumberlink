# NammaWork — 3-client architecture, built to scale past 1 million users

Decision (Lalith, 2026-12-16): one app for customers, a separate app for
professionals (electrician, carpenter, plumber, ...), and a website for
admin + team members. All three talk to ONE backend API. No client ever
talks to the database directly.

## The three clients

| Client | Who | What it does | Tech path |
|---|---|---|---|
| **NammaWork Customer app** | Homeowners | Browse services, search by locality, see professionals, book, track status, pay later, review | PWA first (installable, free) → React Native (Expo) Android/iOS |
| **NammaWork Pro app** | Electricians, carpenters, plumbers, all trades | Register, get approved, set services/prices/areas, accept/reject jobs, update status (on the way → started → completed), earnings | PWA first → React Native (Expo), separate Play Store listing |
| **Admin website** | Lalith + team | Approve professionals, manage categories/localities, watch bookings, handle disputes, QR posters, revenue, team roles/permissions | Web only (existing `/admin-panel/` grows into this); never a public app |

Why two apps and not one app with a switch: different users, different
permissions, different Play Store listings and notifications. A professional
must never see admin/customer data and vice versa — enforced in the API by
role, not by hiding buttons.

## One backend (already started)

```
Customer app ─┐
Pro app ──────┼──>  API  /api/v1/...  (Django, stateless)  ──> PostgreSQL
Admin web ────┘            │                                   Redis (cache + queue)
                           └──> Celery workers (SMS/WhatsApp/push, reports)
                           └──> Object storage + CDN (photos, posters)
```

- **API-first:** every feature is an `/api/v1/` endpoint first; the three
  clients are just screens over it. API v1 foundation is in `core/api.py`.
- **Stateless API servers:** no local files/sessions on the server, so we can
  run 2, 10, 50 copies behind a load balancer as traffic grows. This is the
  single most important rule for 1M users.
- **PostgreSQL** (not SQLite) in production: indexed queries, connection
  pooling (PgBouncer), read replica when reads dominate. Indexes for the hot
  paths (provider search, booking status, provider bookings) are in
  migration `0003`.
- **Redis:** cache categories/localities/provider lists (they change rarely,
  are read constantly), rate-limiting, and the job queue.
- **Celery workers:** notifications, OTP, review reminders, payouts/reports
  run in background — a slow SMS provider must never slow a booking.
- **Object storage + CDN:** provider photos and static files never served
  from the app server.
- **Pagination everywhere:** every list endpoint caps page size (max 50).
  No endpoint ever returns "all users".
- **Auth:** phone OTP for customer + pro apps (India-first), JWT access +
  refresh tokens; admin web = email/password + 2FA + role permissions
  (Super Admin, Operations, Support, Finance — least privilege).
- **Payments:** free UPI QR + UTR verification (manual finance check, or
  self-hosted open-source UPI Gateway signed webhook),
  idempotency keys so a double-tap never double-charges.
- **Observability:** structured logs, error tracking (Sentry), uptime and
  DB slow-query alerts from day one of real traffic.

## Scaling stages — spend only when users arrive

1. **0–1,000 users (now, ~free):** 1 small server (Render free/low tier),
   PostgreSQL, PWA clients. Prove bookings in one locality.
2. **1k–50k:** paid small instance + managed Postgres + Redis, CDN,
   React Native apps on Play Store, OTP + push notifications.
3. **50k–500k:** 2–4 API instances behind load balancer, PgBouncer,
   read replica, Celery workers split by queue, image CDN.
4. **500k–1M+:** autoscaling API fleet, Postgres partitioning of bookings by
   month/city if needed, search service (OpenSearch) only if DB search
   becomes the bottleneck, multi-AZ, backups + restore drills.

Honest note: no free tier handles 1M users. The architecture above is what
lets us *grow into* 1M by adding servers instead of rewriting. Infra cost
scales with revenue (lead fee / commission), not before it.

## Roles & permissions (enforced in API)

- **Customer:** own bookings/reviews only.
- **Professional:** own profile, own bookings, own earnings only.
- **Team — Support:** view bookings/customers, cannot approve or see finance.
- **Team — Operations:** approve professionals, manage categories/localities.
- **Team — Finance:** revenue/payouts, cannot change bookings.
- **Super Admin (Lalith):** everything, including team management.

## Build order

1. ✅ API v1 foundation: health, categories, provider search/detail,
   booking create/track, pro bookings + status, admin stats.
2. ✅ Customer PWA (`/app/`) + Pro PWA (`/pro-app/`) screens over API v1
   (installable, no Play Store fee) — built 2026-12-16, test_apps.py 18/18.
   Customer: home/categories, search, provider list, booking, tracking timeline.
   Pro: login, job stats, job list + status actions, profile. Admin: `/admin-panel/`.
3. Phone OTP login + JWT for both apps; admin roles/permissions.
4. Push notifications (FCM) + WhatsApp/SMS booking alerts via Celery.
5. Payments (UPI) + lead-fee/commission ledger.
6. React Native builds → Play Store (customer app, pro app separately).
7. Load test (k6) before each scaling stage; fix the bottleneck measured,
   not guessed.

## Rules that keep us scalable

- Never add a feature to one client that bypasses the API.
- Every list is paginated; every query uses an index (check with EXPLAIN).
- No N+1 queries (`select_related`/`prefetch_related` on list endpoints).
- Background anything slow (notifications, reports, image processing).
- Migrations must be backward-compatible (deploy API before clients).
