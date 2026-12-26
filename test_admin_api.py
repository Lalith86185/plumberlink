"""Admin website API checks: v1 login/KYC + v2 roles/2FA/audit/etc."""
import json
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
django.setup()

from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client

from core.models import ProviderProfile

settings.ALLOWED_HOSTS.append("testserver")
passed, failed = [], []


def check(name, cond, detail=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail and not cond else ""))


User.objects.filter(username__in=["admintest_admin", "admintest_worker"]).delete()
admin = User.objects.create_user("admintest_admin", password="AdminTest-12345",
                                 is_staff=True, is_superuser=True)
wuser = User.objects.create_user("admintest_worker", password="WorkerTest-12345")
worker = ProviderProfile.objects.create(
    user=wuser, display_name="Admin Test Worker", phone="9000022222",
    aadhaar_last4="1234", pan_last4="234F", bank_account_last4="8901",
    bank_ifsc="SBIN0005943", is_approved=False)

c = Client()
r = c.get("/api/v1/admin/dashboard/")
check("dashboard needs login", r.status_code == 401)

r = c.post("/api/v1/admin/login/", data=json.dumps(
    {"username": "admintest_worker", "password": "WorkerTest-12345"}),
    content_type="application/json")
check("worker cannot admin-login", r.status_code == 401)

r = c.post("/api/v1/admin/login/", data=json.dumps(
    {"username": "admintest_admin", "password": "wrong-password"}),
    content_type="application/json")
check("wrong password rejected", r.status_code == 401)

r = c.post("/api/v1/admin/login/", data=json.dumps(
    {"username": "admintest_admin", "password": "AdminTest-12345"}),
    content_type="application/json")
token = r.json().get("token", "")
check("admin login gives token", r.status_code == 200 and bool(token))
H = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

r = c.get("/api/v1/admin/dashboard/", **H)
check("dashboard loads", r.status_code == 200 and "workers_pending" in r.json(),
      r.content.decode()[:200])

r = c.get("/api/v1/admin/workers/?tab=pending", **H)
check("pending worker listed",
      any(w["id"] == worker.id for w in r.json()["results"]))

r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "approve"}),
           content_type="application/json", **H)
check("approve blocked before KYC", r.status_code == 400
      and "Verify first" in r.json()["error"])

for action in ["verify_phone", "verify_aadhaar", "verify_pan", "verify_bank"]:
    r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
               data=json.dumps({"action": action}),
               content_type="application/json", **H)
    check(f"{action} ok", r.status_code == 200)

r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "approve"}),
           content_type="application/json", **H)
check("approve after KYC ok", r.status_code == 200
      and r.json()["worker"]["is_approved"] is True)

for path in ["/api/v1/admin/bookings/", "/api/v1/admin/customers/",
             "/api/v1/admin/support/", "/api/v1/admin/settings/",
             "/api/v1/admin/finance/"]:
    r = c.get(path, **H)
    check(f"{path} loads with token", r.status_code == 200,
          r.content.decode()[:200])

r = c.post("/api/v1/admin/settings/", data=json.dumps(
    {"commission_percent": "20"}), content_type="application/json", **H)
check("settings save ok", r.status_code == 200
      and r.json()["commission_percent"] == "20.00")


# ================= Admin v2 =================
import base64
import hashlib
import hmac as hmac_mod
import struct
import time
from decimal import Decimal

from core.models import (AdminAuditLog, AdminRole, Booking, Complaint,
                         CustomerProfile, Locality, Notification,
                         NotificationLog, PayoutRequest, Review, Service,
                         ServiceCategory)


def login_token(username, password):
    rr = c.post("/api/v1/admin/login/", data=json.dumps(
        {"username": username, "password": password}),
        content_type="application/json")
    return rr


def hdr(tok):
    return {"HTTP_AUTHORIZATION": f"Bearer {tok}"}


def make_staff(username, role):
    u = User.objects.create_user(username, password="TeamTest-12345",
                                 is_staff=True)
    AdminRole.objects.create(user=u, role=role)
    rr = login_token(username, "TeamTest-12345")
    return u, rr.json().get("token", ""), rr


User.objects.filter(username__startswith="admintest_").exclude(
    username__in=["admintest_admin", "admintest_worker"]).delete()

