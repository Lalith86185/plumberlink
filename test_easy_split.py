"""Cashfree Easy Split tests, API mocked. Fresh migrated DB:
DATABASE_URL=sqlite:////tmp/ffsplit.db python test_easy_split.py"""
import base64, hashlib, hmac, json, os, time
from decimal import Decimal
from unittest import mock
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
os.environ.update(CASHFREE_APP_ID="test-app", CASHFREE_SECRET_KEY="test-secret",
                  CASHFREE_ENV="sandbox", CASHFREE_EASY_SPLIT="1")
import django; django.setup()
from django.contrib.auth.models import User
from django.test import Client
from core import cashfree
from core.models import (Booking, CustomerProfile, PaymentTransaction,
                         ProviderProfile, Service, ServiceCategory, WalletEntry)
from core.payments import wallet_balance
passed = failed = 0
def check(name, cond, extra=""):
    global passed, failed
    passed, failed = passed + bool(cond), failed + (not cond)
    print(("PASS " if cond else "FAIL ") + name, "" if cond else extra)
RUN = str(int(time.time()))
cat, _ = ServiceCategory.objects.get_or_create(slug="estest", defaults={"name": "ESTest"})
svc, _ = Service.objects.get_or_create(category=cat, name="ES job",
                                       defaults={"base_price": Decimal("1000")})
wu = User.objects.create_user(f"es_worker_{RUN}", password="x")
worker = ProviderProfile.objects.create(user=wu, display_name="ES Worker",
                                        phone="9000000021", is_approved=True)
cu = User.objects.create_user(f"es_cust_{RUN}", password="x")
CustomerProfile.objects.create(user=cu, phone="9000000022")
booking = Booking.objects.create(provider=worker, customer=cu, customer_name="C",
    customer_phone="9000000022", service=svc, status="completed",
    quoted_amount=Decimal("1000"), material_amount=Decimal("200"))

calls = []
def fake_api(method, path, payload=None):
    calls.append((method, path, payload))
    if path == "/easy-split/vendors":
        return 200, {"vendor_id": payload["vendor_id"], "status": "ACTIVE"}
    if path == "/orders":
        return 200, {"payment_session_id": "sess1", "order_status": "ACTIVE"}
    if path.startswith("/orders/"):
        return 200, {"order_status": "PAID", "order_amount": 1200}
    raise AssertionError(path)

with mock.patch.object(cashfree, "_api", fake_api):
    # vendor create: full acct/PAN sent once, only last4 stored
    cashfree.create_vendor(worker, "123456789012", "SBIN0123456",
                           "ES Worker", "ABCDE1234F")
    worker.refresh_from_db()
    check("vendor active", worker.cashfree_vendor_status == "active")
    check("vendor id", worker.cashfree_vendor_id == f"ff_worker_{worker.pk}")
    check("bank last4 only", worker.bank_account_last4 == "9012")
    check("pan last4 only", worker.pan_last4 == "234F")
    check("full acct sent to cashfree",
          calls[0][2]["bank"]["account_number"] == "123456789012")
    # invalid IFSC rejected
    try:
        cashfree.create_vendor(worker, "123456789012", "BAD", "ES", "")
        check("bad ifsc rejected", False)
    except cashfree.CashfreeError:
        check("bad ifsc rejected", True)
    # order with split 80% service + materials = 1000 of 1200
    txn, sess = cashfree.create_cashfree_order(booking)
    order_payload = [c for c in calls if c[1] == "/orders"][0][2]
    check("order_splits present", order_payload.get("order_splits") ==
          [{"vendor_id": worker.cashfree_vendor_id, "amount": 1000.0}],
          str(order_payload.get("order_splits")))
    check("txn split pending", txn.split_status == "pending" and txn.vendor_id)
    # paid: no wallet credit (direct to bank)
    txn2, dup, state = cashfree.confirm_cashfree_paid(txn.order_id)
    check("paid", state == "paid")
    check("no wallet credit on split",
          not WalletEntry.objects.filter(booking=booking).exists()
          and wallet_balance(worker) == 0)
    # settlement webhook
    txn3, st = cashfree.apply_settlement_webhook(
        {"type": "VENDOR_SETTLEMENT_SUCCESS",
         "data": {"order": {"order_id": txn.order_id},
                  "settlement": {"vendor_id": worker.cashfree_vendor_id,
                                 "status": "SETTLED", "settlement_id": "stl1",
                                 "utr": "UTR123"}}})
    check("settled", st == "settled" and txn3.settlement_utr == "UTR123"
          and txn3.settled_at is not None)
    # earnings API
    c = Client(HTTP_HOST="localhost"); c.force_login(wu)
    e = c.get("/api/v1/provider/earnings/").json()
    check("earnings paid_to_bank", e["paid_to_bank"] in ("1000", "1000.00"), str(e))
    check("earnings pending 0", Decimal(e["pending_settlement"]) == 0)
    check("earnings bank last4", e["bank_account_last4"] == "9012")
    check("earnings txn settled", e["transactions"][0]["status"] == "settled")
    check("vendor status in earnings", e["vendor_status"] == "active")
    # vendor endpoint (already active, re-submit ok)
    r = c.post("/api/v1/provider/cashfree/vendor/",
               data=json.dumps({"account_number": "123456789012",
                                "ifsc": "SBIN0123456", "holder_name": "ES Worker",
                                "pan": "ABCDE1234F"}),
               content_type="application/json")
    check("vendor endpoint", r.status_code == 200
          and r.json()["vendor_status"] == "active", r.content[:200])

# split off -> normal order, wallet credit path
os.environ["CASHFREE_EASY_SPLIT"] = "0"
b2 = Booking.objects.create(provider=worker, customer=cu, customer_name="C",
    customer_phone="9000000022", service=svc, status="completed",
    quoted_amount=Decimal("1000"), material_amount=Decimal("0"))
with mock.patch.object(cashfree, "_api", fake_api):
    txn, _ = cashfree.create_cashfree_order(b2)
    check("no split when disabled", txn.split_status == "none")
    # pending activation when flag off
    cashfree.create_vendor(worker, "123456789012", "SBIN0123456", "ES Worker", "")
    worker.refresh_from_db()
    check("pending when not activated",
          worker.cashfree_vendor_status == "pending")
print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
