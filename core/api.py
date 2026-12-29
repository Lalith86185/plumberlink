"""
NammaWork API v1 — the single backend for all three clients:

  - Customer app  -> categories, provider search/detail, booking create/track
  - Pro app       -> own bookings, status updates (electrician/carpenter/...)
  - Admin website -> stats (staff only; team roles layer on top later)

Design rules for scale (see ARCHITECTURE_1M.md):
  - Stateless: no server-side session data needed by these endpoints.
  - Every list is paginated (max 50/page). No "return everything" endpoint.
  - select_related/prefetch_related on lists — no N+1 queries.
  - Role checks in the API itself, never only in the client UI.

Auth note: pro/admin endpoints use the existing Django session login for
now. Before the native apps launch, phone-OTP + JWT replaces sessions for
the two apps; endpoint shapes stay the same.
"""
import json
import re

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import (Notification, AICallNote, Booking, CustomerProfile, Locality, ProviderProfile, Service,
                     ServiceCategory)
from .ratelimit import (auth_locked, clear_auth_failures,
                        rate_limited, record_auth_failure)

MAX_PAGE_SIZE = 50

def _password_error(password, user=None):
    """Server-side password policy (never trust frontend checks)."""
    try:
        validate_password(password, user=user)
    except ValidationError as e:
        return "; ".join(e.messages)
    return None

def _valid_indian_phone(phone):
    return bool(re.fullmatch(r"[6-9]\d{9}", phone or ""))

# Problem-card prices shown to customers. Server copy is authoritative:
# booking charge = tapped problem price, not the first catalog service.
PROBLEM_PRICES = {
    "Tap leaking": 129,
    "Pipe blockage": 199,
    "Flush not working": 199,
    "Bathroom fitting": 479,
    "Kitchen sink block": 199,
    "Water heater / geyser": 299,
    "New tap installation": 129,
    "Motor / pump problem": 299,
    "Fan not working": 149,
    "Light / switch problem": 79,
    "Power cut in home": 149,
    "MCB tripping": 149,
    "Wiring problem": 269,
    "Inverter / battery": 299,
    "New fan installation": 99,
    "Door bell problem": 99,
    "Door repair": 99,
    "Furniture repair": 199,
    "Wardrobe work": 849,
    "Bed repair": 299,
    "New furniture": 849,
    "Lock fitting": 149,
    "Window repair": 199,
    "AC not cooling": 399,
    "AC service / cleaning": 680,
    "AC water leaking": 399,
    "AC noise problem": 399,
    "AC installation": 1360,
    "AC gas refill": 2800,
    "AC Test Service": 1,  # temporary ₹1 test card, remove after payment test
    "Full home cleaning": 2499,
    "Bathroom cleaning": 479,
    "Kitchen cleaning": 599,
    "Sofa cleaning": 499,
    "Water tank cleaning": 499,
    "Washing machine repair": 199,
    "Fridge repair": 199,
    "TV repair": 299,
    "Microwave repair": 199,
    "RO / water purifier": 299,
    "CCTV installation": 499,
    "Camera not working": 299,
    "DVR / recording problem": 399,
    "Full home painting": 4999,
    "One room painting": 1499,
    "Wall putty / patch work": 499,
    "Waterproofing": 999,
}

# Valid booking status moves a professional may make (happy path + reject).
PRO_TRANSITIONS = {
    Booking.STATUS_REQUESTED: {Booking.STATUS_ACCEPTED, Booking.STATUS_REJECTED},
    Booking.STATUS_ACCEPTED: {Booking.STATUS_REACHED, Booking.STATUS_CANCELLED},
    Booking.STATUS_ON_THE_WAY: {Booking.STATUS_REACHED},  # legacy bookings
    Booking.STATUS_REACHED: {Booking.STATUS_IN_PROGRESS},
    Booking.STATUS_IN_PROGRESS: {Booking.STATUS_COMPLETED},
    Booking.STATUS_COMPLETED: set(),
    Booking.STATUS_REJECTED: set(),
    Booking.STATUS_CANCELLED: set(),
}


def _page_params(request):
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except ValueError:
        page = 1
    try:
        size = min(MAX_PAGE_SIZE, max(1, int(request.GET.get("page_size", 20))))
    except ValueError:
        size = 20
    return page, size


def _paginate(request, qs, serialize):
    page, size = _page_params(request)
    total = qs.count() if hasattr(qs, "count") and not isinstance(qs, list) else len(qs)
    start = (page - 1) * size
    items = [serialize(obj) for obj in qs[start:start + size]]
    return JsonResponse({
        "page": page, "page_size": size, "total": total,
        "has_next": start + size < total, "results": items,
    })


LOCATION_LIVE_MINUTES = 10


def _location_is_live(profile):
    """Worker location is ON only when live GPS was shared recently."""
    from django.utils import timezone
    if profile.latitude is None or profile.longitude is None:
        return False
    if not profile.location_updated_at:
        return False
    age = timezone.now() - profile.location_updated_at
    return age.total_seconds() <= LOCATION_LIVE_MINUTES * 60


def _live_location_q():
    from datetime import timedelta
    from django.utils import timezone
    cutoff = timezone.now() - timedelta(minutes=LOCATION_LIVE_MINUTES)
    return {
        "latitude__isnull": False,
        "longitude__isnull": False,
        "location_updated_at__gte": cutoff,
    }


def _distance_km(lat1, lng1, lat2, lng2):
    import math
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlng / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def _provider_json(p):
    return {
        "id": p.id,
        "display_name": p.display_name,
        "business_name": p.business_name,
        "phone": None,  # real phone numbers are never shown publicly
        "contact": "in_app_ai_call",
        "experience_years": p.experience_years,
        "emergency_available": p.emergency_available,
        "rating_avg": p.rating_avg,
        "rating_count": p.rating_count,
        "aadhaar_verified": p.aadhaar_verified,
        "is_demo": p.is_demo,
        "live_lat": round(p.latitude, 3) if p.latitude is not None else None,
        "live_lng": round(p.longitude, 3) if p.longitude is not None else None,
        "location_live": _location_is_live(p),
        "is_busy": Booking.objects.filter(provider=p, status__in=("accepted","on_the_way","reached","in_progress")).exists(),
        "distance_km": getattr(p, "_distance_km", None),
        "categories": _category_slugs(p),
        "areas": [a.slug for a in p.areas.all()],
        "services": [
            {"slug": ps.service.slug, "name": ps.service.name,
             "category": ps.service.category.slug,
             "price_from": str(ps.service.base_price or ps.price_from) if (ps.service.base_price or ps.price_from) else None}
            for ps in p.offered_services.all()
        ],
    }


def _category_slugs(p):
    """Category slugs without an extra query when services are prefetched.

    p.categories (model property) queries per provider — an N+1 on search.
    """
    cache = getattr(p, "_prefetched_objects_cache", {}) or {}
    if "offered_services" in cache:
        seen = []
        for ps in cache["offered_services"]:
            slug = ps.service.category.slug
            if slug not in seen:
                seen.append(slug)
        return seen
    return [c.slug for c in p.categories]


def _provider_me_json(p):
    """Own account details - only ever returned to the logged-in worker."""
    d = _provider_json(p)
    d.update({
        "username": p.user.username,
        "email": p.user.email,
        "phone": p.phone,
        "phone_verified": p.phone_verified,
        "aadhaar_last4": p.aadhaar_last4,
        "aadhaar_photo_uploaded": bool(p.aadhaar_photo),
        "is_approved": p.is_approved,
        "is_available": p.is_available,
    })
    return d


WALLET_DUE_LIMIT = 100


def _wallet_balance(profile):
    from django.db.models import Sum
    from .models import WalletEntry
    return WalletEntry.objects.filter(provider=profile).aggregate(
        s=Sum("amount"))["s"] or 0


def _dues_blocked(profile):
    """Dues strictly over Rs.100 (balance < -100) force worker offline."""
    return _wallet_balance(profile) < -WALLET_DUE_LIMIT


def _force_offline_if_dues(profile):
    if profile is not None and _dues_blocked(profile):
        if profile.is_available:
            profile.is_available = False
            profile.save(update_fields=["is_available"])
        return True
    return False


def _service_json(s):
    """Problem/deal card fields (Claude Step-3 improvement, 2026-12-25)."""
    return {"slug": s.slug, "name": s.name, "category": s.category.slug,
            "price": str(s.base_price) if s.base_price else None,
            "photo": s.photo.url if s.photo else "",
            "is_deal": s.is_deal, "badge": s.badge,
            "old_price": str(s.old_price) if s.old_price else None,
            "duration": s.duration,
            "included": s.included.splitlines() if s.included else [],
            "excluded": s.excluded.splitlines() if s.excluded else []}


def _booking_json(b, include_start_code=False):
    _rev = getattr(b, "review", None)
    return {
        "ref_code": b.ref_code,
        "status": b.status,
        "provider_id": b.provider_id,
        "provider_name": b.provider.display_name,
        "service": b.service.name if b.service else None,
        "locality": b.locality.name if b.locality else None,
        "preferred_date": (b.preferred_date.isoformat() if hasattr(b.preferred_date, "isoformat") else b.preferred_date) if b.preferred_date else None,
        "preferred_time": b.preferred_time,
        "customer_name": b.customer_name,
        "area_detail": b.area_detail,
        "notes": b.notes,
        "latitude": b.latitude,
        "longitude": b.longitude,
        "worker_latitude": b.provider.latitude if b.status in ("requested","accepted","on_the_way","reached","in_progress") else None,
        "worker_longitude": b.provider.longitude if b.status in ("requested","accepted","on_the_way","reached","in_progress") else None,
        # Start code goes ONLY to the customer, never to the worker app.
        "start_code": (b.start_code if include_start_code and b.status == "reached" else None),
        "worker_busy": b.status in ("accepted","on_the_way","reached","in_progress"),
        "worker_location_updated_at": b.provider.location_updated_at.isoformat() if b.provider.location_updated_at else None,
        "maps_url": (f"https://www.google.com/maps/dir/?api=1&destination={b.latitude},{b.longitude}"
                     if b.latitude is not None and b.longitude is not None else None),
        "service_charge": str(b.quoted_amount or (b.service.base_price if b.service else None) or "") or None,
        "final_amount": str(b.final_amount) if b.final_amount else None,
        "payment_method": b.payment_method, "payment_status": b.payment_status,
        "commission_percent": str(b.commission_percent) if b.commission_percent else None,
        "material_amount": str(b.material_amount or 0),
        "commission_amount": str(b.commission_amount) if b.commission_amount else None,
        "worker_earning": str(b.worker_earning) if b.worker_earning else None,
        "created_at": b.created_at.isoformat(),
        "review": ({"rating": _rev.rating, "comment": _rev.comment or "",
                    "created_at": _rev.created_at.isoformat()}
                   if _rev is not None else None),
        "rating": _rev.rating if _rev is not None else None,
        "reviewed": _rev is not None,
    }


