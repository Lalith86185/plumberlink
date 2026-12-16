"""Customer app + Pro app PWA shell checks (screens over API v1)."""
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


c = Client()
r = c.get("/app/")
html = r.content.decode()
check("customer app 200", r.status_code == 200)
check("customer app has home/book/track screens",
      all(x in html for x in ["view-home", "view-book", "view-track", "Find Professionals"]))
check("customer app manifest linked", "manifest-customer" in html)

r = c.get("/pro-app/")
html = r.content.decode()
check("pro app 200", r.status_code == 200)
check("pro app has login/jobs/profile screens",
      all(x in html for x in ["view-login", "view-jobs", "view-profile", "Professional login"]))
check("pro app manifest linked", "manifest-pro" in html)

for url in ["/app/sw.js", "/pro-app/sw.js",
            "/static/core/manifest-customer.webmanifest",
            "/static/core/manifest-pro.webmanifest",
            "/static/core/customer.js", "/static/core/pro.js",
            "/static/core/app.css"]:
    r = c.get(url)
    check(f"asset {url} 200", r.status_code == 200, f"got {r.status_code}")

# Pro login API: approved pro gets in, wrong password / non-pro blocked.
User.objects.filter(username="apptestpro").delete()
user = User.objects.create_user("apptestpro", password="test-pass-123")
ProviderProfile.objects.create(user=user, display_name="App Test Pro",
                               phone="9000022222", is_approved=True)

r = c.post("/api/v1/provider/login/", data=json.dumps(
    {"username": "apptestpro", "password": "wrong"}),
    content_type="application/json")
check("pro login wrong password 401", r.status_code == 401)

r = c.post("/api/v1/provider/login/", data=json.dumps(
    {"username": "apptestpro", "password": "test-pass-123"}),
    content_type="application/json")
check("pro login ok", r.status_code == 200 and
      r.json()["provider"]["display_name"] == "App Test Pro", r.content.decode()[:200])

r = c.get("/api/v1/provider/me/")
check("pro me after login", r.status_code == 200)

r = c.post("/api/v1/provider/logout/", data="{}", content_type="application/json")
check("pro logout ok", r.status_code == 200)
r = c.get("/api/v1/provider/me/")
check("pro me blocked after logout", r.status_code == 401)

User.objects.filter(username="apptestpro").delete()

# Worker registration: phone + what work + Aadhaar last4 + DigiLocker consent.
User.objects.filter(username="regtestpro").delete()
base = {"display_name": "Reg Test", "username": "regtestpro",
        "password": "test-pass-123", "phone": "9876543210",
        "work": ["electrician"], "aadhaar_last4": "1234",
        "digilocker_consent": True}
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {**base, "aadhaar_last4": "123456789012"}), content_type="application/json")
check("full Aadhaar number rejected (last4 only)", r.status_code == 400)
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {**base, "work": []}), content_type="application/json")
check("registration without work rejected", r.status_code == 400)
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {**base, "digilocker_consent": False}), content_type="application/json")
check("registration without DigiLocker consent rejected", r.status_code == 400)
r = c.post("/api/v1/provider/register/", data=json.dumps(base),
           content_type="application/json")
check("worker registration ok", r.status_code == 201, r.content.decode()[:200])
check("new worker not Aadhaar-verified yet",
      r.json()["provider"]["aadhaar_verified"] is False)
prof = ProviderProfile.objects.get(user__username="regtestpro")
check("worker stored last4 + phone + work, pending approval",
      prof.aadhaar_last4 == "1234" and prof.phone == "9876543210"
      and not prof.is_approved
      and "electrician" in [c.slug for c in prof.categories])
User.objects.filter(username="regtestpro").delete()

print(f"\n{len(passed)} passed, {len(failed)} failed")
raise SystemExit(1 if failed else 0)