verifier, vtok, r = make_staff("admintest_verifier", "verifier")
check("verifier login role+perms", r.json().get("role") == "verifier"
      and "workers" in r.json()["permissions"]
      and "finance" not in r.json()["permissions"])
finance_u, ftok, r = make_staff("admintest_finance", "finance")
support_u, stok, r = make_staff("admintest_support", "support")

r = c.get("/api/v1/admin/finance/", **hdr(vtok))
check("verifier cannot finance", r.status_code == 403)
r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "suspend"}),
           content_type="application/json", **hdr(ftok))
check("finance cannot suspend worker", r.status_code == 403)
r = c.get("/api/v1/admin/workers/", **hdr(ftok))
check("finance cannot list workers", r.status_code == 403)
r = c.get("/api/v1/admin/dashboard/", **hdr(ftok))
check("finance can dashboard", r.status_code == 200
      and "pending_verifications" in r.json()
      and "open_complaints" in r.json() and "earnings" in r.json())
r = c.get("/api/v1/admin/team/", **hdr(stok))
check("support cannot team", r.status_code == 403)
r = c.get("/api/v1/admin/audit/", **hdr(vtok))
check("verifier cannot audit log", r.status_code == 403)

# --- verification reject/verify with date+reference ---
r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "reject_pan"}),
           content_type="application/json", **hdr(vtok))
check("reject doc needs reason", r.status_code == 400)
r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "reject_pan",
                            "reason": "Name mismatch"}),
           content_type="application/json", **hdr(vtok))
kyc = r.json()["worker"]["kyc"]
check("reject pan stores reason", r.status_code == 200
      and kyc["pan"]["verified"] is False
      and kyc["pan"]["rejection_reason"] == "Name mismatch"
      and kyc["pan"]["masked"] == "••••234F")
r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "verify_pan",
                            "reference": "PANREF-1"}),
           content_type="application/json", **hdr(vtok))
kyc = r.json()["worker"]["kyc"]
check("verify pan date+reference", r.status_code == 200
      and kyc["pan"]["verified"] is True
      and kyc["pan"]["verified_at"] is not None
      and kyc["pan"]["reference"] == "PANREF-1"
      and kyc["pan"]["rejection_reason"] == "")
r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "verify_bank"}),
           content_type="application/json", **hdr(vtok))
check("verify bank auto reference",
      r.json()["worker"]["kyc"]["bank"]["reference"].startswith("ADM-"))

# --- suspend / reactivate + customer visibility ---
worker.refresh_from_db()
from django.utils import timezone as _tz2
worker.is_available = True
worker.latitude, worker.longitude = 13.1005, 77.5963
worker.location_updated_at = _tz2.now()
worker.save(update_fields=["is_available", "latitude", "longitude",
                           "location_updated_at"])
r = c.get("/api/v1/providers/?q=Admin%20Test%20Worker")
check("approved worker visible to customers",
      any(p["id"] == worker.id for p in r.json()["results"]))
r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "suspend", "reason": "Complaints"}),
           content_type="application/json", **hdr(vtok))
check("suspend ok", r.status_code == 200
      and r.json()["worker"]["is_suspended"] is True)
r = c.get("/api/v1/providers/?q=Admin%20Test%20Worker")
check("suspended hidden from customer search",
      all(p["id"] != worker.id for p in r.json()["results"]))
r = c.get(f"/api/v1/providers/{worker.id}/")
check("suspended detail 404", r.status_code == 404)
wc = Client()
wc.force_login(wuser)
r = wc.post("/api/v1/provider/availability/",
            data=json.dumps({"online": True}),
            content_type="application/json")
check("suspended cannot go online", r.status_code == 403)
booking = Booking.objects.create(
    provider=worker, customer_name="Cust One", customer_phone="9000033333",
    status="requested")
r = wc.post(f"/api/v1/provider/bookings/{booking.ref_code}/status/",
            data=json.dumps({"status": "accepted"}),
            content_type="application/json")
check("suspended cannot accept job", r.status_code == 403)
r = c.post(f"/api/v1/admin/workers/{worker.id}/action/",
           data=json.dumps({"action": "reactivate"}),
           content_type="application/json", **hdr(vtok))
