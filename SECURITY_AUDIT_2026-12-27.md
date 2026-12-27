# FastFix security audit — 2026-12-27 (local only, not deployed)

Reel lesson (Supabase RLS off = public data leak) applied to Django:
login page is not security; every API endpoint must check auth + owner
server-side. Audited all routes in `plumberlink/urls.py`
(api.py, admin_api.py, payment_api.py, payments.py, views.py).

## Holes found and FIXED locally

| # | Hole | Severity | Fix |
|---|------|----------|-----|
| 1 | `customer/direct-login/` — name+phone only, no OTP: anyone knowing a phone number logs in as that customer, sees bookings/address/start code | CRITICAL | Disabled by default; only `ALLOW_DIRECT_LOGIN=1` env (local demo) enables. Customer login = OTP |
| 2 | `otp/msg91-login/` — verified MSG91 token but trusted submitted phone: own valid OTP could log in as any phone (customer or worker) | CRITICAL | Token identifier must match submitted phone; missing identifier fails closed; rate-limited. **Verify MSG91 response field in live test before deploy** |
| 3 | `customer/notifications/` + `/read/` — public, phone param only: read/mark anyone's notifications | HIGH | Customer auth required; phone taken from profile, param ignored |
| 4 | Web `/booking/<ref>/` — public by ref alone (name/address shown) | HIGH | Staff / assigned worker / owner customer / creating session / matching phone only; else redirect to track |
| 5 | `provider/check-phone/` referenced in urls but function missing — whole backend crashed on import | HIGH (availability) | Implemented with KYC/approval gate + rate limit, no personal data |
| 6 | No rate limit: provider register, customer register, DigiLocker start/status, KYC document check, AI-call intake | MEDIUM | Rate limits added |
| 7 | Booking idempotency replay returned booking (address/lat-lng) to anyone with the key | MEDIUM | Replay requires matching customer phone |
| 8 | Start-code guessing unlimited | MEDIUM | 10 attempts / 10 min per worker+booking |

## Endpoint table (grouped; every route checked)

| Endpoint group | Auth | Owner check | Risk |
|---|---|---|---|
| health, categories, localities, deals | public | n/a (catalog only) | Low |
| providers list/detail | public, approved+online+live-location only | phone=null, lat/lng rounded ~1km, no Aadhaar/PAN/bank | Low |
| bookings/ create | guest, rate-limited, idempotent | blocked-customer check; replay phone-matched | Medium: anyone can book with any phone (spam); OTP booking would fix |
| bookings/<ref>/ track | ref + matching phone | phone must match booking | Low (ref = 6 chars from 32-char alphabet + phone needed) |
| customer register/login | password, rate-limited 10/5min | own profile only | Low |
| customer OTP send/verify, Firebase OTP, MSG91 OTP | OTP verified server-side, rate-limited | phone bound to verified token | Low after fix #2 |
| customer direct-login | **disabled** | — | Fixed |
| customer me/bookings/rate/notifications | customer token/session | own phone/profile only; rate checks booking phone | Low |
| customer pay / provider confirm-payment | returns 403 always (UTR flow only) | — | Low |
| provider register | public, rate-limited | Aadhaar/PAN/bank stored last-4 only, unapproved till DigiLocker+admin | Medium: fake registrations possible, admin gate holds |
| provider login | password, rate-limited; DigiLocker+approval gate (demo_ exempt) | own profile | Medium: demo accounts must not exist in production DB |
| provider me/location/availability/bookings/status/wallet/earnings/payout/pay-dues/KYC/notifications | worker token/session | `provider=profile` filter on every booking/wallet query; status transitions enforced; start code never in worker JSON; customer phone never in worker JSON | Low. Worker sees customer name/address/lat-lng of own jobs incl. before accept — needed to decide, note only |
| bookings/<ref>/submit-utr | assigned worker OR matching customer phone, rate-limited | both checked | Low |
| provider pay-dues/submit-utr | worker auth | own dues txn only | Low |
| payments/webhook | HMAC-SHA256 signature, 503 if secret unset, amount check, idempotent | — | Low |
| admin login | staff + password, rate-limited, optional TOTP 2FA, audit log | role permissions | Low |
| admin dashboard/workers/bookings/customers/support/catalog/settings/complaints/reviews/notify/reports/team/audit/2fa | staff token/session + per-permission role check (owner/verifier/support/finance; no-role staff = dashboard only) | role matrix enforced server-side | Medium: verifier/support see full worker/customer phone, worker address/UPI/email; Aadhaar/PAN/bank last-4 masked. Needed for verification/support calls |
| admin finance/csv/payout/refund/correction/verify-utr | finance permission only | audit-logged | Low |
| admin stats / ai-calls | dashboard / support permission | — | Low |
| ai-call create | public, rate-limited now | — | Medium: spam notes possible |
| kyc/verify-documents, digilocker start/status | public, rate-limited now | format/session only, no Aadhaar returned | Low |
| Web: home/professionals/book/track/review/<token>/qr | public; review token = 32-char secret | booking page owner-checked after fix | Low |
| Web: account/provider areas | login_required + profile type | own records | Low |
| Web: admin-panel/*, django-admin | staff_member_required / Django admin | any staff (no role split on web panel — use admin API roles) | Medium |
| media/<image> | public images only, path traversal blocked | — | Low: uploaded photos public by URL |

## Masking verdict
- Public API: worker phone never shown; Aadhaar/PAN/bank never in public JSON.
- Stored: Aadhaar/PAN/bank last-4 only; full numbers rejected/not stored.
- Admin API: last-4 masked with ••••; full phone/email/address/UPI visible to
  workers/customers-permission roles (operational need).
- Worker JSON: no customer phone, no start code. Customer JSON: start code
  only to owner, only when status=reached.

## Rate limits present
Customer/provider/admin login 10/5min, OTP send 5/10min, OTP verify 10/10min,
MSG91 login 10/10min, booking create 20/hr, UTR submit 10/10min,
payment 30/10min, payout 10/hr, start code 10/10min, register/KYC/AI-call
limits added in this audit. Note: in-process cache = limit × workers;
exact limits need Redis (already in production roadmap).

## Remaining risks / decisions for owner
1. Tokens (customer/worker/admin) are signed, 30-day, no revocation —
   logout does not kill a copied token. Shorten or add token version later.
2. Demo worker accounts bypass DigiLocker gate — delete demo users from
   production DB before real launch.
3. Guest booking with any phone (spam/fake bookings). OTP-before-booking
   is the fix when ready.
4. Web admin-panel has no role split (any staff = full panel); admin API does.
5. Settings: DEBUG/secret/hosts from env — confirm Render env has
   PLUMBERLINK_DEBUG=0, strong PLUMBERLINK_SECRET_KEY, hosts set.
   CORS allowlist = own domains only. Secure cookies/HSTS when DEBUG off.

## Tests
- New `test_security.py`: **28/28 pass** (IDOR customer/worker, admin roles,
  masking, direct-login off, MSG91 phone binding, notifications auth,
  web booking page, login rate limit).
- Existing: test_api_v1 20/20, test_admin_api 76/76, test_production 6/6.
- Pre-existing failures unchanged: test_apps 30/32 (demo pro login blocked
  by DigiLocker gate), test_payments 20/31, test_nammawork 2 fails
  (Call Now button, booking redirect).
- Nothing deployed. Deploy needs owner yes + live MSG91 OTP test (fix #2).
