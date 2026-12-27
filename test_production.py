"""Production-ready checks: rate limit, booking idempotency, Argon2id,
request-id/time headers, UPI webhook refuses without secret config.
Run: ./venv/bin/python test_production.py
"""
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
import django
django.setup()

from django.conf import settings
from django.contrib.auth.hashers import make_password, check_password, identify_hasher
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from core.models import Booking, ProviderProfile

settings.ALLOWED_HOSTS.append("testserver")
passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS", name)
    else:
        failed += 1
        print("FAIL", name, extra)


cache.clear()
c = Client(HTTP_HOST="localhost")

# Argon2id is the first hasher and round-trips
check("argon2id first hasher",
      settings.PASSWORD_HASHERS[0].endswith("Argon2PasswordHasher"))
encoded = make_password("correct horse battery")
check("argon2id hash + verify",
      identify_hasher(encoded).algorithm == "argon2"
      and check_password("correct horse battery", encoded))

# Health + observability headers
r = c.get("/api/v1/health/")
check("health + request headers",
      r.status_code == 200 and r.headers.get("X-Request-Id")
      and r.headers.get("X-Response-Time-ms") is not None)

# Login rate limit: 10 attempts / 5 min per IP+username, then 429
codes = []
for _ in range(12):
    r = c.post("/api/v1/provider/login/",
               data=json.dumps({"username": "ratelimit-probe",
                                "password": "wrong"}),
               content_type="application/json")
    codes.append(r.status_code)
check("provider login rate limited", codes[-1] == 429 and 401 in codes,
      str(codes))
cache.clear()

# Booking idempotency: same key twice = one booking, same ref
pro = ProviderProfile.objects.filter(is_approved=True, is_available=True).first()
if pro is not None:
    pro.latitude, pro.longitude = 13.1007, 77.5963
    pro.location_updated_at = timezone.now()
    pro.is_suspended = False
    pro.save(update_fields=["latitude", "longitude", "location_updated_at",
                            "is_suspended"])
    Booking.objects.filter(idempotency_key="test-idem-key-123").delete()
    payload = {"customer_name": "Idem Test", "customer_phone": "9000033333",
               "provider_id": pro.id, "idempotency_key": "test-idem-key-123"}
    r1 = c.post("/api/v1/bookings/", data=json.dumps(payload),
                content_type="application/json")
    r2 = c.post("/api/v1/bookings/", data=json.dumps(payload),
                content_type="application/json")
    check("booking idempotent replay",
          r1.status_code == 201 and r2.status_code == 200
          and r1.json()["ref_code"] == r2.json()["ref_code"]
          and r2.json().get("idempotent_replay") is True
          and Booking.objects.filter(
              idempotency_key="test-idem-key-123").count() == 1,
          f"{r1.status_code} {r2.status_code}")
    Booking.objects.filter(idempotency_key="test-idem-key-123").delete()
else:
    check("booking idempotent replay (seeded pro exists)", False)

# UPI webhook refuses when no secret configured (no fake verification)
saved = {k: os.environ.pop(k, None) for k in
         ("UPI_GATEWAY_WEBHOOK_SECRET", "PAYMENT_WEBHOOK_SECRET")}
try:
    r = c.post("/api/v1/payments/webhook/",
               data=json.dumps({"order_id": "NMW-X", "status": "paid"}),
               content_type="application/json", HTTP_X_SIGNATURE="anything")
    check("webhook 503 without secret", r.status_code == 503)
finally:
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
