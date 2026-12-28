"""Razorpay tests, API mocked. Run with DATABASE_URL=sqlite temp."""
import hashlib
import hmac
import json
import os
import time
from decimal import Decimal
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
os.environ["RAZORPAY_KEY_ID"] = "rzp_test_abc"
os.environ["RAZORPAY_KEY_SECRET"] = "test-secret"
os.environ["RAZORPAY_WEBHOOK_SECRET"] = "wh-secret"
import django
django.setup()

from django.contrib.auth.models import User
from django.test import Client

from core import razorpay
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
    slug="rztest", defaults={"name": "RZTest"})
svc, _ = Service.objects.get_or_create(
    category=cat, name="RZTest job", defaults={"base_price": Decimal("1000")})
wu = User.objects.create_user(f"rz_worker_{RUN}", password="x")
worker = ProviderProfile.objects.create(
    user=wu, display_name="RZ Worker", phone="9"+RUN[-9:], is_approved=True)
cu = User.objects.create_user(f"cust_rz_{RUN}", password="x")
CustomerProfile.objects.create(user=cu, phone="8"+RUN[-9:])
booking = Booking.objects.create(
    provider=worker, customer=cu, customer_name="Cust",
    customer_phone="8"+RUN[-9:], service=svc, status="in_progress",
    quoted_amount=Decimal("1000"), material_amount=Decimal("200"))
c = Client(HTTP_HOST="localhost")
c.force_login(cu)
created = {}


def fake_api(method, path, payload=None):
    if method == "POST" and path == "/orders":
        created.update(payload)
        return 200, {"id": "order_RZ1", "amount": payload["amount"],
                     "currency": "INR", "status": "created"}
    if method == "GET" and path.startswith("/payments/"):
        return 200, {"id": path.rsplit("/", 1)[-1], "order_id": "order_RZ1",
                     "amount": fake_api.amount, "status": fake_api.status,
                     "method": "upi"}
    if method == "GET" and path == "/orders/order_RZ1":
        return 200, {"id": "order_RZ1", "status": "paid", "amount": 120000}
    if method == "GET" and path == "/orders/order_RZ1/payments":
        return 200, {"items": [{"id": "pay_RZ1", "order_id": "order_RZ1",
                                "amount": 120000, "status": "captured",
                                "method": "upi"}]}
    raise AssertionError((method, path))


fake_api.amount = 120000
fake_api.status = "captured"
sig = hmac.new(b"test-secret", b"order_RZ1|pay_RZ1",
               hashlib.sha256).hexdigest()

with mock.patch.object(razorpay, "_api", fake_api):
    r = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/razorpay/order/",
               data="{}", content_type="application/json")
    d = r.json()
    check("order created", r.status_code == 200 and d["order_id"] == "order_RZ1", d)
    check("amount paise 120000 (1000+200 mat)", created.get("amount") == 120000, created)
    check("split worker 1000 comm 200",
          d["worker_amount"] == "1000.00" and d["commission_amount"] == "200.00", d)
    check("key_id returned, mode test",
          d["key_id"] == "rzp_test_abc" and d["mode"] == "test", d)
    r2 = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/razorpay/order/",
                data="{}", content_type="application/json")
    check("double-tap same order", r2.json()["order_id"] == "order_RZ1")
    bad = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/razorpay/verify/",
                 data=json.dumps({"razorpay_order_id": "order_RZ1",
                                  "razorpay_payment_id": "pay_RZ1",
                                  "razorpay_signature": "bad"}),
                 content_type="application/json")
    check("bad signature rejected", bad.status_code == 400, bad.content)
    booking.refresh_from_db()
    check("not paid on bad sig", booking.payment_status != "paid")
    v = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/razorpay/verify/",
               data=json.dumps({"razorpay_order_id": "order_RZ1",
                                "razorpay_payment_id": "pay_RZ1",
                                "razorpay_signature": sig}),
               content_type="application/json")
    vd = v.json()
    check("verify paid", vd.get("status") == "paid", vd)
    booking.refresh_from_db()
    check("job auto-completed", booking.status == "completed"
          and booking.payment_status == "paid")
    check("wallet 80%+materials=1000", wallet_balance(worker) == Decimal("1000.00"),
          wallet_balance(worker))
    v2 = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/razorpay/verify/",
                data=json.dumps({"razorpay_order_id": "order_RZ1",
                                 "razorpay_payment_id": "pay_RZ1",
                                 "razorpay_signature": sig}),
                content_type="application/json")
    check("repeat verify duplicate, no double credit",
          v2.json().get("duplicate") is True
          and wallet_balance(worker) == Decimal("1000.00"))
    # webhook duplicate-safe
    body = json.dumps({"event": "payment.captured", "payload": {"payment":
                       {"entity": {"id": "pay_RZ1", "order_id": "order_RZ1"}}}}).encode()
    wh = hmac.new(b"wh-secret", body, hashlib.sha256).hexdigest()
    w = c.post("/api/v1/payments/razorpay/webhook/", data=body,
               content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=wh)
    check("webhook ok duplicate", w.status_code == 200 and w.json().get("duplicate") is True, w.content)
    wbad = c.post("/api/v1/payments/razorpay/webhook/", data=body,
                  content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="bad")
    check("webhook bad sig 401", wbad.status_code == 401)
    txn = PaymentTransaction.objects.get(order_id="order_RZ1")
    check("txn gateway razorpay paid", txn.gateway == "razorpay" and txn.status == "paid")

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
