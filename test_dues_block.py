"""Dues >Rs.100 force offline. Run after migrate on a throwaway DB."""
import json, os
from decimal import Decimal
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
import django; django.setup()
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from core.models import Booking, ProviderProfile, Service, ServiceCategory, WalletEntry
from core.api import _nearest_candidates

passed = failed = 0
def check(name, cond, extra=""):
    global passed, failed
    print(("PASS" if cond else "FAIL"), name, extra if not cond else "")
    passed, failed = passed + bool(cond), failed + (not cond)

User.objects.filter(username="duestest_worker").delete()
cat, _ = ServiceCategory.objects.get_or_create(slug="duestest", defaults={"name": "DuesTest"})
svc, _ = Service.objects.get_or_create(category=cat, name="DuesTest job",
                                       defaults={"base_price": Decimal("500")})
u = User.objects.create_user("duestest_worker", password="x")
w = ProviderProfile.objects.create(user=u, display_name="Dues Worker", phone="9000000011",
    is_approved=True, is_available=True, latitude=13.1, longitude=77.59,
    location_updated_at=timezone.now(), aadhaar_verified=True)
w.offered_services.create(service=svc)
WalletEntry.objects.create(provider=w, entry_type="commission_due",
                           amount=Decimal("-159.60"), note="test dues")
req = Booking.objects.create(provider=w, customer_name="C", customer_phone="9000000012",
                             service=svc, status="requested", offered_at=timezone.now())
c = Client(HTTP_HOST="localhost"); c.force_login(u)

r = c.get("/api/v1/providers/?lat=13.1&lng=77.59")
check("customer list hides dues-blocked", all(x["id"] != w.id for x in r.json()["results"]), r.content[:200])
w.refresh_from_db(); check("forced offline by list", w.is_available is False)
check("nearest candidates empty", _nearest_candidates(13.1, 77.59, service=svc) == [])
r = c.get("/api/v1/provider/bookings/?status=requested")
check("new orders hidden", r.json()["total"] == 0, r.content[:200])
r = c.post("/api/v1/provider/availability/", json.dumps({"online": True}),
           content_type="application/json")
check("cannot go online", r.status_code == 403 and r.json()["online"] is False, r.content[:200])
r = c.post(f"/api/v1/provider/bookings/{req.ref_code}/status/",
           json.dumps({"status": "accepted"}), content_type="application/json")
check("cannot accept", r.status_code == 403, r.content[:200])
r = c.get("/api/v1/provider/me/")
check("me offline+blocked", r.json()["is_available"] is False and r.json()["dues_blocked"] is True)
r = c.get("/api/v1/provider/earnings/")
check("earnings blocked flag", r.json()["blocked"] is True, r.content[:200])

# Boundary: exactly Rs.100 dues is allowed (rule is >100).
WalletEntry.objects.create(provider=w, entry_type="dues_paid:test",
                           amount=Decimal("59.60"), note="pay to boundary")
w.location_updated_at = timezone.now(); w.save()
r = c.post("/api/v1/provider/availability/", json.dumps({"online": True}),
           content_type="application/json")
check("exactly 100 can go online", r.status_code == 200 and r.json()["online"] is True, r.content[:200])
r = c.get("/api/v1/provider/bookings/?status=requested")
check("new orders visible at 100", r.json()["total"] == 1, r.content[:200])

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
