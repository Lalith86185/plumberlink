"""Cashfree PG tests, Cashfree API mocked. Run:
DATABASE_URL= ./venv/bin/python test_cashfree.py  (fresh migrated DB)"""
import base64
import hashlib
import hmac
import json
import os
import time
from decimal import Decimal
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
os.environ["CASHFREE_APP_ID"] = "test-app-id"
os.environ["CASHFREE_SECRET_KEY"] = "test-secret"
os.environ["CASHFREE_ENV"] = "sandbox"
import django
django.setup()

from django.contrib.auth.models import User
from django.test import Client

from core import cashfree
from core.models import (Booking, CustomerProfile, PaymentTransaction,
                         ProviderProfile, Service, ServiceCategory)
from core.payments import wallet_balance

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS", name)
    else:
        failed += 1
        print("FAIL", name, extra)


RUN = str(int(time.time()))
cat, _ = ServiceCategory.objects.get_or_create(
    slug="cftest", defaults={"name": "CFTest"})
svc, _ = Service.objects.get_or_create(
    category=cat, name="CFTest job", defaults={"base_price": Decimal("1000")})
svc.base_price = Decimal("1000")
svc.save()
wu = User.objects.create_user(f"cftest_worker_{RUN}", password="x")
worker = ProviderProfile.objects.create(
    user=wu, display_name="CF Worker", phone="9000000011", is_approved=True)
cu = User.objects.create_user(f"cust_9000000012_{RUN}", password="x")
CustomerProfile.objects.create(user=cu, phone="9000000012")
booking = Booking.objects.create(
    provider=worker, customer=cu, customer_name="Cust",
    customer_phone="9000000012", service=svc, status="in_progress",
    quoted_amount=Decimal("1000"), material_amount=Decimal("200"))
c = Client(HTTP_HOST="localhost")
c.force_login(cu)

created = {}


def fake_api(method, path, payload=None):
    if method == "POST" and path == "/orders":
        created.update(payload)
        return 200, {"order_id": payload["order_id"],
                     "payment_session_id": "session_abc",
                     "order_status": "ACTIVE"}
    if method == "GET":
        return 200, {"order_id": path.rsplit("/", 1)[-1],
                     "order_status": fake_api.status,
                     "order_amount": fake_api.amount}
    raise AssertionError((method, path))


fake_api.status = "ACTIVE"
fake_api.amount = 1200.0

