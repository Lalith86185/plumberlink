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
from django.db.models import Count, Q
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import Booking, Locality, ProviderProfile, Service, ServiceCategory

MAX_PAGE_SIZE = 50

# Valid booking status moves a professional may make (happy path + reject).
PRO_TRANSITIONS = {
    Booking.STATUS_REQUESTED: {Booking.STATUS_ACCEPTED, Booking.STATUS_REJECTED},
    Booking.STATUS_ACCEPTED: {Booking.STATUS_ON_THE_WAY, Booking.STATUS_CANCELLED},
    Booking.STATUS_ON_THE_WAY: {Booking.STATUS_IN_PROGRESS},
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
    total = qs.count()
    start = (page - 1) * size
    items = [serialize(obj) for obj in qs[start:start + size]]
    return JsonResponse({
        "page": page, "page_size": size, "total": total,
        "has_next": start + size < total, "results": items,
    })


def _provider_json(p):
    return {
        "id": p.id,
        "display_name": p.display_name,
        "business_name": p.business_name,
        "phone": p.phone,
        "experience_years": p.experience_years,
        "emergency_available": p.emergency_available,
        "rating_avg": p.rating_avg,
        "rating_count": p.rating_count,
        "is_demo": p.is_demo,
        "categories": [c.slug for c in p.categories],
        "areas": [a.slug for a in p.areas.all()],
        "services": [
            {"slug": ps.service.slug, "name": ps.service.name,
             "category": ps.service.category.slug,
             "price_from": str(ps.price_from) if ps.price_from is not None else None}
            for ps in p.offered_services.all()
        ],
    }


def _booking_json(b):
    return {
        "ref_code": b.ref_code,
        "status": b.status,
        "provider_id": b.provider_id,
        "provider_name": b.provider.display_name,
        "service": b.service.name if b.service else None,
        "locality": b.locality.name if b.locality else None,
        "preferred_date": b.preferred_date.isoformat() if b.preferred_date else None,
        "preferred_time": b.preferred_time,
        "created_at": b.created_at.isoformat(),
    }


@require_GET
def health(request):
    return JsonResponse({"status": "ok", "service": "nammawork-api", "version": "v1"})


@require_GET
def categories(request):
    """Customer app home screen. Rarely changes -> clients/CDN may cache."""
    qs = (ServiceCategory.objects.filter(active=True)
          .prefetch_related("services").order_by("sort_order", "name"))
    data = [{
        "slug": c.slug, "name": c.name, "icon": c.icon, "tagline": c.tagline,
        "services": [{"slug": s.slug, "name": s.name}
                     for s in c.services.all() if s.active],
    } for c in qs]
    resp = JsonResponse({"results": data})
    resp["Cache-Control"] = "public, max-age=300"
    return resp


@require_GET
def localities(request):
    qs = Locality.objects.filter(active=True).order_by("city", "name")
    resp = JsonResponse({"results": [
        {"slug": loc.slug, "name": loc.name, "city": loc.city} for loc in qs]})
    resp["Cache-Control"] = "public, max-age=300"
    return resp


@require_GET
def providers(request):
    """Customer search. Only approved + available professionals are public."""
    qs = (ProviderProfile.objects.filter(is_approved=True, is_available=True)
          .prefetch_related("areas", "offered_services__service__category")
          .order_by("-is_featured", "-rating_avg", "display_name"))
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
    return _paginate(request, qs.distinct(), _provider_json)


@require_GET
def provider_detail(request, pk):
    p = (ProviderProfile.objects.filter(pk=pk, is_approved=True, is_available=True)
         .prefetch_related("areas", "offered_services__service__category").first())
    if p is None:
        return JsonResponse({"error": "professional not found"}, status=404)
    return JsonResponse(_provider_json(p))


@csrf_exempt  # guest booking from apps; replace with OTP/JWT + rate limit at launch
@require_POST
def booking_create(request):
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)

    name = str(data.get("customer_name", "")).strip()
    phone = re.sub(r"\D", "", str(data.get("customer_phone", "")))
    provider_id = data.get("provider_id")
    if not name or not (10 <= len(phone) <= 15) or not provider_id:
        return JsonResponse(
            {"error": "customer_name, valid customer_phone and provider_id required"},
            status=400)

    provider = ProviderProfile.objects.filter(
        pk=provider_id, is_approved=True, is_available=True).first()
    if provider is None:
        return JsonResponse({"error": "professional not available"}, status=404)

    service = None
    if data.get("service_slug"):
        service = Service.objects.filter(
            slug=data["service_slug"], active=True,
            providerprofile=provider).first()
        if service is None:
            return JsonResponse(
                {"error": "this professional does not offer that service"}, status=400)

    locality = None
    if data.get("locality_slug"):
        locality = Locality.objects.filter(slug=data["locality_slug"], active=True).first()

    booking = Booking.objects.create(
        provider=provider, customer_name=name, customer_phone=phone,
        service=service, locality=locality,
        area_detail=str(data.get("area_detail", ""))[:200],
        preferred_time=str(data.get("preferred_time", ""))[:40],
        notes=str(data.get("notes", ""))[:1000],
        customer=request.user if request.user.is_authenticated else None,
    )
    return JsonResponse(_booking_json(booking), status=201)