@require_GET
def health(request):
    """Liveness (fast). ?deep=1 also checks the DB (readiness)."""
    from .flags import enabled
    data = {"status": "ok", "service": "nammawork-api", "version": "v1",
            "features": {"upi_manual": enabled("upi_manual"),
                         "cashfree": __import__("core.cashfree", fromlist=["x"]).cashfree_configured(),
                         "cashfree_env": __import__("core.cashfree", fromlist=["x"]).cashfree_env(),
                         "razorpay": __import__("core.razorpay", fromlist=["x"]).razorpay_configured(),
                         "razorpay_mode": __import__("core.razorpay", fromlist=["x"]).razorpay_mode(),
                         "razorpayx_payouts": __import__("core.razorpayx", fromlist=["x"]).payouts_configured(),
                         "payu": __import__("core.payu", fromlist=["x"]).payu_configured(),
                         "payu_env": __import__("core.payu", fromlist=["x"]).payu_env()}}
    if request.GET.get("deep") == "1":
        from django.conf import settings as dj_settings
        from django.core.cache import cache
        from django.db import connection
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT 1")
            data["database"] = "ok"
        except Exception:
            return JsonResponse({**data, "status": "degraded",
                                 "database": "error"}, status=503)
        # Cache + queue mode: reported, not fatal (LocMem/sync is a
        # valid free-tier state; Redis down should alert, not 503 us
        # into a restart loop).
        try:
            cache.set("health:ping", "1", timeout=10)
            data["cache"] = "ok" if cache.get("health:ping") == "1" \
                else "error"
        except Exception:
            data["cache"] = "error"
        data["cache_backend"] = dj_settings.CACHES["default"]["BACKEND"] \
            .rsplit(".", 1)[-1]
        data["queue"] = "celery" if not getattr(
            dj_settings, "CELERY_TASK_ALWAYS_EAGER", True) else "sync"
        data["error_tracking"] = "sentry" if getattr(
            dj_settings, "SENTRY_DSN", "") else "logs-only"
    return JsonResponse(data)


@require_GET
def categories(request):
    """Customer app home screen. Rarely changes -> cached 5 min server-side."""
    from django.core.cache import cache
    data = cache.get("api:categories")
    if data is None:
        qs = (ServiceCategory.objects.filter(active=True)
              .prefetch_related("services").order_by("sort_order", "name"))
        data = [{
            "slug": c.slug, "name": c.name, "icon": c.icon, "tagline": c.tagline,
            "services": [_service_json(s) for s in c.services.all() if s.active],
        } for c in qs]
        cache.set("api:categories", data, timeout=300)
    resp = JsonResponse({"results": data})
    resp["Cache-Control"] = "public, max-age=300"
    return resp


@require_GET
def localities(request):
    from django.core.cache import cache
    data = cache.get("api:localities")
    if data is None:
        qs = Locality.objects.filter(active=True).order_by("city", "name")
        data = [{"slug": loc.slug, "name": loc.name, "city": loc.city} for loc in qs]
        cache.set("api:localities", data, timeout=300)
    resp = JsonResponse({"results": data})
    resp["Cache-Control"] = "public, max-age=300"
    return resp


@require_GET
def providers(request):
    """Customer search: nearest worker first.

    Only approved + online + location-ON (live GPS shared in the last
    10 minutes) professionals are shown. Worker location OFF = customer
    does not get that worker.
    """
    qs = (ProviderProfile.objects.filter(is_approved=True, is_available=True,
                                         is_suspended=False,
                                         **_live_location_q())
          .prefetch_related("areas", "offered_services__service__category"))
    category = request.GET.get("category", "").strip()
    locality = request.GET.get("locality", "").strip()
    q = request.GET.get("q", "").strip()
    if category:
        qs = qs.filter(offered_services__service__category__slug=category)
    if locality:
        qs = qs.filter(areas__slug=locality)
    if q:
        qs = qs.filter(Q(display_name__icontains=q) | Q(business_name__icontains=q)
                       | Q(offered_services__service__name__icontains=q))
    qs = qs.distinct()
    # Dues > Rs.100: forced offline, never shown to customers even if
    # is_available is stale True (crossed limit after going online).
    workers_all = [w for w in qs if not _force_offline_if_dues(w)]
    try:
        cust_lat = float(request.GET.get("lat"))
        cust_lng = float(request.GET.get("lng"))
    except (TypeError, ValueError):
        cust_lat = cust_lng = None
    if cust_lat is not None and cust_lng is not None:
        workers = workers_all
        for w in workers:
            w._distance_km = round(
                _distance_km(cust_lat, cust_lng, w.latitude, w.longitude), 1)
        workers.sort(key=lambda w: w._distance_km)
        return _paginate(request, workers, _provider_json)
    workers_all.sort(key=lambda w: (not w.is_featured, -(w.rating_avg or 0),
                                    w.display_name))
    return _paginate(request, workers_all, _provider_json)


@require_GET
def provider_detail(request, pk):
    p = (ProviderProfile.objects.filter(pk=pk, is_approved=True, is_available=True,
                                        is_suspended=False,
                                        **_live_location_q())
         .prefetch_related("areas", "offered_services__service__category").first())
    if p is None or _force_offline_if_dues(p):
        return JsonResponse({"error": "professional not found"}, status=404)
    return JsonResponse(_provider_json(p))


OFFER_TIMEOUT_SECONDS = 60

def _nearest_candidates(lat, lng, service=None, category_slug="", exclude_ids=()):
    """Online + live-GPS workers sorted nearest first (Porter style)."""
    qs = ProviderProfile.objects.filter(
        is_approved=True, is_available=True, is_suspended=False,
        **_live_location_q()).exclude(pk__in=list(exclude_ids))
    if service is not None:
        qs = qs.filter(offered_services__service=service)
    elif category_slug:
        qs = qs.filter(offered_services__service__category__slug=category_slug)
    busy = set(Booking.objects.filter(
        status__in=("accepted", "on_the_way", "reached", "in_progress")
    ).values_list("provider_id", flat=True))
    cands = [w for w in qs.distinct()
             if w.id not in busy and not _force_offline_if_dues(w)]
    if lat is not None and lng is not None:
        cands.sort(key=lambda w: _distance_km(lat, lng, w.latitude, w.longitude))
    return cands

def _reassign_booking(booking, reason):
    """Pass a requested booking to next nearest worker. Returns True if reassigned."""
    from django.utils import timezone
    tried = list(booking.tried_provider_ids or [])
    if booking.provider_id not in tried:
        tried.append(booking.provider_id)
    cat = booking.service.category.slug if booking.service else ""
    cands = _nearest_candidates(booking.latitude, booking.longitude,
                                 service=booking.service, category_slug=cat,
                                 exclude_ids=tried)
    if not cands:
        booking.tried_provider_ids = tried
        booking.status = "rejected"
        booking.save(update_fields=["tried_provider_ids", "status", "updated_at"])
        _notify("customer", "No professional available near you right now",
                booking.ref_code, phone=booking.customer_phone,
                booking_ref=booking.ref_code)
        return False
    nxt = cands[0]
    booking.provider = nxt
    booking.tried_provider_ids = tried + [nxt.id]
    booking.offered_at = timezone.now()
    booking.status = "requested"
    booking.save(update_fields=["provider", "tried_provider_ids",
                                "offered_at", "status", "updated_at"])
    _notify("worker", "New job request near you",
            f"{booking.service.name if booking.service else 'Service'} - {booking.ref_code}",
            provider=nxt, booking_ref=booking.ref_code)
    return True

def _expire_stale_offers():
    """Lazy timeout: requested >60s with no accept -> next nearest."""
    from datetime import timedelta
    from django.utils import timezone
    cutoff = timezone.now() - timedelta(seconds=OFFER_TIMEOUT_SECONDS)
    stale = Booking.objects.filter(status="requested", offered_at__lt=cutoff)[:20]
    for b in stale:
        _reassign_booking(b, "timeout")


@csrf_exempt  # guest booking from apps; rate-limited + idempotent below
@require_POST
def booking_create(request):
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)

    name = str(data.get("customer_name", "")).strip()
    phone = re.sub(r"\D", "", str(data.get("customer_phone", "")))
    provider_id = data.get("provider_id")
    limited = rate_limited(request, "booking_create", 20, 3600, identifier=phone[-10:])
    if limited:
        return limited
    idem = str(request.headers.get("Idempotency-Key")
               or data.get("idempotency_key") or "").strip()[:64]
    if idem and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", idem):
        return JsonResponse({"error": "invalid idempotency key"}, status=400)
    if idem:
        existing = (Booking.objects.select_related("provider", "service", "locality")
                    .filter(idempotency_key=idem).first())
        if existing is not None:
            if re.sub(r"\D", "", existing.customer_phone)[-10:] != phone[-10:]:
                return JsonResponse({"error": "booking not found"}, status=404)
            return JsonResponse({**_booking_json(existing),
                                 "idempotent_replay": True}, status=200)
    phone10 = phone[2:] if phone.startswith("91") and len(phone) == 12 else phone
    if not name or len(name) > 120 or not _valid_indian_phone(phone10) or not provider_id:
        return JsonResponse(
            {"error": "customer_name, valid customer_phone and provider_id required"},
            status=400)
    phone = phone10
    try:
        latitude = float(data["latitude"]) if data.get("latitude") is not None else None
        longitude = float(data["longitude"]) if data.get("longitude") is not None else None
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid location"}, status=400)
    if (latitude is not None and not -90 <= latitude <= 90) or \
            (longitude is not None and not -180 <= longitude <= 180):
        return JsonResponse({"error": "invalid location"}, status=400)
    preferred_date = data.get("preferred_date") or None
    if preferred_date:
        from datetime import date as _date
        try:
            preferred_date = _date.fromisoformat(str(preferred_date)[:10])
        except ValueError:
            return JsonResponse({"error": "invalid preferred_date"}, status=400)

    blocked = CustomerProfile.objects.filter(
        phone__endswith=phone[-10:], is_blocked=True).exists()
    if blocked:
        return JsonResponse(
            {"error": "Your account is blocked. Contact NammaWork support."},
            status=403)
    provider = ProviderProfile.objects.filter(
        pk=provider_id, is_approved=True, is_available=True,
        is_suspended=False, **_live_location_q()).first()
    if provider is None or _force_offline_if_dues(provider):
        return JsonResponse(
            {"error": "professional not available — worker must be online "
                      "with location ON"}, status=404)

    service = None
    if data.get("service_slug"):
        service = Service.objects.filter(
            slug=data["service_slug"], active=True,
            providers=provider).first()
        if service is None:
            return JsonResponse(
                {"error": "this professional does not offer that service"}, status=400)

    # Porter style: nearest online worker to customer current location
    # gets the order first, regardless of card tapped.
    if latitude is not None and longitude is not None:
        cands = _nearest_candidates(latitude, longitude, service=service,
            category_slug=str(data.get("category_slug", "")).strip())
        if cands:
            provider = cands[0]
            if service is None and data.get("service_slug"):
                service = Service.objects.filter(slug=data["service_slug"],
                    active=True, providers=provider).first()
    locality = None
    if data.get("locality_slug"):
        locality = Locality.objects.filter(slug=data["locality_slug"], active=True).first()

    try:
        booking = Booking.objects.create(
            idempotency_key=idem or None,
            provider=provider, customer_name=name, customer_phone=phone,
            service=service, locality=locality,
            area_detail=str(data.get("area_detail", ""))[:200],
            latitude=latitude, longitude=longitude,
            preferred_time=str(data.get("preferred_time", ""))[:40],
            preferred_date=preferred_date,
            notes=str(data.get("notes", ""))[:1000],
            quoted_amount=(PROBLEM_PRICES.get(str(data.get("problem", "")).strip())
                           or PROBLEM_PRICES.get(str(data.get("notes", "")).strip().split(" — ")[0])),
            customer=request.user if request.user.is_authenticated else None,
            offered_at=__import__("django.utils.timezone", fromlist=["now"]).now(),
            tried_provider_ids=[provider.id],
        )
    except Exception:
        # Unique idempotency_key race: the first request won, return it.
        if idem:
            existing = (Booking.objects.select_related("provider", "service", "locality")
                        .filter(idempotency_key=idem).first())
            if existing is not None:
                return JsonResponse({**_booking_json(existing),
                                     "idempotent_replay": True}, status=200)
        raise
    _notify("worker", "🆕 New job request", f"{booking.service.name if booking.service else 'Service'} · {name} · {booking.ref_code}", provider=provider, booking_ref=booking.ref_code)
    _notify("customer", "✅ Booking placed", f"{booking.ref_code} · Professional will accept soon", phone=phone, booking_ref=booking.ref_code)
    return JsonResponse(_booking_json(booking), status=201)