check("reactivate ok", r.status_code == 200
      and r.json()["worker"]["is_suspended"] is False)
check("approve/suspend notified worker in app",
      Notification.objects.filter(provider=worker).count() >= 2)

# --- customers: block / unblock / history ---
cust_user = User.objects.create_user("cust_9000033333", first_name="Cust One")
cust = CustomerProfile.objects.create(user=cust_user, phone="9000033333")
booking.customer = cust_user
booking.save(update_fields=["customer"])
r = c.get(f"/api/v1/admin/customers/{cust.id}/", **hdr(stok))
check("customer detail booking history", r.status_code == 200
      and any(b["ref"] == booking.ref_code for b in r.json()["bookings"]))
r = c.post(f"/api/v1/admin/customers/{cust.id}/action/",
           data=json.dumps({"action": "block", "reason": "Fake bookings"}),
           content_type="application/json", **hdr(stok))
check("customer block ok", r.status_code == 200
      and r.json()["customer"]["is_blocked"] is True)
r = c.post("/api/v1/customer/direct-login/", data=json.dumps(
    {"name": "Cust One", "phone": "9000033333"}),
    content_type="application/json")
check("blocked customer cannot direct-login", r.status_code == 403)
r = c.post("/api/v1/bookings/", data=json.dumps(
    {"customer_name": "Cust One", "customer_phone": "9000033333",
     "provider_id": worker.id}), content_type="application/json")
check("blocked customer cannot book", r.status_code == 403)
r = c.post(f"/api/v1/admin/customers/{cust.id}/action/",
           data=json.dumps({"action": "unblock"}),
           content_type="application/json", **hdr(stok))
check("customer unblock ok", r.status_code == 200
      and r.json()["customer"]["is_blocked"] is False)

# --- booking status + reassign ---
w2user = User.objects.create_user("admintest_worker2")
worker2 = ProviderProfile.objects.create(
    user=w2user, display_name="Second Worker", phone="9000044444",
    is_approved=True, is_available=True)
r = c.post(f"/api/v1/admin/bookings/{booking.ref_code}/action/",
           data=json.dumps({"action": "status", "status": "accepted"}),
           content_type="application/json", **hdr(stok))
check("admin booking status change", r.status_code == 200
      and r.json()["booking"]["status"] == "accepted")
r = c.post(f"/api/v1/admin/bookings/{booking.ref_code}/action/",
           data=json.dumps({"action": "status", "status": "bogus"}),
           content_type="application/json", **hdr(stok))
check("admin booking invalid status blocked", r.status_code == 400)
r = c.post(f"/api/v1/admin/bookings/{booking.ref_code}/action/",
           data=json.dumps({"action": "reassign", "provider_id": worker2.id}),
           content_type="application/json", **hdr(stok))
check("booking reassign ok", r.status_code == 200
      and r.json()["booking"]["worker_id"] == worker2.id)
check("reassign notified customer+worker",
      Notification.objects.filter(phone="9000033333").exists()
      and Notification.objects.filter(provider=worker2).exists())

# --- catalog: category / service / locality ---
r = c.post("/api/v1/admin/categories/", data=json.dumps(
    {"name": "Admintest Trade", "icon": "🧪", "tagline": "Testing"}),
    content_type="application/json", **H)
cat_id = r.json().get("category", {}).get("id")
check("category create", r.status_code == 200 and bool(cat_id))
r = c.post("/api/v1/admin/services/", data=json.dumps(
    {"name": "Admintest Service", "category_id": cat_id,
     "base_price": "499", "duration": "1 hour"}),
    content_type="application/json", **H)
svc_id = r.json().get("service", {}).get("id")
check("service create with rate", r.status_code == 200
      and r.json()["service"]["base_price"] == "499.00")
r = c.post(f"/api/v1/admin/services/{svc_id}/", data=json.dumps(
    {"base_price": "599"}), content_type="application/json", **H)
check("service rate edit", r.json()["service"]["base_price"] == "599.00")
r = c.post("/api/v1/admin/localities/", data=json.dumps(
    {"name": "Admintest Area", "city": "Bengaluru"}),
    content_type="application/json", **H)
loc_id = r.json().get("locality", {}).get("id")
check("locality create", r.status_code == 200 and bool(loc_id))
r = c.post("/api/v1/admin/categories/", data=json.dumps(
    {"name": "Nope"}), content_type="application/json", **hdr(stok))
