"""Worker payment system tests. Run: ./venv/bin/python test_payments.py"""
import json
import os
os.environ.setdefault("UPI_GATEWAY_WEBHOOK_SECRET", "test-webhook-secret")
from decimal import Decimal

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
import django
django.setup()

from django.contrib.auth.models import User
from django.test import Client

from core.models import (Booking, PaymentTransaction, PayoutRequest,
                         ProviderProfile, Service, ServiceCategory, WalletEntry)
from core.payments import sign_webhook, wallet_balance

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS", name)
    else:
        failed += 1
        print("FAIL", name, extra)


# clean test data
User.objects.filter(username__startswith="paytest_").delete()
PaymentTransaction.objects.filter(gateway_txn_id__startswith="gw-").delete()
import time; RUN=str(int(time.time()))
cat, _ = ServiceCategory.objects.get_or_create(slug="paytest", defaults={"name": "PayTest"})
svc, _ = Service.objects.get_or_create(category=cat, name="PayTest job",
                                       defaults={"base_price": Decimal("500")})
svc.base_price = Decimal("500"); svc.save()
wu = User.objects.create_user("paytest_worker", password="x")
worker = ProviderProfile.objects.create(
    user=wu, display_name="PayTest Worker", phone="9000000001",
    is_approved=True, is_available=True, upi_id="worker@upi")
staff = User.objects.create_user("paytest_staff", password="x", is_staff=True)
from core.models import AdminRole
AdminRole.objects.create(user=staff, role="finance")
c = Client(HTTP_HOST="localhost")
c.force_login(wu)


def make_booking(status="in_progress"):
    return Booking.objects.create(
        provider=worker, customer_name="Cust", customer_phone="9000000002",
        service=svc, status=status)


def webhook(order_id, status="paid", gw="gw1", amount=None):
    body = {"order_id": order_id, "gateway_txn_id": gw, "status": status}
    if amount is not None:
        body["amount"] = amount
    raw = json.dumps(body).encode()
    return Client(HTTP_HOST="localhost").post(
        "/api/v1/payments/webhook/", data=raw, content_type="application/json",
        HTTP_X_SIGNATURE=sign_webhook(raw))


# 1 cash: -100 wallet
b1 = make_booking()
r = c.post(f"/api/v1/provider/bookings/{b1.ref_code}/status/",
           data=json.dumps({"status": "completed", "payment_method": "cash"}),
           content_type="application/json")
b1.refresh_from_db()
check("cash complete", r.status_code == 200 and b1.payment_status == "paid")
check("cash commission 20% saved", b1.commission_percent == Decimal("20.00")
      and b1.commission_amount == Decimal("100.00") and b1.worker_earning == Decimal("400.00"))
check("cash wallet -100", wallet_balance(worker) == Decimal("-100.00"),
      str(wallet_balance(worker)))

# 2 online: QR, worker cannot mark paid, webhook marks paid +400
b2 = make_booking()
r = c.post(f"/api/v1/provider/bookings/{b2.ref_code}/request-payment/",
           data="{}", content_type="application/json")
d = r.json()
check("online QR exact amount + test label",
      r.status_code == 200 and "am=500.00" in d["qr_payload"] and d["test_mode"] is True, str(d))
r = c.post(f"/api/v1/provider/bookings/{b2.ref_code}/confirm-payment/",
           data="{}", content_type="application/json")
check("worker cannot mark paid by hand", r.status_code == 403)
r = c.post(f"/api/v1/provider/bookings/{b2.ref_code}/status/",
           data=json.dumps({"status": "completed", "payment_method": "online"}),
           content_type="application/json")
check("complete blocked before payment", r.status_code == 403)
r = webhook(d["order_id"], gw="gw-online-1-"+RUN, amount="500.00")
b2.refresh_from_db()
check("webhook marks paid", r.status_code == 200 and b2.payment_status == "paid")
check("online earning +400 reduces dues (net 300)",
      wallet_balance(worker) == Decimal("300.00"), str(wallet_balance(worker)))
# duplicate webhook
r = webhook(d["order_id"], gw="gw-online-1-"+RUN, amount="500.00")
check("duplicate webhook no double credit",
      r.json().get("duplicate") is True and wallet_balance(worker) == Decimal("300.00"))
# bad signature
raw = json.dumps({"order_id": d["order_id"], "status": "paid"}).encode()
r = Client(HTTP_HOST="localhost").post("/api/v1/payments/webhook/", data=raw,
                                       content_type="application/json",
                                       HTTP_X_SIGNATURE="bad")
check("bad signature rejected", r.status_code == 401)
r = c.post(f"/api/v1/provider/bookings/{b2.ref_code}/status/",
           data=json.dumps({"status": "completed", "payment_method": "online"}),
           content_type="application/json")
check("complete after payment", r.status_code == 200)

# 2b manual UTR: claim alone does not pay; finance verify does
b2u = make_booking()
r = c.post(f"/api/v1/provider/bookings/{b2u.ref_code}/request-payment/",
           data="{}", content_type="application/json")
utr_order = r.json()["order_id"]
cust = Client(HTTP_HOST="localhost")
r = cust.post(f"/api/v1/bookings/{b2u.ref_code}/submit-utr/",
              data=json.dumps({"utr": "123456789012", "phone": "9000000002"}),
              content_type="application/json")
b2u.refresh_from_db()
check("UTR submit stays pending", r.status_code == 200
      and r.json()["status"] == "utr_review" and b2u.payment_status == "pending")
r = c.post(f"/api/v1/provider/bookings/{b2u.ref_code}/status/",
           data=json.dumps({"status": "completed", "payment_method": "online"}),
           content_type="application/json")