@require_GET
def booking_track(request, ref):
    """Customer tracking: ref code alone is not enough — phone must match."""
    phone = re.sub(r"\D", "", request.GET.get("phone", ""))
    _expire_stale_offers()
    booking = (Booking.objects.select_related("provider", "service", "locality")
               .filter(ref_code=ref).first())
    if booking is None or not phone or \
            re.sub(r"\D", "", booking.customer_phone)[-10:] != phone[-10:]:
        return JsonResponse({"error": "booking not found"}, status=404)
    return JsonResponse(_booking_json(booking, include_start_code=True))


def _make_token(user):
    from django.core import signing
    return signing.dumps({"uid": user.id}, salt="nammawork-pro")


def _user_from_token(request):
    """Bearer token auth for the static worker site.

    Browsers block cross-site session cookies (nammaworkpro -> onrender),
    which caused "login required" right after a successful login.
    """
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    from django.contrib.auth.models import User
    from django.core import signing
    try:
        data = signing.loads(auth[7:], salt="nammawork-pro", max_age=60 * 60 * 24 * 30)
    except signing.BadSignature:
        return None
    return User.objects.filter(pk=data.get("uid")).first()


def _require_provider(request):
    user = request.user if request.user.is_authenticated else _user_from_token(request)
    if user is None or not user.is_authenticated:
        return None, JsonResponse({"error": "login required"}, status=401)
    profile = getattr(user, "provider_profile", None)
    if profile is None:
        return None, JsonResponse({"error": "professional account required"}, status=403)
    return profile, None



@csrf_exempt
@require_POST
def provider_login_photo(request):
    """Live selfie at every worker login. Authenticated worker only;
    base64 JPEG max ~600KB, keep last 30 per worker."""
    profile, err = _require_provider(request)
    if err:
        return err
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    img = str(data.get("image_base64", ""))
    if img.startswith("data:"):
        img = img.split(",", 1)[-1]
    if len(img) < 1000 or len(img) > 900000:
        return JsonResponse({"error": "live photo required"}, status=400)
    import base64 as _b64
    try:
        raw = _b64.b64decode(img, validate=True)
    except Exception:
        return JsonResponse({"error": "invalid photo"}, status=400)
    if not raw.startswith(b"\xff\xd8"):
        return JsonResponse({"error": "photo must be JPEG"}, status=400)
    from .models import WorkerLoginPhoto
    photo = WorkerLoginPhoto.objects.create(provider=profile, image_base64=img)
    old = list(profile.login_photos.order_by("-created_at")[30:])
    if old:
        WorkerLoginPhoto.objects.filter(pk__in=[o.pk for o in old]).delete()
    return JsonResponse({"status": "saved", "id": photo.id,
                         "created_at": photo.created_at.isoformat()})

# --- Worker contact verification (mobile OTP + email OTP) -------------
# Verified state is carried in a short-lived signed token bound to the
# exact phone/email; registration re-checks it server-side, so the
# frontend tick alone can never fake verification.
def _contact_signer():
    from django.core.signing import TimestampSigner
    return TimestampSigner(salt="fastfix-contact-verify")


def _make_contact_token(kind, value):
    return _contact_signer().sign(f"{kind}:{value}")


def _check_contact_token(kind, value, token, max_age=1800):
    from django.core.signing import BadSignature, SignatureExpired
    if not token:
        return False
    try:
        unsigned = _contact_signer().unsign(str(token), max_age=max_age)
    except (BadSignature, SignatureExpired):
        return False
    return unsigned == f"{kind}:{value}"


def _norm_email(value):
    return str(value or "").strip().lower()[:254]


def _duplicate_worker_error(phone, email, exclude_profile_id=None):
    """Clear duplicate block: one mobile / one email = one worker."""
    qs = ProviderProfile.objects.all()
    if exclude_profile_id:
        qs = qs.exclude(pk=exclude_profile_id)
    if phone and qs.filter(phone__endswith=phone).exists():
        return JsonResponse(
            {"error": "This mobile number is already registered. "
                      "Please login instead.", "already_registered": True},
            status=409)
    if email and (qs.filter(email__iexact=email).exists()
                  or qs.filter(user__email__iexact=email).exists()):
        return JsonResponse(
            {"error": "This email is already registered. "
                      "Please login instead.", "already_registered": True},
            status=409)
    return None


def _msg91_verify_token(access_token, phone, email=""):
    """Verify MSG91 widget token server-side, bound to phone or email.
    MSG91 widget supports email identifier; verifyAccessToken returns
    the verified identifier in the message field. Returns (ok, err)."""
    import os, urllib.request
    authkey = os.environ.get("MSG91_AUTHKEY", "")
    if not authkey:
        return False, JsonResponse(
            {"error": "OTP server key not configured yet"}, status=503)
    req = urllib.request.Request(
        "https://control.msg91.com/api/v5/widget/verifyAccessToken",
        data=json.dumps({"authkey": authkey,
                         "access-token": access_token}).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read().decode() or "{}")
    except Exception:
        return False, JsonResponse(
            {"error": "OTP verification failed. Try again."}, status=502)
    if str(result.get("type", "")).lower() != "success":
        return False, JsonResponse({"error": "OTP not verified"}, status=401)

    def _find_identifier(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k.lower() in ("identifier", "mobile", "mobile_number",
                                 "message", "phone", "phone_number",
                                 "email") and v:
                    return str(v).strip()
            for v in obj.values():
                found = _find_identifier(v)
                if found:
                    return found
        return ""

    ident = _find_identifier(result)
    if email:
        if ident.lower() != email.lower():
            return False, JsonResponse(
                {"error": "OTP not verified for this email"}, status=401)
    elif re.sub(r"\D", "", ident)[-10:] != phone:
        return False, JsonResponse(
            {"error": "OTP not verified for this mobile number"}, status=401)
    return True, None


@csrf_exempt
@require_POST
def provider_verify_phone(request):
    """Registration mobile Verify button: MSG91 OTP -> signed token."""
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    phone = re.sub(r"\D", "", str(data.get("phone", "")))[-10:]
    access_token = str(data.get("access_token", "")).strip()
    if not re.fullmatch(r"[6-9]\d{9}", phone) or not access_token:
        return JsonResponse(
            {"error": "valid mobile number and OTP token required"},
            status=400)
    limited = rate_limited(request, "provider_verify_phone", 10, 600,
                           identifier=phone)
    if limited:
        return limited
    dup = _duplicate_worker_error(phone, "")
    if dup:
        return dup
    ok, err = _msg91_verify_token(access_token, phone)
    if not ok:
        return err
    return JsonResponse({
        "ok": True, "phone_verified": True,
        "phone_verification_token": _make_contact_token("phone", phone)})



@csrf_exempt
@require_POST
def provider_verify_email_msg91(request):
    """Registration email Verify button (primary): MSG91 widget email
    OTP -> signed token. No SMTP needed. SMTP send/confirm below stay
    as fallback if the widget email channel is unavailable."""
    from django.core.validators import validate_email
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    email = _norm_email(data.get("email"))
    access_token = str(data.get("access_token", "")).strip()
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"error": "enter a valid email"}, status=400)
    if not access_token:
        return JsonResponse(
            {"error": "email and OTP token required"}, status=400)
    limited = rate_limited(request, "provider_verify_email_msg91", 10, 600,
                           identifier=email)
    if limited:
        return limited
    dup = _duplicate_worker_error("", email)
    if dup:
        return dup
    ok, err = _msg91_verify_token(access_token, "", email=email)
    if not ok:
        return err
    return JsonResponse({
        "ok": True, "email_verified": True,
        "email_verification_token": _make_contact_token("email", email)})

@csrf_exempt
@require_POST
def provider_verify_email_send(request):
    """Registration email Verify button: send 6-digit OTP by email.
    No SMTP configured -> 503, never fake-verified."""
    import secrets as _secrets
    from django.conf import settings
    from django.core.mail import send_mail
    from django.core.signing import TimestampSigner
    from django.core.validators import validate_email
    from django.contrib.auth.hashers import make_password
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    email = _norm_email(data.get("email"))
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"error": "enter a valid email"}, status=400)
    limited = rate_limited(request, "provider_verify_email", 5, 600,
                           identifier=email)
    if limited:
        return limited
    dup = _duplicate_worker_error("", email)
    if dup:
        return dup
    if not getattr(settings, "EMAIL_HOST", ""):
        return JsonResponse(
            {"error": "Email verification is not configured yet. "
                      "Please contact FastFix support.",
             "email_not_configured": True}, status=503)
    code = f"{_secrets.randbelow(1000000):06d}"
    try:
        send_mail(
            "FastFix email verification code",
            f"Your FastFix verification code is {code}. "
            "It is valid for 10 minutes. Do not share it with anyone.",
            settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)
    except Exception:
        return JsonResponse(
            {"error": "Could not send verification email. Try again."},
            status=502)
    # Stateless: signed blob carries only the hashed code + email.
    signer = TimestampSigner(salt="fastfix-email-otp")
    verification_id = signer.sign(json.dumps(
        {"email": email, "code_hash": make_password(code)}))
    return JsonResponse({"ok": True, "verification_id": verification_id,
                         "message": "Verification code sent to your email."})


@csrf_exempt
@require_POST
def provider_verify_email_confirm(request):
    """Confirm email OTP code -> signed email-verification token."""
    from django.contrib.auth.hashers import check_password
    from django.core.signing import (BadSignature, SignatureExpired,
                                     TimestampSigner)
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    email = _norm_email(data.get("email"))
    code = re.sub(r"\D", "", str(data.get("code", "")))
    verification_id = str(data.get("verification_id", ""))
    limited = rate_limited(request, "provider_verify_email_confirm",
                           10, 600, identifier=email)
    if limited:
        return limited
    signer = TimestampSigner(salt="fastfix-email-otp")
    try:
        payload = json.loads(signer.unsign(verification_id, max_age=600))
    except (BadSignature, SignatureExpired, ValueError):
        return JsonResponse(
            {"error": "Verification code expired. Send a new code."},
            status=400)
    if payload.get("email") != email or len(code) != 6 or \
            not check_password(code, payload.get("code_hash", "")):
        return JsonResponse({"error": "Wrong verification code."},
                            status=401)
    dup = _duplicate_worker_error("", email)
    if dup:
        return dup
    return JsonResponse({
        "ok": True, "email_verified": True,
        "email_verification_token": _make_contact_token("email", email)})