check("support cannot edit catalog", r.status_code == 403)

# --- complaints + repeat offender + reviews ---
for i in range(3):
    r = c.post("/api/v1/admin/complaints/", data=json.dumps(
        {"customer_name": "Cust One", "customer_phone": "9000033333",
         "booking_ref": booking.ref_code, "category": "quality",
         "message": f"Bad work {i}"}), content_type="application/json",
        **hdr(stok))
check("complaint create", r.status_code == 201)
check("repeat offender flagged",
      r.json()["complaint"]["repeat_offender"] is True
      and r.json()["complaint"]["customer_complaints"] == 3)
cmp_id = r.json()["complaint"]["id"]
r = c.post(f"/api/v1/admin/complaints/{cmp_id}/action/", data=json.dumps(
    {"status": "resolved", "resolution": "Refund given"}),
    content_type="application/json", **hdr(stok))
check("complaint resolve", r.status_code == 200
      and r.json()["complaint"]["status"] == "resolved")
review = Review.objects.create(booking=booking, provider=worker2,
                               customer_name="Cust One", rating=1,
                               comment="Fake")
r = c.get("/api/v1/admin/reviews/", **hdr(stok))
check("reviews list", any(x["id"] == review.id for x in r.json()["results"]))
r = c.post(f"/api/v1/admin/reviews/{review.id}/delete/", data=json.dumps({}),
           content_type="application/json", **hdr(stok))
check("review delete", r.status_code == 200
      and not Review.objects.filter(pk=review.id).exists())

# --- notifications: app real, sms honest ---
before = Notification.objects.filter(provider=worker).count()
r = c.post("/api/v1/admin/notify/", data=json.dumps(
    {"channel": "app", "audience": "worker", "provider_id": worker.id,
     "title": "Hello worker", "body": "Test"}),
    content_type="application/json", **hdr(stok))
check("app notification sent", r.status_code == 200
      and r.json()["status"] == "sent_app"
      and Notification.objects.filter(provider=worker).count() == before + 1)
r = c.post("/api/v1/admin/notify/", data=json.dumps(
    {"channel": "sms", "audience": "customer", "phone": "9000033333",
     "title": "Hello", "body": "Test"}),
    content_type="application/json", **hdr(stok))
check("sms not_configured honest", r.status_code == 200
      and r.json()["status"] == "not_configured"
      and "NOT sent" in r.json()["message"]
      and NotificationLog.objects.filter(status="not_configured").exists())
r = c.post("/api/v1/admin/notify/", data=json.dumps(
    {"channel": "whatsapp", "audience": "all_workers",
     "title": "Hello", "body": "Test"}),
    content_type="application/json", **hdr(stok))
check("whatsapp not_configured honest",
      r.json()["status"] == "not_configured")

# --- reports + CSV ---
booking.service = Service.objects.get(pk=svc_id)
booking.locality = Locality.objects.get(pk=loc_id)
booking.status = "completed"
booking.final_amount = Decimal("1000")
booking.commission_amount = Decimal("200")
booking.worker_earning = Decimal("800")
booking.save()
r = c.get(f"/api/v1/admin/reports/?locality={loc_id}&service={svc_id}",
          **hdr(ftok))
check("report filter summary", r.status_code == 200
      and r.json()["summary"]["bookings"] == 1
      and r.json()["summary"]["commission"] == "200.00")
r = c.get(f"/api/v1/admin/reports/csv/?locality={loc_id}", **hdr(ftok))
check("report CSV export", r.status_code == 200
      and r["Content-Type"].startswith("text/csv")
      and booking.ref_code in r.content.decode())
r = c.get("/api/v1/admin/reports/", **hdr(vtok))
check("verifier cannot reports", r.status_code == 403)

# --- finance: payout audit + failed sections ---
payout = PayoutRequest.objects.create(provider=worker, amount=Decimal("100"),
                                      upi_id="worker@upi")
r = c.post(f"/api/v1/admin/payout/{payout.id}/", data=json.dumps(
    {"action": "paid", "utr": "UTR123"}), content_type="application/json",
    **hdr(ftok))
