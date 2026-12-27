"""Security audit tests (2026-12-27): RLS-equivalent checks for Django API.

Customer sees only own bookings, worker only own jobs/wallet, admin roles,
IDOR by ref/id, masking, OTP/direct-login holes. Uses throwaway data only.
"""
import json
import os
from unittest.mock import patch

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
django.setup()

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from core.api import _make_token
from core.admin_api import make_admin_token
from core.models import (AdminRole, Booking, CustomerProfile, Notification,
                         ProviderProfile)

settings.ALLOWED_HOSTS.append("testserver")
cache.clear()
passed, failed = [], []


def check(name, cond, detail=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail and not cond else ""))


def cleanup():
    Booking.objects.filter(customer_phone__in=("9000022222", "9000033333")).delete()
    Notification.objects.filter(phone__in=("9000022222", "9000033333")).delete()
    User.objects.filter(username__in=(
        "sectest_worker1", "sectest_worker2", "cust_9000022222",
        "cust_9000033333", "sectest_finance", "sectest_support")).delete()


cleanup()


def mk_worker(username, phone):
    u = User.objects.create_user(username=username, password="SecTest12345")
    p = ProviderProfile.objects.create(
        user=u, display_name=username, phone=phone, is_approved=True,
        is_available=True, aadhaar_verified=True, aadhaar_last4="1234",
        pan_last4="234F", bank_account_last4="6789", bank_ifsc="SBIN0123456",
        latitude=13.1, longitude=77.5, location_updated_at=timezone.now())
    return u, p


def mk_customer(phone, name):
    u = User.objects.create_user(username="cust_" + phone, password="SecTest12345",
                                 first_name=name)
    return u, CustomerProfile.objects.create(user=u, phone=phone)


w1u, w1 = mk_worker("sectest_worker1", "9000044444")
w2u, w2 = mk_worker("sectest_worker2", "9000055555")
c1u, c1 = mk_customer("9000022222", "Cust One")
c2u, c2 = mk_customer("9000033333", "Cust Two")
b1 = Booking.objects.create(provider=w1, customer=c1u, customer_name="Cust One",
                            customer_phone="9000022222", area_detail="Secret Address 1",
                            latitude=13.1, longitude=77.5, status="reached",
                            start_code="4321")
Notification.objects.create(audience="customer", phone="9000022222",
                            title="Private", body="booking update")
c = Client()
H = lambda u: {"HTTP_AUTHORIZATION": "Bearer " + _make_token(u)}

# --- public surface masking
r = c.get("/api/v1/providers/")
body = r.content.decode()
check("public providers: no worker phone/aadhaar/pan/bank",
      "9000044444" not in body and "1234" not in body and "SBIN" not in body)
r = c.get(f"/api/v1/providers/{w1.id}/")
check("public provider detail: phone null", r.json().get("phone") is None)

# --- direct login hole closed
r = c.post("/api/v1/customer/direct-login/",
           data=json.dumps({"name": "Anyone", "phone": "9000022222"}),
           content_type="application/json")
check("direct-login (phone only) disabled by default", r.status_code == 403)

# --- customer IDOR / own only
r = c.get("/api/v1/customer/bookings/", **H(c2u))
check("customer2 cannot see customer1 bookings",
      b1.ref_code not in r.content.decode())
r = c.get(f"/api/v1/bookings/{b1.ref_code}/?phone=9000033333")
check("booking track wrong phone 404", r.status_code == 404)
r = c.get(f"/api/v1/bookings/{b1.ref_code}/")
check("booking track no phone 404", r.status_code == 404)
r = c.post(f"/api/v1/customer/bookings/{b1.ref_code}/rate/",
           data=json.dumps({"rating": 5}), content_type="application/json", **H(c2u))
check("customer2 cannot rate customer1 booking", r.status_code == 404)

# --- notifications: phone param alone must not read others'
r = c.get("/api/v1/customer/notifications/?phone=9000022222")
check("notifications without login 401", r.status_code == 401)
r = c.get("/api/v1/customer/notifications/?phone=9000022222", **H(c2u))
check("notifications ignore phone param, own only",
      "Private" not in r.content.decode())
r = c.post("/api/v1/customer/notifications/read/",
           data=json.dumps({"phone": "9000022222"}), content_type="application/json")
check("notifications/read without login 401", r.status_code == 401)