with mock.patch.object(cashfree, "_api", fake_api):
    # 1 create order: amount 1000+200 materials, split worker 1000 / comm 200
    r = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/cashfree/order/",
               data="{}", content_type="application/json")
    d = r.json()
    check("create order 200 + session", r.status_code == 200
          and d["payment_session_id"] == "session_abc", str(d))
    check("order amount total 1200", created["order_amount"] == 1200.0
          and d["amount"] == "1200.00", str(created))
    check("split worker 1000 (800+200 mat) commission 200 (20%)",
          d["worker_amount"] == "1000.00" and d["commission_amount"] == "200.00",
          str(d))
    order_id = d["order_id"]
    # 2 double-tap reuses same order, no duplicate
    r2 = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/cashfree/order/",
                data="{}", content_type="application/json")
    check("double-tap same order", r2.json()["order_id"] == order_id
          and PaymentTransaction.objects.filter(
              booking=booking, gateway="cashfree").count() == 1)
    # 3 verify while ACTIVE: stays pending, not paid
    r = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/cashfree/verify/",
               data=json.dumps({"order_id": order_id}),
               content_type="application/json")
    booking.refresh_from_db()
    check("verify ACTIVE = pending unpaid", r.json()["status"] == "pending"
          and booking.payment_status != "paid", str(r.json()))
    # 4 amount mismatch never pays
    fake_api.status = "PAID"
    fake_api.amount = 999.0
    r = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/cashfree/verify/",
               data=json.dumps({"order_id": order_id}),
               content_type="application/json")
    booking.refresh_from_db()
    check("amount mismatch rejected", r.status_code == 400
          and booking.payment_status != "paid", str(r.json()))
    # 5 PAID exact: paid + wallet credited worker split once
    fake_api.amount = 1200.0
    r = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/cashfree/verify/",
               data=json.dumps({"order_id": order_id}),
               content_type="application/json")
    booking.refresh_from_db()
    check("verify PAID marks paid", r.json()["status"] == "paid"
          and booking.payment_status == "paid", str(r.json()))
    check("wallet credited 1000 once", wallet_balance(worker) == Decimal("1000.00"),
          str(wallet_balance(worker)))
    txn = PaymentTransaction.objects.get(order_id=order_id)
    check("txn split recorded", txn.worker_amount == Decimal("1000.00")
          and txn.commission_amount == Decimal("200.00")
          and txn.verification_method == "cashfree")
    # 6 repeat verify duplicate-safe
    r = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/cashfree/verify/",
               data=json.dumps({"order_id": order_id}),
               content_type="application/json")
    check("repeat verify duplicate, wallet unchanged",
          r.json()["duplicate"] is True
          and wallet_balance(worker) == Decimal("1000.00"))
    # 7 signed webhook repeat also duplicate-safe; bad signature 401
    body = {"type": "PAYMENT_SUCCESS_WEBHOOK",
            "data": {"order": {"order_id": order_id},
                     "payment": {"cf_payment_id": 12345,
                                 "payment_status": "SUCCESS"}}}
    raw = json.dumps(body).encode()
    ts = "1700000000"
    sig = base64.b64encode(hmac.new(
        b"test-secret", ts.encode() + raw, hashlib.sha256).digest()).decode()
    anon = Client(HTTP_HOST="localhost")
    r = anon.post("/api/v1/payments/cashfree/webhook/", data=raw,
                  content_type="application/json",
                  HTTP_X_WEBHOOK_TIMESTAMP=ts, HTTP_X_WEBHOOK_SIGNATURE=sig)
    check("webhook signed ok duplicate", r.status_code == 200
          and r.json()["duplicate"] is True
          and wallet_balance(worker) == Decimal("1000.00"), str(r.json()))
    r = anon.post("/api/v1/payments/cashfree/webhook/", data=raw,
                  content_type="application/json",
                  HTTP_X_WEBHOOK_TIMESTAMP=ts, HTTP_X_WEBHOOK_SIGNATURE="bad")
    check("webhook bad signature 401", r.status_code == 401)
    # 8 other customer cannot create order
    ou = User.objects.create_user(f"cust_9000000099_{RUN}", password="x")
    CustomerProfile.objects.create(user=ou, phone="9000000099")
    oc = Client(HTTP_HOST="localhost")
    oc.force_login(ou)
    r = oc.post(f"/api/v1/customer/bookings/{booking.ref_code}/cashfree/order/",
                data="{}", content_type="application/json")
    check("non-owner blocked", r.status_code == 404, str(r.status_code))

# 9 unconfigured graceful 503 fallback
with mock.patch.dict(os.environ, {"CASHFREE_APP_ID": "", "CASHFREE_SECRET_KEY": ""}):
    b2 = Booking.objects.create(
        provider=worker, customer=cu, customer_name="Cust",
        customer_phone="9000000012", service=svc, status="in_progress",
        quoted_amount=Decimal("500"))
    r = c.post(f"/api/v1/customer/bookings/{b2.ref_code}/cashfree/order/",
               data="{}", content_type="application/json")
    check("unconfigured 503 upi fallback", r.status_code == 503
          and r.json()["fallback"] == "upi_qr", str(r.json()))
    r = Client(HTTP_HOST="localhost").get("/api/v1/health/")
    check("health cashfree false unconfigured",
          r.json()["features"]["cashfree"] is False, str(r.json()))

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
