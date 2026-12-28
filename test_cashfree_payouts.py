"""Cashfree Payouts mock tests. Run: venv python test_cashfree_payouts.py"""
import json
import os
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
os.environ["CASHFREE_PAYOUTS"] = "1"
os.environ["CASHFREE_APP_ID"] = "test-app"
os.environ["CASHFREE_SECRET_KEY"] = "test-secret"
import django
django.setup()
from django.contrib.auth.models import User
from django.test import Client
from core.models import AdminRole, PayoutRequest, ProviderProfile, WalletEntry

passed = failed = 0
def check(name, cond, extra=""):
    global passed, failed
    print(("PASS" if cond else "FAIL"), name, extra if not cond else "")
    passed, failed = passed + bool(cond), failed + (not cond)

User.objects.filter(username__startswith="cfpay_").delete()
wu = User.objects.create_user("cfpay_worker", password="x")
worker = ProviderProfile.objects.create(user=wu, display_name="CF Worker",
    phone="9000000011", is_approved=True, upi_id="worker@upi")
staff = User.objects.create_user("cfpay_staff", password="x", is_staff=True)
AdminRole.objects.create(user=staff, role="finance")
WalletEntry.objects.create(provider=worker, entry_type="correction",
                           amount=Decimal("100"), note="credit")
c = Client(HTTP_HOST="localhost"); c.force_login(wu)
sc = Client(HTTP_HOST="localhost"); sc.force_login(staff)

# worker withdraw Rs.1 -> admin request appears
r = c.post("/api/v1/provider/payout/", data=json.dumps(
    {"amount": "1", "upi_id": "worker@upi"}), content_type="application/json")
pid = r.json().get("id")
check("withdraw Rs.1 requested", r.status_code == 200, str(r.content))
r = sc.get("/api/v1/admin/finance/")
check("admin sees payout + cashfree flag", any(
    p["id"] == pid and p["status"] == "requested" for p in r.json()["payouts"])
    and r.json()["cashfree_payouts"] is True)

calls = []
def fake_api(method, path, payload=None):
    calls.append((method, path, payload))
    if path == "/beneficiary":
        return 200, {"beneficiary_id": payload["beneficiary_id"]}
    if path == "/transfers":
        return 200, {"transfer_id": payload["transfer_id"],
                     "cf_transfer_id": "999", "status": "RECEIVED"}
    return 200, {"transfer_id": "FFPAYOUT_%d" % pid, "status": "SUCCESS",
                 "transfer_utr": "UTRCF123"}

with patch("core.cashfree_payouts._api", side_effect=fake_api):
    r = sc.post(f"/api/v1/admin/payout/{pid}/", data=json.dumps(
        {"action": "pay_cashfree"}), content_type="application/json")
    p = PayoutRequest.objects.get(pk=pid)
    check("pay via cashfree -> processing", r.status_code == 200
          and p.status == "processing" and p.method == "cashfree", str(r.content))
    check("beneficiary+transfer calls", [x[1] for x in calls] ==
          ["/beneficiary", "/transfers"]
          and calls[0][2]["beneficiary_instrument_details"]["vpa"] == "worker@upi"
          and calls[1][2]["transfer_mode"] == "upi"
          and calls[1][2]["transfer_amount"] == 1.0)
    r = sc.post(f"/api/v1/admin/payout/{pid}/", data=json.dumps(
        {"action": "pay_cashfree"}), content_type="application/json")
    check("double pay no second transfer",
          len([x for x in calls if x[1] == "/transfers"]) == 1)
    r = sc.post(f"/api/v1/admin/payout/{pid}/", data=json.dumps(
        {"action": "check_cashfree"}), content_type="application/json")
    p.refresh_from_db()
    check("poll SUCCESS -> paid + UTR", p.status == "paid" and p.utr == "UTRCF123")

# Rs.0.60: cashfree blocked (min Rs.1), manual UTR works
r = c.post("/api/v1/provider/payout/", data=json.dumps(
    {"amount": "0.60", "upi_id": "worker@upi"}), content_type="application/json")
pid2 = r.json().get("id")
check("withdraw Rs.0.60 requested", r.status_code == 200, str(r.content))
with patch("core.cashfree_payouts._api", side_effect=fake_api):
    r = sc.post(f"/api/v1/admin/payout/{pid2}/", data=json.dumps(
        {"action": "pay_cashfree"}), content_type="application/json")
    check("Rs.0.60 cashfree blocked min Rs.1", r.status_code == 400
          and "minimum is ₹1" in r.json()["error"], str(r.content))
r = sc.post(f"/api/v1/admin/payout/{pid2}/", data=json.dumps(
    {"action": "paid", "utr": "MANUAL1"}), content_type="application/json")
check("Rs.0.60 manual UTR paid", r.status_code == 200
      and PayoutRequest.objects.get(pk=pid2).status == "paid")

# gate off -> 503 fallback message
r = c.post("/api/v1/provider/payout/", data=json.dumps(
    {"amount": "5", "upi_id": "worker@upi"}), content_type="application/json")
pid3 = r.json().get("id")
with patch.dict(os.environ, {"CASHFREE_PAYOUTS": "0"}):
    r = sc.post(f"/api/v1/admin/payout/{pid3}/", data=json.dumps(
        {"action": "pay_cashfree"}), content_type="application/json")
    check("gate off 503 manual fallback", r.status_code == 503
          and "Mark paid" in r.json()["error"], str(r.content))

# webhook triggers fetch, body alone never pays
PayoutRequest.objects.filter(pk=pid3).update(status="processing",
                                             transfer_id="FFPAYOUT_X")
with patch("core.cashfree_payouts._api", side_effect=fake_api):
    r = Client(HTTP_HOST="localhost").post(
        "/api/v1/payments/cashfree/payout-webhook/",
        data=json.dumps({"data": {"transfer_id": "FFPAYOUT_X",
                                  "status": "FAILED"}}),
        content_type="application/json")
    check("webhook fetch SUCCESS pays (body ignored)",
          PayoutRequest.objects.get(pk=pid3).status == "paid")

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