# --- worker IDOR / own only
r = c.get("/api/v1/provider/bookings/", **H(w2u))
check("worker2 cannot see worker1 jobs", b1.ref_code not in r.content.decode())
r = c.post(f"/api/v1/provider/bookings/{b1.ref_code}/status/",
           data=json.dumps({"status": "in_progress", "start_code": "4321"}),
           content_type="application/json", **H(w2u))
check("worker2 cannot act on worker1 job (even with code)", r.status_code == 404)
r = c.get("/api/v1/provider/wallet/")
check("wallet without login 401", r.status_code == 401)
r = c.get("/api/v1/provider/bookings/", **H(c1u))
check("customer token cannot use worker endpoints", r.status_code == 403)
r = c.get("/api/v1/customer/bookings/", **H(w1u))
check("worker token cannot use customer endpoints", r.status_code == 403)
# worker booking json must not carry start code or customer phone
r = c.get("/api/v1/provider/bookings/", **H(w1u))
check("worker job view: no start_code, no customer phone",
      '"4321"' not in r.content.decode() and "9000022222" not in r.content.decode())

# --- web booking page not public by ref alone
r = Client().get(f"/booking/{b1.ref_code}/")
check("web /booking/<ref>/ redirects to track without phone",
      r.status_code == 302 and "Secret Address 1" not in r.content.decode())

# --- admin roles
fin = User.objects.create_user(username="sectest_finance", password="SecTest12345",
                               is_staff=True)
AdminRole.objects.create(user=fin, role="finance")
sup = User.objects.create_user(username="sectest_support", password="SecTest12345",
                               is_staff=True)
AdminRole.objects.create(user=sup, role="support")
AH = lambda u: {"HTTP_AUTHORIZATION": "Bearer " + make_admin_token(u)}
r = c.get("/api/v1/admin/finance/")
check("admin finance no login 401", r.status_code == 401)
r = c.get("/api/v1/admin/finance/", **AH(sup))
check("support role cannot access finance", r.status_code == 403)
r = c.get("/api/v1/admin/finance/", **AH(fin))
check("finance role can access finance", r.status_code == 200)
r = c.get("/api/v1/admin/workers/", **AH(fin))
check("finance role cannot access workers/KYC", r.status_code == 403)
r = c.get("/api/v1/admin/workers/", **H(w1u))
check("worker token cannot access admin", r.status_code in (401, 403))
r = c.post(f"/api/v1/admin/payments/NMW-FAKE/verify-utr/",
           data=json.dumps({"action": "paid"}), content_type="application/json",
           **AH(sup))
check("support cannot verify UTR", r.status_code == 403)

# --- MSG91 token must be bound to submitted phone
os.environ["MSG91_AUTHKEY"] = "test-key"

class FakeResp:
    def __init__(self, payload): self.payload = payload
    def read(self): return json.dumps(self.payload).encode()
    def __enter__(self): return self
    def __exit__(self, *a): return False

with patch("urllib.request.urlopen",
           return_value=FakeResp({"type": "success",
                                  "data": {"identifier": "919000033333"}})):
    r = c.post("/api/v1/otp/msg91-login/",
               data=json.dumps({"access_token": "x", "phone": "9000022222",
                                "role": "customer"}),
               content_type="application/json")
check("MSG91 OTP for other number cannot login as victim", r.status_code == 401)
with patch("urllib.request.urlopen",
           return_value=FakeResp({"type": "success", "data": {}})):
    r = c.post("/api/v1/otp/msg91-login/",
               data=json.dumps({"access_token": "x", "phone": "9000022222",
                                "role": "customer"}),
               content_type="application/json")
check("MSG91 success without identifier fails closed", r.status_code == 401)
del os.environ["MSG91_AUTHKEY"]

# --- check-phone endpoint exists + gates
r = c.post("/api/v1/provider/check-phone/",
           data=json.dumps({"phone": "9000044444"}), content_type="application/json")
check("check-phone approved worker ok", r.status_code == 200)
r = c.post("/api/v1/provider/check-phone/",
           data=json.dumps({"phone": "9000099999"}), content_type="application/json")
check("check-phone unknown worker 404, no data", r.status_code == 404)

# --- login rate limit
cache.clear()
codes = []
for _ in range(12):
    r = c.post("/api/v1/customer/login/",
               data=json.dumps({"phone": "9000022222", "password": "wrong"}),
               content_type="application/json")
    codes.append(r.status_code)
check("customer login rate-limited (429 after 10/5min)", 429 in codes, str(codes))

cleanup()
print(f"\n{len(passed)} passed, {len(failed)} failed")
raise SystemExit(1 if failed else 0)