check("finance payout paid", r.status_code == 200
      and r.json()["status"] == "paid")
r = c.get("/api/v1/admin/finance/", **hdr(ftok))
check("finance failed/refund sections", r.status_code == 200
      and "failed_payments" in r.json() and "failed_transfers" in r.json()
      and "refunds" in r.json() and "summary" in r.json())
check("audit has approve/settings/payout",
      AdminAuditLog.objects.filter(action="worker_approve").exists()
      and AdminAuditLog.objects.filter(action="settings_save").exists()
      and AdminAuditLog.objects.filter(action="payout_paid").exists()
      and AdminAuditLog.objects.filter(action="login_success").exists())
r = c.get("/api/v1/admin/audit/", **H)
check("owner audit list", r.status_code == 200
      and len(r.json()["results"]) > 0)

# --- team management ---
r = c.post("/api/v1/admin/team/create/", data=json.dumps(
    {"username": "admintest_newbie", "password": "NewbieTest-12345",
     "role": "verifier"}), content_type="application/json", **H)
newbie_id = r.json().get("member", {}).get("id")
check("team create", r.status_code == 201 and bool(newbie_id)
      and "password" not in r.json()["member"])
r = c.post(f"/api/v1/admin/team/{newbie_id}/action/", data=json.dumps(
    {"action": "role", "role": "finance"}), content_type="application/json",
    **H)
check("team role change", r.json()["member"]["role"] == "finance")
r = c.post(f"/api/v1/admin/team/{newbie_id}/action/", data=json.dumps(
    {"action": "deactivate"}), content_type="application/json", **H)
check("team deactivate", r.json()["member"]["is_active"] is False)
r = login_token("admintest_newbie", "NewbieTest-12345")
check("deactivated cannot login", r.status_code == 401)


# --- 2FA ---
def totp_now(secret):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = int(time.time() // 30)
    digest = hmac_mod.new(key, struct.pack(">Q", counter),
                          hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1000000:06d}"


r = c.post("/api/v1/admin/2fa/setup/", data=json.dumps({}),
           content_type="application/json", **hdr(stok))
secret = r.json().get("secret", "")
check("2fa setup returns secret+uri", r.status_code == 200 and bool(secret)
      and r.json()["otpauth_uri"].startswith("otpauth://totp/"))
r = c.post("/api/v1/admin/2fa/confirm/", data=json.dumps(
    {"totp_code": "000000"}), content_type="application/json", **hdr(stok))
check("2fa confirm wrong code blocked", r.status_code == 400)
r = c.post("/api/v1/admin/2fa/confirm/", data=json.dumps(
    {"totp_code": totp_now(secret)}), content_type="application/json",
    **hdr(stok))
check("2fa confirm ok", r.status_code == 200 and r.json()["enabled"] is True)
r = login_token("admintest_support", "TeamTest-12345")
check("login requires 2fa code", r.status_code == 200
      and r.json().get("two_factor_required") is True
      and "token" not in r.json())
r = c.post("/api/v1/admin/login/", data=json.dumps(
    {"username": "admintest_support", "password": "TeamTest-12345",
     "totp_code": totp_now(secret)}), content_type="application/json")
check("login with 2fa code ok", r.status_code == 200
      and bool(r.json().get("token")))
stok2 = r.json()["token"]
r = c.post("/api/v1/admin/2fa/disable/", data=json.dumps(
    {"totp_code": totp_now(secret)}), content_type="application/json",
    **hdr(stok2))
check("2fa disable ok", r.status_code == 200
      and r.json()["enabled"] is False)

# cleanup v2 data
Complaint.objects.filter(customer_phone="9000033333").delete()
Booking.objects.filter(pk=booking.pk).delete()
Service.objects.filter(pk=svc_id).delete()
ServiceCategory.objects.filter(pk=cat_id).delete()
Locality.objects.filter(pk=loc_id).delete()
User.objects.filter(username__startswith="admintest_").exclude(
    username__in=["admintest_admin", "admintest_worker"]).delete()
User.objects.filter(username="cust_9000033333").delete()

User.objects.filter(username__in=["admintest_admin", "admintest_worker"]).delete()
print(f"\n{len(passed)} passed, {len(failed)} failed")
raise SystemExit(1 if failed else 0)