@require_GET
def booking_track(request, ref):
    """Customer tracking: ref code alone is not enough — phone must match."""
    phone = re.sub(r"\D", "", request.GET.get("phone", ""))
    booking = (Booking.objects.select_related("provider", "service", "locality")
               .filter(ref_code=ref).first())
    if booking is None or not phone or \
            re.sub(r"\D", "", booking.customer_phone)[-10:] != phone[-10:]:
        return JsonResponse({"error": "booking not found"}, status=404)
    return JsonResponse(_booking_json(booking))


def _require_provider(request):
    if not request.user.is_authenticated:
        return None, JsonResponse({"error": "login required"}, status=401)
    profile = getattr(request.user, "provider_profile", None)
    if profile is None:
        return None, JsonResponse({"error": "professional account required"}, status=403)
    return profile, None


@csrf_exempt  # app login; add rate-limiting + OTP/JWT before public launch
@require_POST
def provider_login(request):
    """Pro app login. Only approved professional accounts may enter."""
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    user = authenticate(request, username=str(data.get("username", "")).strip(),
                        password=str(data.get("password", "")))
    if user is None:
        return JsonResponse({"error": "wrong username or password"}, status=401)
    profile = getattr(user, "provider_profile", None)
    if profile is None:
        return JsonResponse({"error": "this is not a professional account"}, status=403)
    if not profile.is_approved:
        return JsonResponse(
            {"error": "your profile is waiting for admin approval"}, status=403)
    login(request, user)
    return JsonResponse({"provider": _provider_json(profile)})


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
    return JsonResponse({"provider": _provider_json(profile),
                         "is_approved": profile.is_approved,
                         "is_available": profile.is_available})


@require_GET
def provider_bookings(request):
    """Pro app: only the logged-in professional's own bookings."""
    profile, err = _require_provider(request)
    if err:
        return err
    qs = (Booking.objects.filter(provider=profile)
          .select_related("provider", "service", "locality")
          .order_by("-created_at"))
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
    booking.status = new_status
    booking.save(update_fields=["status", "updated_at"])
    return JsonResponse(_booking_json(booking))


@require_GET
def admin_stats(request):
    """Admin website dashboard numbers. Staff/team only."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login required"}, status=401)
    if not request.user.is_staff:
        return JsonResponse({"error": "staff access required"}, status=403)
    by_status = dict(Booking.objects.values("status")
                     .annotate(n=Count("id")).values_list("status", "n"))
    return JsonResponse({
        "professionals_total": ProviderProfile.objects.count(),
        "professionals_pending_approval":
            ProviderProfile.objects.filter(is_approved=False).count(),
        "bookings_total": Booking.objects.count(),
        "bookings_by_status": by_status,
        "categories_active": ServiceCategory.objects.filter(active=True).count(),
        "localities_active": Locality.objects.filter(active=True).count(),
    })