check("complete blocked on UTR claim alone", r.status_code == 403)
r = cust.post(f"/api/v1/bookings/{b2u.ref_code}/submit-utr/",
              data=json.dumps({"utr": "123456789012", "phone": "9000000002"}),
              content_type="application/json")
check("same UTR resubmit ok (same txn)", r.status_code == 200)
fin = Client(HTTP_HOST="localhost"); fin.force_login(staff)
bal_before = wallet_balance(worker)
r = fin.post(f"/api/v1/admin/payments/{utr_order}/verify-utr/",
             data=json.dumps({"action": "paid"}), content_type="application/json")
b2u.refresh_from_db()
check("finance UTR verify marks paid + earning",
      r.status_code == 200 and b2u.payment_status == "paid"
      and wallet_balance(worker) == bal_before + Decimal("400.00"))
r = fin.post(f"/api/v1/admin/payments/{utr_order}/verify-utr/",
             data=json.dumps({"action": "paid"}), content_type="application/json")
check("UTR verify idempotent", r.json().get("duplicate") is True
      and wallet_balance(worker) == bal_before + Decimal("400.00"))
# reverse the credit so later balance checks stay as written
WalletEntry.objects.create(provider=worker, entry_type="correction",
                           amount=Decimal("-400"), note="test reverse UTR credit")

# 3 failed payment
b3 = make_booking()
r = c.post(f"/api/v1/provider/bookings/{b3.ref_code}/request-payment/",
           data="{}", content_type="application/json")
r = webhook(r.json()["order_id"], status="failed", gw="gw-fail-1-"+RUN)
b3.refresh_from_db()
check("failed payment stays pending/unpaid",
      r.status_code == 200 and b3.payment_status == "pending"
      and wallet_balance(worker) == Decimal("300.00"))

# 4 dues block >500
WalletEntry.objects.create(provider=worker, entry_type="correction",
                           amount=Decimal("-900"), note="test dues")
check("due >500", wallet_balance(worker) == Decimal("-600.00"))
b4 = make_booking(status="requested")
r = c.post(f"/api/v1/provider/bookings/{b4.ref_code}/status/",
           data=json.dumps({"status": "accepted"}), content_type="application/json")
check("accept blocked when due >500", r.status_code == 403, str(r.content))
# pay dues via webhook
r = c.post("/api/v1/provider/pay-dues/", data="{}", content_type="application/json")
d = r.json()
check("pay dues QR 600 test", r.status_code == 200 and d["amount"] == "600.00")
webhook(d["order_id"], gw="gw-dues-1-"+RUN, amount="600.00")
check("dues cleared by webhook", wallet_balance(worker) == Decimal("0.00"),
      str(wallet_balance(worker)))

# 5 payout hold + finance UTR + reject reversal
WalletEntry.objects.create(provider=worker, entry_type="correction",
                           amount=Decimal("400"), note="test credit")
r = c.post("/api/v1/provider/payout/", data=json.dumps({"amount": "0"}),
           content_type="application/json")
check("payout zero rejected", r.status_code == 400)
r = c.post("/api/v1/provider/payout/",
           data=json.dumps({"amount": "0.60", "upi_id": "worker@upi"}),
           content_type="application/json")
check("payout Rs.0.60 allowed (no minimum)",
      r.status_code == 200 and wallet_balance(worker) == Decimal("399.40"),
      str(r.content))
r = c.post("/api/v1/provider/payout/",
           data=json.dumps({"amount": "299.40", "upi_id": "worker@upi"}),
           content_type="application/json")
pid = r.json().get("id")
check("payout requested + held (balance 100)",
      r.status_code == 200 and wallet_balance(worker) == Decimal("100.00"))
r = c.post("/api/v1/provider/payout/",
           data=json.dumps({"amount": "300", "upi_id": "worker@upi"}),
           content_type="application/json")
check("double withdrawal blocked", r.status_code == 400)
sc = Client(HTTP_HOST="localhost"); sc.force_login(staff)
r = sc.post(f"/api/v1/admin/payout/{pid}/",
            data=json.dumps({"action": "paid"}), content_type="application/json")
check("payout paid needs UTR", r.status_code == 400)
r = sc.post(f"/api/v1/admin/payout/{pid}/",
            data=json.dumps({"action": "paid", "utr": "UTR123456"}),
            content_type="application/json")
check("payout paid with UTR", r.status_code == 200
      and PayoutRequest.objects.get(pk=pid).utr == "UTR123456")

# 6 refund + correction reason + finance CSV
r = sc.post(f"/api/v1/admin/refund/{b2.ref_code}/", data=json.dumps({}),
            content_type="application/json")
check("refund needs reason", r.status_code == 400)
before = wallet_balance(worker)
r = sc.post(f"/api/v1/admin/refund/{b2.ref_code}/",
            data=json.dumps({"reason": "customer complaint"}),
            content_type="application/json")
check("refund reverses earning", r.status_code == 200
      and wallet_balance(worker) == before - Decimal("400.00"))
r = sc.post("/api/v1/admin/correction/",
            data=json.dumps({"provider_id": worker.pk, "amount": "10"}),
            content_type="application/json")
check("correction needs reason", r.status_code == 400)
r = sc.get("/api/v1/admin/finance/csv/")
check("finance CSV", r.status_code == 200 and b"ledger" in r.content)
r = c.get("/api/v1/provider/earnings/")
d = r.json()
check("earnings page data", r.status_code == 200 and "payouts" in d and "jobs" in d
      and d["test_mode"] is True)

print(f"\n{passed} passed, {failed} failed")
# cleanup
User.objects.filter(username__startswith="paytest_").delete()
PaymentTransaction.objects.filter(gateway_txn_id__startswith="gw-").delete()
raise SystemExit(1 if failed else 0)