@csrf_exempt
@require_POST
def provider_register(request):
    """Pro app registration: phone + what work + Aadhaar (DigiLocker step).

    Only Aadhaar last-4 is stored. The profile stays unapproved until
    DigiLocker verification succeeds and admin approves.
    """
    import os

    from django.contrib.auth.models import User

    from .models import Locality as _Locality

    if request.content_type and "multipart" in request.content_type:
        data = request.POST
    else:
        try:
            data = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse({"error": "invalid JSON"}, status=400)

    limited = rate_limited(request, "provider_register", 10, 3600,
                           identifier=re.sub(r"\D", "", str(data.get("phone", "")))[-10:])
    if limited:
        return limited
    name = str(data.get("display_name", "")).strip()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    phone = re.sub(r"\D", "", str(data.get("phone", "")))
    if phone.startswith("91") and len(phone) == 12:
        phone = phone[2:]
    aadhaar_last4 = re.sub(r"\D", "", str(data.get("aadhaar_last4", "")))
    work = data.get("work") or []          # category slugs: electrician, carpenter...
    areas = data.get("areas") or []        # locality slugs
    if isinstance(work, str):
        work = [w for w in work.split(",") if w]
    if isinstance(areas, str):
        areas = [a for a in areas.split(",") if a]

    if not name or not username or len(password) < 8:
        return JsonResponse(
            {"error": "name, username and password (8+ characters) required"}, status=400)
    if not re.fullmatch(r"[6-9]\d{9}", phone):
        return JsonResponse({"error": "enter a valid 10-digit mobile number"}, status=400)
    pw_err = _password_error(password)
    if pw_err:
        return JsonResponse({"error": pw_err}, status=400)
    if not re.fullmatch(r"\d{4}", aadhaar_last4):
        return JsonResponse(
            {"error": "enter only the last 4 digits of your Aadhaar card"}, status=400)
    if str(data.get("digilocker_consent")).lower() not in ("true", "1", "on", "yes"):
        return JsonResponse(
            {"error": "please agree to Aadhaar verification through DigiLocker"},
            status=400)
    categories = list(ServiceCategory.objects.filter(slug__in=work, active=True))
    if not categories:
        return JsonResponse(
            {"error": "choose what work you do (electrician, carpenter, ...)"},
            status=400)
    email = _norm_email(data.get("email"))  # optional: phone OTP only
    if email:
        from django.core.validators import validate_email
        try:
            validate_email(email)
        except ValidationError:
            return JsonResponse({"error": "enter a valid email"}, status=400)
    dup = _duplicate_worker_error(phone, email)
    if dup:
        return dup
    if User.objects.filter(username=username).exists():
        return JsonResponse(
            {"error": "This mobile number is already registered. "
                      "Please login instead.", "already_registered": True},
            status=409)
    if not _check_contact_token(
            "phone", phone, data.get("phone_verification_token")):
        return JsonResponse(
            {"error": "Verify your mobile number with OTP first."},
            status=400)
    try:
        experience_years = max(0, min(60, int(data.get("experience_years") or 0)))
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid experience_years"}, status=400)
    dob = data.get("date_of_birth") or None
    if dob:
        from datetime import date as _date
        try:
            dob = _date.fromisoformat(str(dob)[:10])
        except ValueError:
            return JsonResponse({"error": "invalid date_of_birth"}, status=400)
    upi_id = str(data.get("upi_id", "")).strip()[:80]
    if upi_id and not re.fullmatch(r"[A-Za-z0-9._-]{2,}@[A-Za-z]{2,}", upi_id):
        return JsonResponse({"error": "enter a valid UPI ID"}, status=400)
    bank_ifsc = re.sub(r"[^A-Za-z0-9]", "", str(data.get("bank_ifsc", "")))[:11].upper()
    if bank_ifsc and not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", bank_ifsc):
        return JsonResponse({"error": "enter a valid IFSC"}, status=400)
    from django.utils import timezone as _tz
    _now = _tz.now()
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                username=username, password=password, email=email)
            profile = ProviderProfile.objects.create(
        user=user, display_name=name, phone=phone,
        email=email or None,
        email_verified=bool(email and _check_contact_token(
            "email", email, data.get("email_verification_token"))),
        email_verified_at=_now if email and _check_contact_token(
            "email", email, data.get("email_verification_token")) else None,
        phone_verified=True, phone_verified_at=_now,
        business_name=str(data.get("business_name", ""))[:120],
        experience_years=experience_years,
        aadhaar_last4=aadhaar_last4, aadhaar_verified=False, is_approved=False,
        aadhaar_photo=None,  # UIDAI: do not store Aadhaar photocopies
        profile_photo=request.FILES.get("profile_photo"),
        work_photo_1=request.FILES.get("work_photo_1"),
        work_photo_2=request.FILES.get("work_photo_2"),
        work_photo_3=request.FILES.get("work_photo_3"),
        pan_last4=re.sub(r"[^A-Za-z0-9]", "", str(data.get("pan", data.get("pan_last4", ""))))[-4:].upper(),
        upi_id=upi_id,
        bank_account_last4=re.sub(r"\D", "", str(data.get("bank_account_number", data.get("bank_account_last4", ""))))[-4:],
        bank_ifsc=bank_ifsc,
        address=str(data.get("address", ""))[:255],
        emergency_contact_name=str(data.get("emergency_contact_name", ""))[:120],
        emergency_contact_phone=re.sub(r"\D", "", str(data.get("emergency_contact_phone", "")))[-10:],
        date_of_birth=dob)
    except IntegrityError:
        dup = _duplicate_worker_error(phone, email)
        return dup or JsonResponse(
            {"error": "This mobile number or email is already registered. "
                      "Please login instead.", "already_registered": True},
            status=409)
    # Offer every active service under the chosen work categories to start;
    # the professional can trim/prices later in profile settings.
    for svc in Service.objects.filter(category__in=categories, active=True):
        profile.offered_services.create(service=svc)
    if areas:
        profile.areas.set(_Locality.objects.filter(slug__in=areas, active=True))

    return JsonResponse({
        "status": "registered",
        "next_step": "aadhaar_verification",
        "digilocker_configured": bool(os.environ.get("DIGILOCKER_CLIENT_ID")),
        "message": "Registered. Next: verify Aadhaar through DigiLocker, "
                   "then admin approval. Your profile is not live yet.",
        "provider": _provider_json(profile),
    }, status=201)


def _sandbox_base(key):
    return "https://test-api.sandbox.co.in" if key.startswith("key_test") else "https://api.sandbox.co.in"


