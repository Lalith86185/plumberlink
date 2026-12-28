"""PayU hosted checkout tests, verify API mocked.
Run with DATABASE_URL=sqlite temp."""
import hashlib
import json
import os
import time
from decimal import Decimal
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
os.environ["PAYU_MERCHANT_KEY"] = "testkey"
os.environ["PAYU_MERCHANT_SALT"] = "testsalt"
os.environ["PAYU_ENV"] = "test"
import django
django.setup()

from django.contrib.auth.models import User
from django.test import Client

from core import payu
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
    slug="putest", defaults={"name": "PUTest"})
svc, _ = Service.objects.get_or_create(
    category=cat, name="PUTest job", defaults={"base_price": Decimal("1000")})
wu = User.objects.create_user(f"pu_worker_{RUN}", password="x")
worker = ProviderProfile.objects.create(
    user=wu, display_name="PU Worker", phone="9" + RUN[-9:], is_approved=True)
cu = User.objects.create_user(f"cust_pu_{RUN}", password="x",
                              email="cust@example.com")
CustomerProfile.objects.create(user=cu, phone="8" + RUN[-9:])
booking = Booking.objects.create(
    provider=worker, customer=cu, customer_name="Cust",
    customer_phone="8" + RUN[-9:], service=svc, status="in_progress",
    quoted_amount=Decimal("1000"), material_amount=Decimal("200"))
c = Client(HTTP_HOST="localhost")
c.force_login(cu)

r = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/payu/initiate/",
           data="{}", content_type="application/json")
d = r.json()
check("initiate ok", r.status_code == 200, d)
check("action test url", d["action"] == "https://test.payu.in/_payment", d)
p = d["params"]
check("amount 1200.00 (1000+200 mat)", p["amount"] == "1200.00", p)
check("split worker 1000 comm 200",
      d["worker_amount"] == "1000.00" and d["commission_amount"] == "200.00", d)
check("salt not in params/response", "testsalt" not in json.dumps(d))
expected = hashlib.sha512(
    f"testkey|{p['txnid']}|1200.00|{p['productinfo']}|Cust|"
    f"cust@example.com|{booking.ref_code}|customer|||||||testsalt"
    .encode()).hexdigest()
# udf3-5 empty + 5 empties before salt = 8 empty fields after udf2
expected = hashlib.sha512("|".join(
    ["testkey", p["txnid"], "1200.00", p["productinfo"], "Cust",
     "cust@example.com", booking.ref_code, "customer"] + [""] * 8
    + ["testsalt"]).encode()).hexdigest()
check("request hash formula", p["hash"] == expected, p)
check("surl/furl backend", p["surl"].endswith("/api/v1/payments/payu/success/")
      and p["furl"].endswith("/api/v1/payments/payu/failure/"), p)
r2 = c.post(f"/api/v1/customer/bookings/{booking.ref_code}/payu/initiate/",
            data="{}", content_type="application/json")
check("retry new txnid", r2.json()["txnid"] != p["txnid"])


def callback(txnid, status="success", amount="1200.00", bad_hash=False):
    post = {"txnid": txnid, "status": status, "amount": amount,
            "productinfo": p["productinfo"], "firstname": "Cust",
            "email": "cust@example.com", "udf1": booking.ref_code,
            "udf2": "customer", "udf3": "", "udf4": "", "udf5": "",
            "key": "testkey", "mihpayid": "mih123", "mode": "UPI"}
    post["hash"] = "bad" if bad_hash else hashlib.sha512("|".join(
        ["testsalt", status] + [""] * 5
        + ["", "", "", "customer", booking.ref_code, "cust@example.com",
           "Cust", p["productinfo"], amount, txnid, "testkey"]
        ).encode()).hexdigest()
    return post


# Tampered hash + verify API says no record -> not paid, redirect failed
with mock.patch.object(payu, "_verify_api", return_value=None):
    resp = c.post("/api/v1/payments/payu/success/",
                  data=callback(p["txnid"], bad_hash=True))
check("bad hash redirects failed",
      resp.status_code == 303 and "payu=failed" in resp["Location"],
      resp["Location"])
booking.refresh_from_db()
check("not paid on bad hash", booking.payment_status != "paid")

# Amount mismatch with valid hash for that amount -> rejected
resp = c.post("/api/v1/payments/payu/success/",
              data=callback(p["txnid"], amount="1.00"))
check("amount mismatch rejected",
      resp.status_code == 303 and "payu=failed" in resp["Location"])
booking.refresh_from_db()
check("not paid on amount mismatch", booking.payment_status != "paid")

# Valid success callback -> paid, auto-complete, wallet 80%+materials
resp = c.post("/api/v1/payments/payu/success/", data=callback(p["txnid"]))
check("success redirects paid",
      resp.status_code == 303 and "payu=paid" in resp["Location"]
      and resp["Location"].startswith("https://fast-fix.in/"),
      resp["Location"])
booking.refresh_from_db()
check("job auto-completed", booking.status == "completed"
      and booking.payment_status == "paid")
check("wallet 1000", wallet_balance(worker) == Decimal("1000.00"),
      wallet_balance(worker))
txn = PaymentTransaction.objects.get(order_id=p["txnid"])
check("txn gateway payu paid", txn.gateway == "payu" and txn.status == "paid"
      and txn.gateway_txn_id == "mih123")

# Repeat callback duplicate-safe; failure callback never downgrades
resp = c.post("/api/v1/payments/payu/success/", data=callback(p["txnid"]))
check("repeat callback still paid", "payu=paid" in resp["Location"])
resp = c.post("/api/v1/payments/payu/failure/",
              data=callback(p["txnid"], status="failure"))
booking.refresh_from_db()
check("failure after paid no downgrade",
      booking.payment_status == "paid"
      and wallet_balance(worker) == Decimal("1000.00"))

# Verify API path on a fresh booking
booking2 = Booking.objects.create(
    provider=worker, customer=cu, customer_name="Cust",
    customer_phone="8" + RUN[-9:], service=svc, status="in_progress",
    quoted_amount=Decimal("500"), material_amount=Decimal("0"))
r3 = c.post(f"/api/v1/customer/bookings/{booking2.ref_code}/payu/initiate/",
            data="{}", content_type="application/json")
txnid3 = r3.json()["txnid"]
with mock.patch.object(payu, "_verify_api", return_value={
        "status": "success", "amt": "500.00", "mihpayid": "mih999",
        "mode": "CC"}):
    v = c.post(f"/api/v1/customer/bookings/{booking2.ref_code}/payu/verify/",
               data=json.dumps({"txnid": txnid3}),
               content_type="application/json")
check("verify_payment paid", v.json().get("status") == "paid", v.content)
booking2.refresh_from_db()
check("verify auto-completed", booking2.status == "completed"
      and booking2.payment_status == "paid")
check("wallet +400 = 1400", wallet_balance(worker) == Decimal("1400.00"),
      wallet_balance(worker))

# Health flags
h = c.get("/api/v1/health/")
check("health payu test", h.json()["features"].get("payu") is True
      and h.json()["features"].get("payu_env") == "test", h.content)

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
