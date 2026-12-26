"""Separate admin website API checks: login token, dashboard, KYC approve."""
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

User.objects.filter(username__in=["admintest_admin", "admintest_worker"]).delete()
print(f"\n{len(passed)} passed, {len(failed)} failed")
raise SystemExit(1 if failed else 0)