def _sandbox_token():
    import os, urllib.request
    key=os.environ.get("SANDBOX_API_KEY","").strip(); secret=os.environ.get("SANDBOX_API_SECRET","").strip()
    if not key or not secret:
        return None,None,"Sandbox KYC keys not set in Render environment."
    req=urllib.request.Request(_sandbox_base(key)+"/authenticate", data=b"{}", method="POST",
        headers={"x-api-key":key,"x-api-secret":secret,"x-api-version":"1.0.0","Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d=json.loads(r.read().decode())
        token=(d.get("data") or {}).get("access_token")
        return (key,token,None) if token else (None,None,"Sandbox authentication failed.")
    except Exception as e:
        return None,None,f"Sandbox authentication failed: {e}"


@csrf_exempt
@require_POST
def digilocker_start(request):
    """Start Sandbox DigiLocker session for worker KYC (before account creation)."""
    import urllib.request
    limited = rate_limited(request, "digilocker_start", 10, 3600)
    if limited:
        return limited
    key,token,err=_sandbox_token()
    if err:
        return JsonResponse({"error":err,"status":"kyc_not_connected"}, status=501)
    body={"@entity":"in.co.sandbox.kyc.digilocker.session.request","flow":"signin",
          "redirect_url":"https://pro.fast-fix.in/?kyc=done","doc_types":["aadhaar","pan"],
          "purpose":"Know Your Customer","requestor_name":"FastFix"}
    req=urllib.request.Request(_sandbox_base(key)+"/kyc/digilocker/sessions/init",
        data=json.dumps(body).encode(), method="POST",
        headers={"x-api-key":key,"authorization":token,"x-api-version":"1.0.0","Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            d=json.loads(r.read().decode())
    except Exception as e:
        return JsonResponse({"error":f"DigiLocker session failed: {e}"}, status=502)
    data=d.get("data") or {}
    return JsonResponse({"status":"session_created","session_id":data.get("session_id") or data.get("id"),
                         "authorization_url":data.get("authorization_url") or data.get("url")})


@csrf_exempt
@require_POST
def digilocker_status(request):
    """Check Sandbox DigiLocker session status. Never returns Aadhaar number."""
    import urllib.request
    try:
        sid=str(json.loads(request.body or "{}").get("session_id","")).strip()
    except Exception:
        sid=""
    if not sid:
        return JsonResponse({"error":"session_id required"}, status=400)
    key,token,err=_sandbox_token()
    if err:
        return JsonResponse({"error":err}, status=501)
    req=urllib.request.Request(_sandbox_base(key)+f"/kyc/digilocker/sessions/{sid}/status",
        headers={"x-api-key":key,"authorization":token,"x-api-version":"1.0.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            d=json.loads(r.read().decode())
    except Exception as e:
        return JsonResponse({"error":f"DigiLocker status failed: {e}"}, status=502)
    data=d.get("data") or {}
    return JsonResponse({"status":data.get("status") or d.get("status") or "unknown","session_id":sid})



def _sandbox_get(key, token, path):
    import urllib.request
    req=urllib.request.Request(_sandbox_base(key)+path,
        headers={"x-api-key":key,"authorization":token,"x-api-version":"1.0.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode() or "{}")

def _extract_kyc(obj, out=None):
    """Recursively extract only name/dob/masked ids from Sandbox payload.
    Full Aadhaar/PAN are reduced to last-4 immediately, never stored."""
    if out is None: out={}
    if isinstance(obj, dict):
        for k,v in obj.items():
            lk=str(k).lower()
            if isinstance(v,(dict,list)):
                _extract_kyc(v,out)
            elif isinstance(v,str) and v.strip():
                val=v.strip()
                if lk in ("name","full_name","holder_name","aadhaar_name","pan_name") and "name" not in out:
                    out["name"]=val[:120]
                elif lk in ("dob","date_of_birth","birth_date") and "dob" not in out:
                    out["dob"]=val[:10]
                elif any(x in lk for x in ("aadhaar","uid")) and "aadhaar_last4" not in out:
                    d=re.sub(r"\D","",val)
                    if len(d)>=4: out["aadhaar_last4"]=d[-4:]
                elif "pan" in lk and "pan_last4" not in out:
                    m=re.search(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]",val)
                    if m: out["pan_last4"]=m.group(0)[-4:].upper()
                    elif re.fullmatch(r"[A-Za-z0-9]{4}",val): out["pan_last4"]=val.upper()
                elif lk in ("xml","document_xml","data_xml","content"):
                    _extract_kyc(val,out)
    elif isinstance(obj,list):
        for v in obj: _extract_kyc(v,out)
    elif isinstance(obj,str):
        # DigiLocker XML attributes e.g. name=".." dob=".." uid=".."
        for attr,key in (("name","name"),("dob","dob")):
            m=re.search(attr+r'\s*=\s*"([^"]+)"',obj,re.I)
            if m and key not in out: out[key]=m.group(1)[:120]
        m=re.search(r'(?:uid|aadhaar[^"=]*)\s*=\s*"([0-9\s-]{4,})"',obj,re.I)
        if m and "aadhaar_last4" not in out:
            d=re.sub(r"\D","",m.group(1))
            if len(d)>=4: out["aadhaar_last4"]=d[-4:]
        m=re.search(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]",obj)
        if m and "pan_last4" not in out: out["pan_last4"]=m.group(0)[-4:].upper()
    return out

@csrf_exempt
@require_POST
def digilocker_complete(request):
    """After DigiLocker consent: fetch docs server-side, create/update
    pending worker visible in admin. Stores masked last-4 only."""
    import secrets
    from datetime import date as _date
    from django.contrib.auth.models import User
    from django.utils import timezone
    try: data=json.loads(request.body or "{}")
    except Exception: return JsonResponse({"error":"invalid JSON"},status=400)
    sid=str(data.get("session_id","")).strip()
    phone=re.sub(r"\D","",str(data.get("phone","")))[-10:]
    name=str(data.get("display_name","")).strip()[:120]
    work=data.get("work") or []
    if isinstance(work,str): work=[w for w in work.split(",") if w]
    if not sid: return JsonResponse({"error":"session_id required"},status=400)
    if not re.fullmatch(r"[6-9]\d{9}",phone):
        return JsonResponse({"error":"enter a valid 10-digit mobile number"},status=400)
    limited=rate_limited(request,"digilocker_complete",10,3600,identifier=phone)
    if limited: return limited
    key,token,err=_sandbox_token()
    if err: return JsonResponse({"error":err},status=501)
    try:
        st=_sandbox_get(key,token,f"/kyc/digilocker/sessions/{sid}/status")
    except Exception as e:
        return JsonResponse({"error":f"DigiLocker status failed: {e}"},status=502)
    status=str((st.get("data") or {}).get("status") or st.get("status") or "").lower()
    if not any(x in status for x in ("success","succeed","complete","verified")):
        return JsonResponse({"error":"DigiLocker not completed yet","status":status or "pending"},status=409)
    kyc={}
    _extract_kyc(st,kyc)  # best-effort last-4 from status payload shape
    fetched=[]
    for path,label in ((f"/kyc/digilocker/sessions/{sid}/documents/aadhaar","aadhaar"),
                       (f"/kyc/digilocker/sessions/{sid}/documents/pan","pan"),
                       (f"/kyc/digilocker/sessions/{sid}/user/profile","profile")):
        try:
            payload=_sandbox_get(key,token,path)
            _extract_kyc(payload,kyc); fetched.append(label)
        except Exception:
            pass
    if not name: name=kyc.get("name","")
    if not name:
        return JsonResponse({"error":"enter your full name","need_form":True},status=400)
    categories=list(ServiceCategory.objects.filter(slug__in=work,active=True))
    if not categories:
        return JsonResponse({"error":"choose what work you do","need_form":True},status=400)
    dob=None
    raw_dob=str(data.get("date_of_birth") or kyc.get("dob") or "")[:10]
    for fmt in ("%Y-%m-%d","%d/%m/%Y","%d-%m-%Y"):
        try:
            from datetime import datetime
            dob=datetime.strptime(raw_dob,fmt).date(); break
        except Exception: pass
    now=timezone.now()
    email=_norm_email(data.get("email"))
    profile=ProviderProfile.objects.filter(phone__endswith=phone).select_related("user").first()
    if profile is not None:
        # Already fully registered via an earlier DigiLocker session:
        # cannot register again (same session retry stays idempotent).
        if profile.aadhaar_verified and profile.digilocker_reference \
                and profile.digilocker_reference != sid[:120]:
            return JsonResponse(
                {"error":"This mobile number is already registered. "
                         "Please login instead.","already_registered":True},
                status=409)
        dup=_duplicate_worker_error("",email,exclude_profile_id=profile.pk)
        if dup: return dup
    else:
        dup=_duplicate_worker_error(phone,email)
        if dup: return dup
        if email:  # optional: phone OTP only, no email verification
            from django.core.validators import validate_email as _ve
            try: _ve(email)
            except ValidationError:
                return JsonResponse({"error":"enter a valid email","need_form":True},status=400)
        if not _check_contact_token("phone",phone,data.get("phone_verification_token")):
            return JsonResponse({"error":"Verify your mobile number with OTP first.","need_form":True},status=400)
        username="pro_"+phone
        user=User.objects.filter(username=username).first()
        if user is not None and hasattr(user,"provider_profile"):
            return JsonResponse(
                {"error":"This mobile number is already registered. "
                         "Please login instead.","already_registered":True},
                status=409)
        try:
            with transaction.atomic():
                if user is None:
                    user=User.objects.create_user(username=username,
                        password=secrets.token_urlsafe(24),email=email)
                profile=ProviderProfile.objects.create(user=user,display_name=name,phone=phone,
                    email=email or None,
                    email_verified=bool(email and _check_contact_token("email",email,data.get("email_verification_token"))),
                    email_verified_at=now if email and _check_contact_token("email",email,data.get("email_verification_token")) else None,
                    phone_verified=True,phone_verified_at=now,
                    experience_years=max(0,min(60,int(data.get("experience_years") or 0))),
                    address=str(data.get("address",""))[:255],date_of_birth=dob,
                    is_approved=False)
        except IntegrityError:
            dup=_duplicate_worker_error(phone,email)
            return dup or JsonResponse(
                {"error":"This mobile number or email is already registered. "
                         "Please login instead.","already_registered":True},
                status=409)
        for svc in Service.objects.filter(category__in=categories,active=True):
            profile.offered_services.create(service=svc)
    # Existing profile continuing registration: record contact
    # verification when valid tokens are supplied.
    if _check_contact_token("phone",phone,data.get("phone_verification_token")):
        profile.phone_verified=True; profile.phone_verified_at=now
    if email and not profile.email:
        profile.email=email
        if _check_contact_token("email",email,data.get("email_verification_token")):
            profile.email_verified=True; profile.email_verified_at=now
        if not profile.user.email:
            profile.user.email=email; profile.user.save(update_fields=["email"])
    # Update KYC fields only; never auto-approve, never unapprove approved.
    profile.display_name=name or profile.display_name
    if kyc.get("aadhaar_last4"): profile.aadhaar_last4=kyc["aadhaar_last4"]
    elif data.get("aadhaar_last4"):
        profile.aadhaar_last4=re.sub(r"\D","",str(data["aadhaar_last4"]))[-4:]
    # Sandbox status already confirmed success above: that IS the
    # DigiLocker verification, even if document fetch/payload shape
    # differs (last-4 extraction stays best-effort). Never set this
    # without the success status check.
    if not profile.aadhaar_verified:
        profile.aadhaar_verified_at=now
    profile.aadhaar_verified=True
    profile.aadhaar_verification_method="digilocker"
    profile.aadhaar_rejection_reason=""
    if kyc.get("pan_last4"): profile.pan_last4=kyc["pan_last4"]
    if "pan" in fetched or kyc.get("pan_last4"):
        profile.pan_verified=True; profile.pan_verified_at=now
        profile.pan_reference=sid[:120]
    profile.digilocker_reference=sid[:120]
    if data.get("emergency_contact_name"): profile.emergency_contact_name=str(data["emergency_contact_name"])[:120]
    if data.get("emergency_contact_phone"): profile.emergency_contact_phone=re.sub(r"\D","",str(data["emergency_contact_phone"]))[-10:]
    if data.get("address") and not profile.address: profile.address=str(data["address"])[:255]
    if dob and not profile.date_of_birth: profile.date_of_birth=dob
    profile.save()
    return JsonResponse({"status":"registered","pending_approval":not profile.is_approved,
        "aadhaar_verified":profile.aadhaar_verified,
        "aadhaar_last4":profile.aadhaar_last4,
        "pan_verified":profile.pan_verified,"pan_last4":profile.pan_last4,
        "digilocker_reference":profile.digilocker_reference,
        "aadhaar_verification_method":profile.aadhaar_verification_method,
        "aadhaar_verified_at":profile.aadhaar_verified_at.isoformat() if profile.aadhaar_verified_at else None,
        "message":"Successfully registered. Admin will approve your account. Then login with mobile OTP."},status=201)


@csrf_exempt  # app login; rate-limited below
@require_POST
def provider_login(request):
    """Pro app login. Only approved professional accounts may enter."""
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    username = str(data.get("username", "")).strip()
    limited = rate_limited(request, "provider_login", 10, 300,
                           identifier=username.lower()) or \
        auth_locked(request, "provider_login", username.lower())
    if limited:
        return limited
    user = authenticate(request, username=str(data.get("username", "")).strip(),
                        password=str(data.get("password", "")))
    profile = getattr(user, "provider_profile", None) if user else None
    if user is None or profile is None:
        # Generic: never reveal whether the username exists / its type.
        locked = record_auth_failure(request, "provider_login",
                                     username.lower())
        return locked or JsonResponse(
            {"error": "wrong username or password"}, status=401)
    clear_auth_failures(request, "provider_login", username.lower())
    if not profile.aadhaar_verified and not user.username.startswith("demo_"):
        return JsonResponse(
            {"error": "Complete DigiLocker verification first. You cannot login till DigiLocker is verified.",
             "kyc_required": True}, status=403)
    if not profile.is_approved:
        return JsonResponse(
            {"error": "your profile is waiting for admin approval"}, status=403)
    login(request, user)
    return JsonResponse({"provider": _provider_me_json(profile),
                         "token": _make_token(user)})


@csrf_exempt
@require_POST
def provider_logout(request):
    logout(request)
    return JsonResponse({"status": "logged out"})


@require_GET
def provider_me(request):
    profile, err = _require_provider(request)
    if err:
        return err
    blocked = _force_offline_if_dues(profile)
    return JsonResponse({"provider": _provider_me_json(profile),
                         "wallet_balance": str(_wallet_balance(profile)),
                         "dues_blocked": blocked,
                         "is_approved": profile.is_approved,
                         "is_available": profile.is_available,
                         "aadhaar_last4": profile.aadhaar_last4,
                         "aadhaar_verified": profile.aadhaar_verified})


@csrf_exempt
@require_POST
def provider_availability(request):
    """Worker online/offline slide toggle. Offline = hidden from customers."""
    profile, err = _require_provider(request)
    if err:
        return err
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    want_online = bool(data.get("online"))
    if want_online and profile.is_suspended:
        profile.is_available = False
        profile.save(update_fields=["is_available"])
        return JsonResponse(
            {"error": "Your account is suspended. Contact NammaWork support.",
             "online": False, "status": "offline"}, status=403)
    if want_online and _wallet_balance(profile) < -WALLET_DUE_LIMIT:
        profile.is_available = False
        profile.save(update_fields=["is_available"])
        return JsonResponse({"error": "Commission due is more than ₹100. Pay dues to go online.",
                             "online": False, "status": "offline"}, status=403)
    if want_online and not _location_is_live(profile):
        profile.is_available = False
        profile.save(update_fields=["is_available"])
        return JsonResponse(
            {"error": "Turn ON location first. Customers get nearest worker "
                      "only when your location is ON.",
             "online": False, "status": "offline"}, status=403)
    profile.is_available = want_online
    profile.save(update_fields=["is_available"])
    return JsonResponse({"online": profile.is_available,
                         "status": "online" if profile.is_available else "offline"})


@csrf_exempt
@require_POST
def provider_location(request):
    """Worker app sends live location while open (nearest-worker matching)."""
    from django.utils import timezone
    profile, err = _require_provider(request)
    if err:
        return err
    try:
        data = json.loads(request.body or "{}")
        lat, lng = float(data["latitude"]), float(data["longitude"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return JsonResponse({"error": "latitude and longitude required"}, status=400)
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return JsonResponse({"error": "invalid location"}, status=400)
    profile.latitude, profile.longitude = lat, lng
    profile.location_updated_at = timezone.now()
    profile.save(update_fields=["latitude", "longitude", "location_updated_at"])
    return JsonResponse({"status": "location on", "updated_at": profile.location_updated_at})


@require_GET
def provider_bookings(request):
    """Pro app: only the logged-in professional's own bookings."""
    profile, err = _require_provider(request)
    if err:
        return err
    _expire_stale_offers()
    blocked = _force_offline_if_dues(profile)
    qs = (Booking.objects.filter(provider=profile)
          .select_related("provider", "service", "locality")
          .order_by("-created_at"))
    if blocked:
        # No new orders visible until dues <= Rs.100; active/history stay.
        qs = qs.exclude(status="requested")
    status = request.GET.get("status", "").strip()
    if status:
        qs = qs.filter(status=status)
    return _paginate(request, qs, _booking_json)


@csrf_exempt
@require_POST
def provider_booking_status(request, ref):
    """Pro app: accept / on-the-way / started / completed, own bookings only."""
    profile, err = _require_provider(request)
    if err:
        return err
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    new_status = str(data.get("status", "")).strip()
    booking = (Booking.objects.select_related("provider", "service", "locality")
               .filter(ref_code=ref, provider=profile).first())
    if booking is None:
        return JsonResponse({"error": "booking not found"}, status=404)
    if new_status not in PRO_TRANSITIONS.get(booking.status, set()):
        return JsonResponse(
            {"error": f"cannot move from {booking.status} to {new_status or '(empty)'}"},
            status=400)
    if new_status == "completed" and booking.payment_status != "paid" and str(data.get("payment_method", "")).strip() != "cash":
        return JsonResponse(
            {"error": "Choose payment: Pay Online via Cashfree, or Cash Collected."},
            status=403)
    if new_status == "accepted" and profile.is_suspended:
        return JsonResponse(
            {"error": "Your account is suspended. Contact NammaWork support."},
            status=403)
    if new_status == "accepted" and Booking.objects.filter(provider=profile, status__in=("accepted","on_the_way","reached","in_progress")).exclude(pk=booking.pk).exists():
        return JsonResponse({"error": "Complete your current job first. You cannot accept another order till it is completed."}, status=403)
    if new_status == "accepted" and _force_offline_if_dues(profile):
        return JsonResponse(
            {"error": "Commission due is more than ₹100. Please pay commission to accept new jobs."},
            status=403)
    if new_status == "in_progress":
        limited = rate_limited(request, "start_code", 10, 600,
                               identifier=f"{profile.id}:{ref}")
        if limited:
            return limited
        entered = str(data.get("start_code", "")).strip()
        if not booking.start_code or entered != booking.start_code:
            return JsonResponse(
                {"error": "Wrong 4-digit code. Ask the customer for the code shown in their app."},
                status=403)
    if new_status == "rejected" and booking.status == "requested":
        reassigned = _reassign_booking(booking, "rejected")
        return JsonResponse({**_booking_json(booking),
                             "reassigned_to_next_nearest": reassigned})
    booking.status = new_status
    update_fields = ["status", "updated_at"]
    if new_status == "reached":
        import secrets as _secrets
        booking.start_code = f"{_secrets.randbelow(9000) + 1000}"
        update_fields.append("start_code")
    if new_status == "in_progress":
        booking.start_code = ""
        update_fields.append("start_code")
    booking.save(update_fields=update_fields)
    _labels={"accepted":"✅ Professional accepted your job","reached":"📍 Professional reached your location. Tell him the 4-digit code shown in your app to start the service.","in_progress":"🔧 Service started","completed":"🎉 Job completed","rejected":"❌ Professional cannot take this job","cancelled":"Booking cancelled"}
    if new_status in _labels:
        _notify("customer", _labels[new_status], booking.ref_code, phone=booking.customer_phone, booking_ref=booking.ref_code)
    if new_status == "completed":
        method = "cash" if str(data.get("payment_method", "")).strip() == "cash" else "online"
        if data.get("final_amount"):
            from decimal import Decimal, InvalidOperation
            try:
                booking.final_amount = Decimal(str(data["final_amount"]))
            except InvalidOperation:
                pass
        _settle_booking_payment(booking, method)
    return JsonResponse(_booking_json(booking))


@csrf_exempt
@require_POST
def ai_call_create(request):
    """AI call intake: AI asks the problem, writes it down, promises 30 min.

    The note is instantly visible to team + admin in the admin website
    (AI Calls page). Used by the in-app AI call screen today; a telephony
    provider (Exotel/Twilio) will post phone-call transcripts here later.
    """
    from datetime import timedelta

    from django.utils import timezone

    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)

    limited = rate_limited(request, "ai_call", 10, 3600,
                           identifier=re.sub(r"\D", "", str(data.get("caller_phone", "")))[-10:])
    if limited:
        return limited
    caller_type = str(data.get("caller_type", "")).strip()
    phone = re.sub(r"\D", "", str(data.get("caller_phone", "")))
    if phone.startswith("91") and len(phone) == 12:
        phone = phone[2:]
    problem = str(data.get("problem", "")).strip()
    if caller_type not in (AICallNote.CALLER_CUSTOMER, AICallNote.CALLER_WORKER):
        return JsonResponse({"error": "caller_type must be customer or worker"}, status=400)
    if not re.fullmatch(r"[6-9]\d{9}", phone):
        return JsonResponse({"error": "enter a valid 10-digit mobile number"}, status=400)
    if len(problem) < 5:
        return JsonResponse({"error": "please tell the problem in a few words"}, status=400)

    note = AICallNote.objects.create(
        caller_type=caller_type,
        caller_name=str(data.get("caller_name", ""))[:120],
        caller_phone=phone,
        problem=problem[:2000],
        transcript=str(data.get("transcript", ""))[:5000],
        booking_ref=str(data.get("booking_ref", ""))[:16],
        channel=data.get("channel") if data.get("channel") in
        ("app_voice", "app_text", "phone") else "app_voice",
        promised_by=timezone.now() + timedelta(minutes=30),
    )
    return JsonResponse({
        "ref_code": note.ref_code,
        "status": note.status,
        "promised_by": note.promised_by.isoformat(),
        "message": "Thank you. I have noted your problem and shared it with "
                   "our team. Please wait for 30 minutes — our team will "
                   "call you back on this number.",
    }, status=201)


@require_GET
def admin_ai_calls(request):
    """Team/admin: AI call notes, newest first, overdue flagged."""
    from .admin_api import require_perm
    _, err = require_perm(request, "support")
    if err:
        return err
    qs = AICallNote.objects.select_related("assigned_to").order_by("-created_at")
    status = request.GET.get("status", "").strip()
    if status:
        qs = qs.filter(status=status)
    return _paginate(request, qs, lambda n: {
        "ref_code": n.ref_code, "caller_type": n.caller_type,
        "caller_name": n.caller_name, "caller_phone": n.caller_phone,
        "problem": n.problem, "booking_ref": n.booking_ref,
        "status": n.status, "is_overdue": n.is_overdue,
        "promised_by": n.promised_by.isoformat(),
        "created_at": n.created_at.isoformat(),
        "assigned_to": n.assigned_to.username if n.assigned_to else None,
    })


@require_GET
def admin_stats(request):
    """Admin website dashboard numbers. Staff/team only."""
    from .admin_api import require_perm
    _, err = require_perm(request, "dashboard")
    if err:
        return err
    by_status = dict(Booking.objects.values("status")
                     .annotate(n=Count("id")).values_list("status", "n"))
    return JsonResponse({
        "professionals_total": ProviderProfile.objects.count(),
        "professionals_pending_approval":
            ProviderProfile.objects.filter(is_approved=False).count(),
        "bookings_total": Booking.objects.count(),
        "bookings_by_status": by_status,
        "ai_calls_open": AICallNote.objects.exclude(
            status=AICallNote.STATUS_RESOLVED).count(),
        "ai_calls_overdue": sum(1 for n in AICallNote.objects.exclude(
            status=AICallNote.STATUS_RESOLVED) if n.is_overdue),
        "categories_active": ServiceCategory.objects.filter(active=True).count(),
        "localities_active": Locality.objects.filter(active=True).count(),
    })


def _require_customer(request):
    user = request.user if request.user.is_authenticated else _user_from_token(request)
    if user is None or not user.is_authenticated:
        return None, JsonResponse({"error": "login required"}, status=401)
    profile = getattr(user, "customer_profile", None)
    if profile is None:
        return None, JsonResponse({"error": "customer account required"}, status=403)
    return profile, None


def _customer_json(profile):
    return {"name": profile.user.get_full_name() or profile.user.first_name, "phone": profile.phone}


@csrf_exempt
@require_POST
def customer_register(request):
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    name = str(data.get("name", "")).strip()
    phone = re.sub(r"\D", "", str(data.get("phone", "") or request.GET.get("phone", "")))[-10:]
    limited = rate_limited(request, "customer_register", 10, 3600, identifier=phone)
    if limited:
        return limited
    password = str(data.get("password", ""))
    if not name:
        return JsonResponse({"error": "enter your name"}, status=400)
    if not _valid_indian_phone(phone):
        return JsonResponse({"error": "enter valid 10-digit mobile number"}, status=400)
    if len(password) < 8:
        return JsonResponse({"error": "password must be 8+ characters"}, status=400)
    pw_err = _password_error(password)
    if pw_err:
        return JsonResponse({"error": pw_err}, status=400)
    if CustomerProfile.objects.filter(phone=phone).exists():
        return JsonResponse({"error": "Could not register with this mobile number. Please login or try again."}, status=400)
    from django.contrib.auth.models import User
    user = User.objects.create_user(username="cust_" + phone, password=password, first_name=name)
    profile = CustomerProfile.objects.create(user=user, phone=phone)
    # Link past bookings made with this phone number.
    Booking.objects.filter(customer_phone__endswith=phone).update(customer=user)
    return JsonResponse({"customer": _customer_json(profile), "token": _make_token(user)}, status=201)


@csrf_exempt
@require_POST
def customer_login(request):
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    phone = re.sub(r"\D", "", str(data.get("phone", "")))[-10:]
    limited = rate_limited(request, "customer_login", 10, 300,
                           identifier=phone) or \
        auth_locked(request, "customer_login", phone)
    if limited:
        return limited
    user = authenticate(request, username="cust_" + phone,
                        password=str(data.get("password", "")))
    if user is None or getattr(user, "customer_profile", None) is None:
        locked = record_auth_failure(request, "customer_login", phone)
        return locked or JsonResponse(
            {"error": "wrong mobile number or password"}, status=401)
    clear_auth_failures(request, "customer_login", phone)
    login(request, user)
    return JsonResponse({"customer": _customer_json(user.customer_profile),
                         "token": _make_token(user)})


FIREBASE_PROJECT_ID = "nammawork-304b3"


def _verify_firebase_phone_token(id_token):
    """Verify a Firebase phone-auth ID token; return 10-digit phone or None."""
    import urllib.request
    try:
        import jwt
        from jwt import PyJWKClient
    except ImportError:
        return None
    try:
        jwk_client = PyJWKClient(
            "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com")
        signing_key = jwk_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token, signing_key.key, algorithms=["RS256"],
            audience=FIREBASE_PROJECT_ID,
            issuer="https://securetoken.google.com/" + FIREBASE_PROJECT_ID)
    except Exception:
        return None
    phone = re.sub(r"\D", "", str(claims.get("phone_number", "")))[-10:]
    return phone if len(phone) == 10 else None


@csrf_exempt
@require_POST
def customer_otp_login(request):
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    limited = rate_limited(request, "firebase_otp_login", 10, 600)
    if limited:
        return limited
    phone = _verify_firebase_phone_token(str(data.get("id_token", "")))
    if not phone:
        return JsonResponse({"error": "OTP verification failed. Please try again."}, status=401)
    name = str(data.get("name", "")).strip()
    profile = CustomerProfile.objects.filter(phone=phone).select_related("user").first()
    if profile is not None and profile.is_blocked:
        return JsonResponse(
            {"error": "Your account is blocked. Contact NammaWork support."},
            status=403)
    if profile is None:
        from django.contrib.auth.models import User
        from django.utils.crypto import get_random_string
        user = User.objects.create_user(
            username="cust_" + phone, password=get_random_string(32),
            first_name=name or "Customer")
        profile = CustomerProfile.objects.create(user=user, phone=phone)
        Booking.objects.filter(customer_phone__endswith=phone).update(customer=user)
    elif name and not profile.user.first_name:
        profile.user.first_name = name
        profile.user.save(update_fields=["first_name"])
    login(request, profile.user)
    return JsonResponse({"customer": _customer_json(profile),
                         "token": _make_token(profile.user)})


def _mc_token():
    import base64
    import os
    import urllib.parse
    import urllib.request
    cid = os.environ.get("MC_CUSTOMER_ID", "")
    auth_token = os.environ.get("MC_AUTH_TOKEN", "")
    if cid and auth_token:
        return cid, auth_token, None
    password = os.environ.get("MC_PASSWORD", "")
    email = os.environ.get("MC_EMAIL", "")
    if not cid or not password:
        return None, None, "OTP service is being set up. Please try again shortly."
    qs = urllib.parse.urlencode({
        "customerId": cid, "country": "91", "email": email,
        "key": base64.b64encode(password.encode()).decode(), "scope": "NEW"})
    try:
        with urllib.request.urlopen(
                "https://cpaas.messagecentral.com/auth/v1/authentication/token?" + qs,
                timeout=20) as resp:
            body = json.loads(resp.read().decode())
        token = body.get("token") or (body.get("data") or {}).get("token")
        if not token:
            return None, None, "OTP service setup incomplete."
        return cid, token, None
    except Exception:
        return None, None, "Could not reach OTP service. Please try again."


def _mc_call(method, path, params, token):
    import urllib.error
    import urllib.parse
    import urllib.request
    url = "https://cpaas.messagecentral.com" + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"authToken": token}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode()), None
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode())
            return body, body.get("message") or "OTP service error"
        except Exception:
            return None, "OTP service error. Please try again."
    except Exception:
        return None, "Could not reach OTP service. Please try again."


@csrf_exempt
@require_POST
def customer_otp_send(request):
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    phone = re.sub(r"\D", "", str(data.get("phone", "")))[-10:]
    if len(phone) != 10:
        return JsonResponse({"error": "enter valid 10-digit mobile number"}, status=400)
    limited = rate_limited(request, "otp_send", 5, 600, identifier=phone)
    if limited:
        return limited
    cid, token, err = _mc_token()
    if err:
        return JsonResponse({"error": err}, status=502)
    result, err = _mc_call("POST", "/verification/v3/send", {
        "countryCode": "91", "customerId": cid, "flowType": "SMS",
        "mobileNumber": phone, "otpLength": "6"}, token)
    vid = ((result or {}).get("data") or {}).get("verificationId")
    if err or not vid:
        return JsonResponse({"error": err or "Could not send OTP. Try again."}, status=502)
    from django.core import signing
    request_id = signing.dumps({"phone": phone, "vid": str(vid)},
                               salt="nammawork-otp", compress=True)
    return JsonResponse({"request_id": request_id, "channel": "SMS"})


@csrf_exempt
@require_POST
def customer_otp_verify(request):
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    from django.core import signing
    try:
        payload = signing.loads(str(data.get("request_id", "")),
                                salt="nammawork-otp", max_age=600)
    except Exception:
        return JsonResponse({"error": "OTP expired. Tap Send OTP again."}, status=401)
    phone, vid = payload["phone"], payload["vid"]
    limited = rate_limited(request, "otp_verify", 10, 600,
                           identifier=phone) or \
        auth_locked(request, "otp_verify", phone)
    if limited:
        return limited
    cid, token, err = _mc_token()
    if err:
        return JsonResponse({"error": err}, status=502)
    result, err = _mc_call("GET", "/verification/v3/validateOtp", {
        "countryCode": "91", "customerId": cid, "mobileNumber": phone,
        "verificationId": vid, "code": str(data.get("otp", "")).strip()}, token)
    status = ((result or {}).get("data") or {}).get("verificationStatus", "")
    if err or status != "VERIFICATION_COMPLETED":
        locked = record_auth_failure(request, "otp_verify", phone)
        return locked or JsonResponse(
            {"error": "Wrong OTP. Please try again."}, status=401)
    clear_auth_failures(request, "otp_verify", phone)
    name = str(data.get("name", "")).strip()
    profile = CustomerProfile.objects.filter(phone=phone).select_related("user").first()
    if profile is None:
        from django.contrib.auth.models import User
        from django.utils.crypto import get_random_string
        user = User.objects.create_user(
            username="cust_" + phone, password=get_random_string(32),
            first_name=name or "Customer")
        profile = CustomerProfile.objects.create(user=user, phone=phone)
        Booking.objects.filter(customer_phone__endswith=phone).update(customer=user)
    elif name and not profile.user.first_name:
        profile.user.first_name = name
        profile.user.save(update_fields=["first_name"])
    login(request, profile.user)
    return JsonResponse({"customer": _customer_json(profile),
                         "token": _make_token(profile.user)})


@csrf_exempt
@require_POST
def customer_direct_login(request):
    """Direct login (name + mobile, no OTP).

    SECURITY: anyone who knows a phone number could log in as that
    customer, so this is OFF unless ALLOW_DIRECT_LOGIN=1 is set in the
    server env (local demo only). Customer login is OTP (2026-12-27).
    """
    import os
    if os.environ.get("ALLOW_DIRECT_LOGIN", "") != "1":
        return JsonResponse(
            {"error": "Login with OTP. Direct login is disabled."}, status=403)
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    phone = re.sub(r"\D", "", str(data.get("phone", "")))[-10:]
    name = str(data.get("name", "")).strip()
    if len(phone) != 10:
        return JsonResponse({"error": "enter valid 10-digit mobile number"}, status=400)
    if not name:
        return JsonResponse({"error": "enter your name"}, status=400)
    limited = rate_limited(request, "direct_login", 20, 3600, identifier=phone)
    if limited:
        return limited
    profile = CustomerProfile.objects.filter(phone=phone).select_related("user").first()
    if profile is not None and profile.is_blocked:
        return JsonResponse(
            {"error": "Your account is blocked. Contact NammaWork support."},
            status=403)
    if profile is None:
        from django.contrib.auth.models import User
        from django.utils.crypto import get_random_string
        user = User.objects.create_user(username="cust_" + phone,
            password=get_random_string(32), first_name=name)
        profile = CustomerProfile.objects.create(user=user, phone=phone)
        Booking.objects.filter(customer_phone__endswith=phone).update(customer=user)
    elif not profile.user.first_name:
        profile.user.first_name = name
        profile.user.save(update_fields=["first_name"])
    login(request, profile.user)
    return JsonResponse({"customer": _customer_json(profile), "token": _make_token(profile.user)})


@csrf_exempt
@require_POST
def customer_logout(request):
    logout(request)
    return JsonResponse({"status": "logged out"})


@require_GET
def customer_me(request):
    profile, err = _require_customer(request)
    if err:
        return err
    return JsonResponse({"customer": _customer_json(profile)})


@require_GET
def customer_bookings(request):
    profile, err = _require_customer(request)
    if err:
        return err
    qs = (Booking.objects.select_related("provider", "service", "locality")
          .filter(customer_phone__endswith=profile.phone)
          .order_by("-created_at")[:100])
    ongoing, previous = [], []
    for b in qs:
        item = _booking_json(b, include_start_code=True)
        if b.status in ("completed", "cancelled", "rejected"):
            previous.append(item)
        else:
            ongoing.append(item)
    return JsonResponse({"ongoing": ongoing, "previous": previous})


COMMISSION_PERCENT = 20


def _settle_booking_payment(booking, method):
    if method == "cash":
        from .payments import complete_cash
        complete_cash(booking)  # cash in hand; 20% commission = wallet dues
        # Crossing Rs.100 dues on this job forces worker offline at once.
        if booking.provider_id:
            _force_offline_if_dues(booking.provider)
        return
    if booking.payment_status == "paid":
        return
    from .payments import create_online_payment
    create_online_payment(booking)


@csrf_exempt
@require_POST
def customer_pay_booking(request, ref):
    return JsonResponse(
        {"error": "Pay using the UPI QR shown on the professional's page, "
                  "then submit the UTR. Payment is confirmed only after "
                  "NammaWork verifies it."},
        status=403)


@require_GET
def provider_wallet(request):
    profile, err = _require_provider(request)
    if err:
        return err
    balance = _wallet_balance(profile)
    entries = [{"type": e.entry_type, "amount": str(e.amount), "note": e.note,
                "booking": e.booking.ref_code if e.booking else None,
                "created_at": e.created_at.isoformat()}
               for e in profile.wallet_entries.select_related("booking")[:50]]
    return JsonResponse({"balance": str(balance),
                         "commission_percent": str(__import__("core.payments", fromlist=["x"]).commission_percent()),
                         "due_limit": WALLET_DUE_LIMIT,
                         "blocked": balance < -WALLET_DUE_LIMIT,
                         "entries": entries})


@require_GET
def deals(request):
    """Value-deal cards for customer home (Claude Step-3 improvement)."""
    qs = (Service.objects.filter(active=True, is_deal=True)
          .select_related("category").order_by("sort_order", "name"))
    return _paginate(request, qs, _service_json)


@require_GET
def provider_earnings(request):
    """Earnings summary: today / 7d / 30d / total (Claude Step-3 improvement)."""
    from datetime import timedelta
    from django.db.models import Sum
    from django.utils import timezone
    profile, err = _require_provider(request)
    if err:
        return err
    done = Booking.objects.filter(provider=profile, status="completed")
    now = timezone.now()

    def total(qs):
        return str(qs.aggregate(t=Sum("worker_earning"))["t"] or 0)

    return JsonResponse({
        "today": total(done.filter(updated_at__date=now.date())),
        "last_7_days": total(done.filter(updated_at__gte=now - timedelta(days=7))),
        "last_30_days": total(done.filter(updated_at__gte=now - timedelta(days=30))),
        "total": total(done),
        "completed_jobs": done.count(),
        "wallet_balance": str(_wallet_balance(profile)),
        "dues_blocked": _force_offline_if_dues(profile),
        "commission_percent": str(__import__("core.payments", fromlist=["x"]).commission_percent()),
    })


@csrf_exempt
@require_POST
def provider_request_payment(request, ref):
    """Worker requests online payment before completing. Job stays in progress
    until customer pays; only then worker can click Completed."""
    profile, err = _require_provider(request)
    if err:
        return err
    booking = (Booking.objects.select_related("provider", "service", "locality")
               .filter(ref_code=ref, provider=profile).first())
    if booking is None:
        return JsonResponse({"error": "booking not found"}, status=404)
    if booking.status != "in_progress":
        return JsonResponse({"error": "start service before requesting payment"}, status=400)
    from .payments import create_online_payment
    txn, qr = create_online_payment(booking)
    d = _booking_json(booking)
    from .payments import upi_configured
    d.update({"qr_payload": qr, "order_id": txn.order_id,
              "amount": str(txn.amount), "test_mode": txn.is_test,
              "upi_configured": upi_configured(), "payment_txn_status": txn.status,
              "message": ("TEST MODE - NammaWork UPI ID not set yet, "
                          "no real money" if txn.is_test else
                          "Customer pays by UPI QR, then submits UTR. "
                          "Complete only after verification.")})
    return JsonResponse(d)


@csrf_exempt
@require_POST
def provider_confirm_payment(request, ref):
    return JsonResponse(
        {"error": "Payment is confirmed only after NammaWork verifies "
                  "the UTR in the bank (or UPI gateway webhook). "
                  "Customer claim alone is not confirmation."},
        status=403)


@csrf_exempt
@require_POST
def customer_rate_booking(request, ref):
    """Rate worker after completion, like Urban Company / Porter."""
    profile, err = _require_customer(request)
    if err:
        return err
    from .models import Review
    try:
        data = json.loads(request.body or "{}")
        rating = int(data.get("rating", 0))
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({"error": "rating 1-5 required"}, status=400)
    if not 1 <= rating <= 5:
        return JsonResponse({"error": "rating 1-5 required"}, status=400)
    booking = Booking.objects.select_related("provider").filter(ref_code=ref).first()
    if booking is None or not booking.customer_phone.endswith(profile.phone):
        return JsonResponse({"error": "booking not found"}, status=404)
    if booking.status != "completed":
        return JsonResponse({"error": "rate after job completed"}, status=400)
    # Idempotent/once: existing review is returned unchanged.
    review, created = Review.objects.get_or_create(
        booking=booking,
        defaults={"provider": booking.provider, "customer_name": booking.customer_name,
                  "rating": rating, "comment": str(data.get("comment", ""))[:500]})
    return JsonResponse({"status": "rated" if created else "already_reviewed",
                         "rating": review.rating,
                         "review": {"rating": review.rating,
                                    "comment": review.comment or "",
                                    "created_at": review.created_at.isoformat()}})


def _notify(audience, title, body="", phone="", provider=None, booking_ref=""):
    try:
        Notification.objects.create(audience=audience, title=title, body=body,
            phone=re.sub(r"\D","",phone or "")[-10:], provider=provider, booking_ref=booking_ref)
    except Exception:
        pass

def _notif_json(n):
    return {"id": n.id, "title": n.title, "body": n.body, "booking_ref": n.booking_ref,
            "is_read": n.is_read, "created_at": n.created_at.isoformat()}

@require_GET
def customer_notifications(request):
    profile, err = _require_customer(request)
    if err:
        return err
    phone = profile.phone[-10:]
    qs = Notification.objects.filter(audience="customer", phone=phone)[:50]
    return JsonResponse({"results":[_notif_json(n) for n in qs],
                         "unread": Notification.objects.filter(audience="customer",phone=phone,is_read=False).count()})

@csrf_exempt
@require_POST
def customer_notifications_read(request):
    profile, err = _require_customer(request)
    if err:
        return err
    phone = profile.phone[-10:]
    Notification.objects.filter(audience="customer",phone=phone,is_read=False).update(is_read=True)
    return JsonResponse({"ok":True})

@require_GET
def provider_notifications(request):
    profile, err = _require_provider(request)
    if err: return err
    qs = Notification.objects.filter(audience="worker", provider=profile)[:50]
    return JsonResponse({"results":[_notif_json(n) for n in qs],
                         "unread": Notification.objects.filter(audience="worker",provider=profile,is_read=False).count()})

@csrf_exempt
@require_POST
def provider_notifications_read(request):
    profile, err = _require_provider(request)
    if err: return err
    Notification.objects.filter(audience="worker",provider=profile,is_read=False).update(is_read=True)
    return JsonResponse({"ok":True})

@csrf_exempt
@require_POST
def msg91_otp_login(request):
    """Verify MSG91 widget access token server-side, then login customer or worker."""
    import os, urllib.request
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    access_token = str(data.get("access_token", "")).strip()
    phone = re.sub(r"\D", "", str(data.get("phone", "")))[-10:]
    name = str(data.get("name", "")).strip()
    role = str(data.get("role", "customer")).strip()
    if not access_token or len(phone) != 10:
        return JsonResponse({"error": "OTP verification token and mobile number required"}, status=400)
    limited = rate_limited(request, "msg91_login", 10, 600,
                           identifier=phone) or \
        auth_locked(request, "msg91_login", phone)
    if limited:
        return limited
    authkey = os.environ.get("MSG91_AUTHKEY", "")
    if not authkey:
        return JsonResponse({"error": "OTP server key not configured yet"}, status=503)
    req = urllib.request.Request(
        "https://control.msg91.com/api/v5/widget/verifyAccessToken",
        data=json.dumps({"authkey": authkey, "access-token": access_token}).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read().decode() or "{}")
    except Exception:
        return JsonResponse({"error": "OTP verification failed. Try again."}, status=502)
    if str(result.get("type", "")).lower() != "success":
        locked = record_auth_failure(request, "msg91_login", phone)
        return locked or JsonResponse({"error": "OTP not verified"}, status=401)
    # Bind token to phone: a valid OTP for YOUR number must not log you
    # in as someone else. MSG91 returns the verified identifier; fail
    # closed if it is missing or does not match the submitted phone.
    def _find_identifier(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k.lower() in ("identifier", "mobile", "mobile_number", "message",
                                 "phone", "phone_number") and v:
                    return re.sub(r"\D", "", str(v))[-10:]
            for v in obj.values():
                found = _find_identifier(v)
                if found:
                    return found
        return ""
    if _find_identifier(result) != phone:
        locked = record_auth_failure(request, "msg91_login", phone)
        return locked or JsonResponse(
            {"error": "OTP not verified for this mobile number"}, status=401)
    clear_auth_failures(request, "msg91_login", phone)
    if role == "worker":
        profile = ProviderProfile.objects.filter(phone__endswith=phone).select_related("user").first()
        if profile is None:
            return JsonResponse({"error": "No worker account with this mobile number. Please register first."}, status=404)
        if not profile.aadhaar_verified and not profile.user.username.startswith("demo_"):
            return JsonResponse({"error": "Complete DigiLocker verification first. You cannot login till DigiLocker is verified.", "kyc_required": True}, status=403)
        if not profile.is_approved and not profile.user.username.startswith("demo_"):
            return JsonResponse({"error": "your profile is waiting for admin approval"}, status=403)
        profile.phone_verified = True
        profile.save(update_fields=["phone_verified"])
        login(request, profile.user)
        return JsonResponse({"provider": _provider_json(profile), "token": _make_token(profile.user)})
    profile = CustomerProfile.objects.filter(phone=phone).select_related("user").first()
    if profile is None:
        from django.contrib.auth.models import User
        from django.utils.crypto import get_random_string
        user = User.objects.create_user(username="cust_" + phone,
            password=get_random_string(32), first_name=name or "Customer")
        profile = CustomerProfile.objects.create(user=user, phone=phone)
        Booking.objects.filter(customer_phone__endswith=phone).update(customer=user)
    login(request, profile.user)
    return JsonResponse({"customer": _customer_json(profile), "token": _make_token(profile.user)})

@csrf_exempt
@require_POST
def provider_kyc_submit(request):
    """Worker KYC: DigiLocker Aadhaar, PAN, bank penny-drop.
    Real verification runs through KYC aggregator when KYC_API_KEY is set in
    server env; until then submissions are saved as pending for admin check.
    Never store full Aadhaar/PAN/bank account - last 4 only."""
    import os
    profile, err = _require_provider(request)
    if err:
        return err
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    kind = str(data.get("kind", "")).strip()
    if kind == "pan":
        pan = re.sub(r"[^A-Za-z0-9]", "", str(data.get("pan", ""))).upper()
        if not re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", pan):
            return JsonResponse({"error": "Enter valid PAN (example ABCDE1234F)"}, status=400)
        profile.pan_last4 = pan[-4:]
        profile.save(update_fields=["pan_last4"])
    elif kind == "bank":
        acct = re.sub(r"\D", "", str(data.get("account_number", "")))
        ifsc = re.sub(r"[^A-Za-z0-9]", "", str(data.get("ifsc", ""))).upper()
        if len(acct) < 9 or not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", ifsc):
            return JsonResponse({"error": "Enter valid bank account number and IFSC"}, status=400)
        profile.bank_account_last4 = acct[-4:]
        profile.bank_ifsc = ifsc
        profile.save(update_fields=["bank_account_last4", "bank_ifsc"])
    elif kind == "digilocker":
        profile.digilocker_reference = "requested"
        profile.save(update_fields=["digilocker_reference"])
    else:
        return JsonResponse({"error": "kind must be pan, bank or digilocker"}, status=400)
    configured = bool(os.environ.get("KYC_API_KEY", ""))
    return JsonResponse({
        "ok": True, "kind": kind,
        "status": "verification_started" if configured else "pending_admin_check",
        "message": ("Verification started." if configured else
                    "Saved. Admin will verify. Auto verification starts after KYC API key is added.")})

@require_GET
def provider_kyc_status(request):
    profile, err = _require_provider(request)
    if err:
        return err
    return JsonResponse({
        "phone_verified": profile.phone_verified,
        "aadhaar_verified": profile.aadhaar_verified,
        "aadhaar_last4": profile.aadhaar_last4,
        "pan_verified": profile.pan_verified, "pan_last4": profile.pan_last4,
        "bank_verified": profile.bank_verified,
        "bank_account_last4": profile.bank_account_last4,
        "bank_ifsc": profile.bank_ifsc})

@csrf_exempt
@require_POST
def kyc_verify_documents(request):
    """Registration document checks before account creation:
    PAN format, bank IFSC format, account format.
    Full DigiLocker/PAN-name/penny-drop verification needs KYC aggregator key."""
    import urllib.request, urllib.error
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    limited = rate_limited(request, "kyc_verify_documents", 20, 3600)
    if limited:
        return limited
    pan = re.sub(r"[^A-Za-z0-9]", "", str(data.get("pan", ""))).upper()
    if not re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", pan):
        return JsonResponse({"ok": False, "error": "PAN number is not valid"}, status=400)
    acct = re.sub(r"\D", "", str(data.get("bank_account_number", "")))
    if len(acct) < 9:
        return JsonResponse({"ok": False, "error": "Bank account number is not valid"}, status=400)
    ifsc = re.sub(r"[^A-Za-z0-9]", "", str(data.get("bank_ifsc", ""))).upper()
    if not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", ifsc):
        return JsonResponse({"ok": False, "error": "IFSC code is not valid"}, status=400)
    # IFSC format validated above; bank/branch lookup removed with the
    # old gateway dependency. Admin verifies bank details manually.
    bank = branch = ""
    return JsonResponse({"ok": True, "pan_valid": True, "bank": bank,
                         "branch": branch, "ifsc": ifsc})


@csrf_exempt
def provider_check_phone(request):
    """Worker OTP login pre-check: only registered, DigiLocker-verified,
    admin-approved workers may receive an OTP login. Rate-limited;
    returns no personal data."""
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    phone = re.sub(r"\D", "", str(data.get("phone", "") or request.GET.get("phone", "")))[-10:]
    if len(phone) != 10:
        return JsonResponse({"error": "enter valid 10-digit mobile number"}, status=400)
    limited = rate_limited(request, "provider_check_phone", 10, 600, identifier=phone)
    if limited:
        return limited
    profile = ProviderProfile.objects.filter(phone__endswith=phone).select_related("user").first()
    if profile is None:
        return JsonResponse(
            {"error": "No worker account with this mobile number. Please register first."},
            status=404)
    if not profile.aadhaar_verified and not profile.user.username.startswith("demo_"):
        return JsonResponse(
            {"error": "Complete DigiLocker verification first. You cannot login till DigiLocker is verified.",
             "kyc_required": True}, status=403)
    if not profile.is_approved and not profile.user.username.startswith("demo_"):
        return JsonResponse({"error": "your profile is waiting for admin approval"}, status=403)
    return JsonResponse({"ok": True})
