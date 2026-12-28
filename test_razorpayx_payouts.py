"""RazorpayX Payouts mock tests. Run: venv python test_razorpayx_payouts.py"""
import hashlib
import hmac
import json
import os
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
os.environ["RAZORPAYX_PAYOUTS"] = "1"
os.environ["RAZORPAYX_ACCOUNT_NUMBER"] = "2323230000000000"
os.environ["RAZORPAY_KEY_ID"] = "rzp_test_x"
os.environ["RAZORPAY_KEY_SECRET"] = "test-secret"
os.environ["RAZORPAYX_WEBHOOK_SECRET"] = "wh-secret"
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

User.objects.filter(username__startswith="rzx_").delete()
wu = User.objects.create_user("rzx_worker", password="x")
worker = ProviderProfile.objects.create(user=wu, display_name="RZX Worker",
    phone="9000000022", is_approved=True, upi_id="worker@upi",
    bank_holder_name="RZX Worker", bank_ifsc="SBIN0001234")
staff = User.objects.create_user("rzx_staff", password="x", is_staff=True)
AdminRole.objects.create(user=staff, role="finance")
WalletEntry.objects.create(provider=worker, entry_type="correction",
                           amount=Decimal("100"), note="credit")
c = Client(HTTP_HOST="localhost"); c.force_login(wu)
sc = Client(HTTP_HOST="localhost"); sc.force_login(staff)

r = c.post("/api/v1/provider/payout/", data=json.dumps(
    {"amount": "0.60", "upi_id": "worker@upi"}), content_type="application/json")
pid = r.json().get("id")
check("withdraw Rs.0.60 requested (any amount)", r.status_code == 200, str(r.content))
r = sc.get("/api/v1/admin/finance/")
check("admin sees payout + razorpayx flag", any(
    p["id"] == pid for p in r.json()["payouts"])
    and r.json()["razorpayx_payouts"] is True)

calls = []
state = {"status": "queued"}
def fake_api(method, path, payload=None, idempotency_key=None):
    calls.append((method, path, payload, idempotency_key))
    if path == "/contacts":
        return 200, {"id": "cont_1"}
    if path == "/fund_accounts":
        return 200, {"id": "fa_1"}
    if path == "/payouts":
        return 200, {"id": "pout_1", "status": "queued"}
    return 200, {"id": "pout_1", "status": state["status"], "utr": "UTRRZX1"}

with patch("core.razorpayx._api", side_effect=fake_api):
    r = sc.post(f"/api/v1/admin/payout/{pid}/", data=json.dumps(
        {"action": "pay_razorpayx"}), content_type="application/json")
    p = PayoutRequest.objects.get(pk=pid)
    check("pay via razorpayx -> processing", r.status_code == 200
          and p.status == "processing" and p.method == "razorpayx", str(r.content))
    check("contact+fund+payout calls, UPI, 60 paise, idempotency",
          [x[1] for x in calls] == ["/contacts", "/fund_accounts", "/payouts"]
          and calls[1][2]["account_type"] == "vpa"
          and calls[1][2]["vpa"]["address"] == "worker@upi"
          and calls[2][2]["amount"] == 60 and calls[2][2]["mode"] == "UPI"
          and calls[2][2]["account_number"] == "2323230000000000"
          and calls[2][3] == f"ff-payout-{pid}")
    r = sc.post(f"/api/v1/admin/payout/{pid}/", data=json.dumps(
        {"action": "pay_razorpayx"}), content_type="application/json")
    check("double pay no second payout",
          len([x for x in calls if x[1] == "/payouts"]) == 1)
    state["status"] = "processed"
    r = sc.post(f"/api/v1/admin/payout/{pid}/", data=json.dumps(
        {"action": "check_razorpayx"}), content_type="application/json")
    p.refresh_from_db()
    check("poll processed -> paid + UTR", p.status == "paid" and p.utr == "UTRRZX1")
    check("contact/fund stored for reuse",
          worker.__class__.objects.get(pk=worker.pk).razorpay_contact_id == "cont_1")

# bank payout: transient account number, last4 only stored
r = c.post("/api/v1/provider/payout/", data=json.dumps(
    {"amount": "5", "upi_id": "worker@upi"}), content_type="application/json")
pid2 = r.json().get("id")
calls.clear(); state["status"] = "queued"
with patch("core.razorpayx._api", side_effect=fake_api):
    r = sc.post(f"/api/v1/admin/payout/{pid2}/", data=json.dumps(
        {"action": "pay_razorpayx",
         "bank": {"account_number": "123456789012", "ifsc": "SBIN0001234",
                  "holder": "RZX Worker"}}), content_type="application/json")
    p2 = PayoutRequest.objects.get(pk=pid2)
    check("bank payout IMPS, contact reused",
          r.status_code == 200 and p2.status == "processing"
          and [x[1] for x in calls] == ["/fund_accounts", "/payouts"]
          and calls[0][2]["account_type"] == "bank_account"
          and calls[1][2]["mode"] == "IMPS" and calls[1][2]["amount"] == 500,
          str(r.content))
    w = ProviderProfile.objects.get(pk=worker.pk)
    check("only last4 stored", w.bank_account_last4 == "9012")
    # signed webhook settles it
    state["status"] = "processed"
    body = json.dumps({"event": "payout.processed", "payload": {
        "payout": {"entity": {"id": "pout_1"}}}}).encode()
    sig = hmac.new(b"wh-secret", body, hashlib.sha256).hexdigest()
    r = Client(HTTP_HOST="localhost").post(
        "/api/v1/payments/razorpayx/payout-webhook/", data=body,
        content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=sig)
    p2.refresh_from_db()
    check("webhook processed -> paid", r.status_code == 200 and p2.status == "paid")
    r = Client(HTTP_HOST="localhost").post(
        "/api/v1/payments/razorpayx/payout-webhook/", data=body,
        content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="bad")
    check("webhook bad signature 401", r.status_code == 401)

# gate off -> 503 with fallback message
r = c.post("/api/v1/provider/payout/", data=json.dumps(
    {"amount": "1", "upi_id": "worker@upi"}), content_type="application/json")
pid3 = r.json().get("id")
with patch.dict(os.environ, {"RAZORPAYX_PAYOUTS": "0"}):
    r = sc.post(f"/api/v1/admin/payout/{pid3}/", data=json.dumps(
        {"action": "pay_razorpayx"}), content_type="application/json")
    check("gate off 503 fallback", r.status_code == 503
          and "Cashfree" in r.json()["error"], str(r.content))

print(f"\n{passed}/{passed+failed} PASS")
raise SystemExit(1 if failed else 0)
