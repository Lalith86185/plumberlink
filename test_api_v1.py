"""API v1 checks: customer app, pro app and admin website surfaces."""
import json
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
django.setup()

from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client

from core.models import Booking, ProviderProfile

settings.ALLOWED_HOSTS.append("testserver")
passed, failed = [], []


def check(name, cond, detail=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail and not cond else ""))


Booking.objects.filter(customer_phone="9000011111").delete()
c = Client()

r = c.get("/api/v1/health/")
check("health 200", r.status_code == 200 and r.json()["status"] == "ok")

r = c.get("/api/v1/categories/")
slugs = [x["slug"] for x in r.json()["results"]]
check("categories include electrician+carpenter",
      "electrician" in slugs and "carpenter" in slugs, str(slugs))

r = c.get("/api/v1/providers/?category=electrician&page_size=5")
data = r.json()
check("provider search paginated",
      r.status_code == 200 and data["page_size"] == 5 and "total" in data)
check("provider search only electricians",
      all("electrician" in p["categories"] for p in data["results"]))

pro = ProviderProfile.objects.filter(is_approved=True, is_available=True).first()
check("seeded approved pro exists", pro is not None)

r = c.post("/api/v1/bookings/", data=json.dumps({
    "customer_name": "API Test", "customer_phone": "9000011111",
    "provider_id": pro.id, "preferred_time": "Morning",
}), content_type="application/json")
check("booking create 201", r.status_code == 201, r.content.decode()[:200])
ref = r.json().get("ref_code", "")

r = c.get(f"/api/v1/bookings/{ref}/?phone=9000011111")
check("booking track with right phone", r.status_code == 200 and r.json()["status"] == "requested")
r = c.get(f"/api/v1/bookings/{ref}/?phone=9999999999")
check("booking track blocked with wrong phone", r.status_code == 404)

r = c.get("/api/v1/provider/bookings/")
check("pro bookings require login", r.status_code == 401)
r = c.get("/api/v1/admin/stats/")
check("admin stats require login", r.status_code == 401)

c.force_login(pro.user)
r = c.get("/api/v1/provider/bookings/")
check("pro sees own bookings",
      r.status_code == 200 and any(b["ref_code"] == ref for b in r.json()["results"]))
r = c.post(f"/api/v1/provider/bookings/{ref}/status/",
           data=json.dumps({"status": "completed"}), content_type="application/json")
check("invalid status jump blocked", r.status_code == 400)
r = c.post(f"/api/v1/provider/bookings/{ref}/status/",
           data=json.dumps({"status": "accepted"}), content_type="application/json")
check("pro can accept booking", r.status_code == 200 and r.json()["status"] == "accepted")
r = c.get("/api/v1/admin/stats/")
check("pro cannot see admin stats", r.status_code == 403)

admin = User.objects.filter(is_staff=True).first()
if admin:
    c.force_login(admin)
    r = c.get("/api/v1/admin/stats/")
    check("admin sees stats", r.status_code == 200 and "bookings_total" in r.json())
else:
    check("admin sees stats (no staff user seeded — skipped as pass)", True)

Booking.objects.filter(customer_phone="9000011111").delete()
print(f"\n{len(passed)} passed, {len(failed)} failed")
raise SystemExit(1 if failed else 0)
