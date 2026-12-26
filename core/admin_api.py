"""Admin website API — separate static admin site (nammaworkadmin).

Staff-only. Login returns a signed Bearer token (12 hours) because the
admin site is on a different domain than this API, so session cookies
are blocked cross-site (same reason as the worker site).
"""
import json
from decimal import Decimal, InvalidOperation

from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core import signing
from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import (AICallNote, Booking, CustomerProfile, PayoutRequest,
                     PlatformSettings, ProviderProfile, ServiceCategory,
                     WalletEntry)
from .payments import wallet_balance

TOKEN_SALT = "nammawork-admin"
TOKEN_MAX_AGE = 60 * 60 * 12  # 12 hours


def _body(request):
    try:
        return json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return {}


def make_admin_token(user):
    return signing.dumps({"uid": user.id}, salt=TOKEN_SALT)


def staff_user(request):
    """Staff user from session login or admin Bearer token, else None."""
    user = request.user if request.user.is_authenticated else None
    if user is None:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            try:
                data = signing.loads(auth[7:], salt=TOKEN_SALT,
                                     max_age=TOKEN_MAX_AGE)
            except signing.BadSignature:
                return None
            user = User.objects.filter(pk=data.get("uid")).first()
    if user is not None and user.is_active and user.is_staff:
        return user
    return None


def _require_admin(request):
    user = staff_user(request)
    if user is None:
        return None, JsonResponse({"error": "admin login required"}, status=401)
    return user, None


@csrf_exempt
@require_POST
def admin_login(request):
    data = _body(request)
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    user = authenticate(username=username, password=password)
    if user is None or not user.is_active or not user.is_staff:
        return JsonResponse({"error": "wrong username or password"}, status=401)
    return JsonResponse({"token": make_admin_token(user),
                         "username": user.username})


@require_GET
def admin_me(request):
    user, err = _require_admin(request)
    if err:
        return err
    return JsonResponse({"username": user.username, "email": user.email})


def _worker_json(p):
    return {
        "id": p.id,
        "name": p.display_name,
        "business_name": p.business_name,
        "username": p.user.username,
        "email": p.user.email,
        "phone": p.phone,
        "experience_years": p.experience_years,
        "work": [c.name for c in p.categories],
        "areas": [a.name for a in p.areas.all()],
        "address": p.address,
        "upi_id": p.upi_id,
        "rating_avg": p.rating_avg,
        "rating_count": p.rating_count,
        "is_approved": p.is_approved,
        "is_available": p.is_available,
        "is_demo": p.is_demo,
        "is_featured": p.is_featured,
        "wallet_balance": str(wallet_balance(p)),
        "kyc": {
            "phone_verified": p.phone_verified,
            "aadhaar_verified": p.aadhaar_verified,
            "aadhaar_last4": p.aadhaar_last4,
            "pan_verified": p.pan_verified,
            "pan_last4": p.pan_last4,
            "bank_verified": p.bank_verified,
            "bank_account_last4": p.bank_account_last4,
            "bank_ifsc": p.bank_ifsc,
            "bank_holder_name": p.bank_holder_name,
        },
        "created_at": p.created_at.isoformat(),
    }


def _booking_json(b):
    return {
        "ref": b.ref_code,
        "status": b.status,
        "customer_name": b.customer_name,
        "customer_phone": b.customer_phone,
        "worker": b.provider.display_name if b.provider else "",
        "service": b.service.name if b.service else "",
        "locality": b.locality.name if b.locality else "",
        "area_detail": b.area_detail,
        "preferred_date": b.preferred_date.isoformat() if b.preferred_date else "",
        "preferred_time": b.preferred_time,
        "final_amount": str(b.final_amount) if b.final_amount is not None else None,
        "payment_method": b.payment_method,
        "payment_status": b.payment_status,
        "commission_amount": str(b.commission_amount) if b.commission_amount is not None else None,
        "worker_earning": str(b.worker_earning) if b.worker_earning is not None else None,
        "created_at": b.created_at.isoformat(),
    }


@require_GET
def admin_dashboard(request):
    user, err = _require_admin(request)
    if err:
        return err
    providers = ProviderProfile.objects.all()
    bookings = Booking.objects.all()
    by_status = dict(bookings.values("status")
                     .annotate(n=Count("id")).values_list("status", "n"))
    dues = (WalletEntry.objects.values("provider_id")
            .annotate(balance=Sum("amount")).filter(balance__lt=0))
    return JsonResponse({
        "username": user.username,
        "workers_total": providers.count(),
        "workers_pending": providers.filter(is_approved=False).count(),
        "workers_approved": providers.filter(is_approved=True).count(),
        "workers_online": providers.filter(is_approved=True, is_available=True).count(),
        "workers_demo": providers.filter(is_demo=True).count(),
        "kyc_incomplete": providers.filter(is_approved=True).filter(
            Q(aadhaar_verified=False) | Q(pan_verified=False)
            | Q(bank_verified=False)).count(),
        "customers_total": CustomerProfile.objects.count(),
        "bookings_total": bookings.count(),
        "bookings_today": bookings.filter(created_at__date=timezone.localdate()).count(),
        "bookings_by_status": by_status,
        "commission_total": str(bookings.filter(status="completed").aggregate(
            t=Sum("commission_amount"))["t"] or 0),
        "dues_total": str(sum((-d["balance"] for d in dues), Decimal("0"))),
        "dues_workers": dues.count(),
        "payouts_pending": PayoutRequest.objects.filter(status="requested").count(),
        "support_open": AICallNote.objects.exclude(
            status=AICallNote.STATUS_RESOLVED).count(),
        "support_overdue": sum(1 for n in AICallNote.objects.exclude(
            status=AICallNote.STATUS_RESOLVED) if n.is_overdue),
        "categories_active": ServiceCategory.objects.filter(active=True).count(),
        "recent_bookings": [_booking_json(b) for b in bookings.select_related(
            "provider", "service", "locality")[:10]],
        "pending_workers": [_worker_json(p) for p in providers.filter(
            is_approved=False).select_related("user").prefetch_related(
            "areas", "offered_services__service__category")
            .order_by("-created_at")[:10]],
    })


@require_GET
def admin_workers(request):
    _, err = _require_admin(request)
    if err:
        return err
    tab = request.GET.get("tab", "pending")
    q = request.GET.get("q", "").strip()
    qs = (ProviderProfile.objects.select_related("user")
          .prefetch_related("areas", "offered_services__service__category")
          .order_by("-created_at"))
    if tab == "pending":
        qs = qs.filter(is_approved=False)
    elif tab == "approved":
        qs = qs.filter(is_approved=True)
    elif tab == "demo":
        qs = qs.filter(is_demo=True)
    if q:
        qs = qs.filter(Q(display_name__icontains=q) | Q(phone__icontains=q)
                       | Q(user__username__icontains=q))
    return JsonResponse({
        "tab": tab,
        "pending_count": ProviderProfile.objects.filter(is_approved=False).count(),
        "results": [_worker_json(p) for p in qs[:100]],
    })


@csrf_exempt
@require_POST
def admin_worker_action(request, pk):
    _, err = _require_admin(request)
    if err:
        return err
    profile = ProviderProfile.objects.filter(pk=pk).first()
    if profile is None:
        return JsonResponse({"error": "worker not found"}, status=404)
    action = str(_body(request).get("action", ""))
    now = timezone.now()
    if action == "verify_phone":
        profile.phone_verified = True
        profile.phone_verified_at = now
    elif action == "verify_aadhaar":
        profile.aadhaar_verified = True
        profile.aadhaar_verification_method = "manual"
        profile.aadhaar_verified_at = now
    elif action == "verify_pan":
        profile.pan_verified = True
    elif action == "verify_bank":
        profile.bank_verified = True
    elif action == "approve":
        missing = [name for name, ok in [
            ("phone", profile.phone_verified),
            ("Aadhaar", profile.aadhaar_verified),
            ("PAN", profile.pan_verified),
            ("bank", profile.bank_verified),
        ] if not ok]
        if missing:
            return JsonResponse(
                {"error": "Cannot approve yet. Verify first: " + ", ".join(missing)},
                status=400)
        profile.is_approved = True
    elif action == "reject":
        profile.is_approved = False
    elif action == "feature":
        profile.is_featured = True
    elif action == "unfeature":
        profile.is_featured = False
    else:
        return JsonResponse({"error": "unknown action"}, status=400)
    profile.save()
    return JsonResponse({"ok": True, "worker": _worker_json(profile)})


@require_GET
def admin_bookings(request):
    _, err = _require_admin(request)
    if err:
        return err
    status = request.GET.get("status", "").strip()
    q = request.GET.get("q", "").strip()
    qs = (Booking.objects.select_related("provider", "service", "locality")
          .order_by("-created_at"))
    if status:
        qs = qs.filter(status=status)
    if q:
        qs = qs.filter(Q(ref_code__icontains=q) | Q(customer_name__icontains=q)
                       | Q(customer_phone__icontains=q)
                       | Q(provider__display_name__icontains=q))
    return JsonResponse({"results": [_booking_json(b) for b in qs[:100]]})


@require_GET
def admin_customers(request):
    _, err = _require_admin(request)
    if err:
        return err
    qs = (CustomerProfile.objects.select_related("user")
          .annotate(n_bookings=Count("user__customer_bookings"))
          .order_by("-created_at")[:100])
    return JsonResponse({"results": [{
        "id": c.id,
        "name": c.user.get_full_name() or c.user.first_name or c.user.username,
        "phone": c.phone,
        "bookings": c.n_bookings,
        "created_at": c.created_at.isoformat(),
    } for c in qs]})


@require_GET
def admin_support(request):
    _, err = _require_admin(request)
    if err:
        return err
    qs = AICallNote.objects.select_related("assigned_to").order_by(
        "status", "promised_by")[:100]
    return JsonResponse({"results": [{
        "id": n.id, "ref": n.ref_code, "caller_type": n.caller_type,
        "caller_name": n.caller_name, "caller_phone": n.caller_phone,
        "problem": n.problem, "booking_ref": n.booking_ref,
        "status": n.status, "is_overdue": n.is_overdue,
        "assigned_to": n.assigned_to.username if n.assigned_to else None,
        "created_at": n.created_at.isoformat(),
    } for n in qs]})


@csrf_exempt
@require_POST
def admin_support_action(request, pk):
    user, err = _require_admin(request)
    if err:
        return err
    note = AICallNote.objects.filter(pk=pk).first()
    if note is None:
        return JsonResponse({"error": "support note not found"}, status=404)
    action = str(_body(request).get("action", ""))
    if action == "take":
        note.assigned_to = user
        note.status = AICallNote.STATUS_IN_PROGRESS
    elif action == "resolve":
        note.status = AICallNote.STATUS_RESOLVED
        note.resolved_at = timezone.now()
        if not note.assigned_to:
            note.assigned_to = user
    else:
        return JsonResponse({"error": "unknown action"}, status=400)
    note.save()
    return JsonResponse({"ok": True, "status": note.status})


@csrf_exempt
def admin_settings(request):
    """GET: commission + categories. POST: update commission/support phone."""
    _, err = _require_admin(request)
    if err:
        return err
    cfg = PlatformSettings.get()
    if request.method == "POST":
        data = _body(request)
        if "commission_percent" in data:
            try:
                pct = Decimal(str(data["commission_percent"]))
            except InvalidOperation:
                return JsonResponse({"error": "valid commission % required"},
                                    status=400)
            if pct < 0 or pct > 50:
                return JsonResponse({"error": "commission must be 0–50%"},
                                    status=400)
            cfg.commission_percent = pct
        if "support_phone" in data:
            cfg.support_phone = str(data["support_phone"]).strip()[:20]
        cfg.save()
    cats = (ServiceCategory.objects.all()
            .annotate(n_services=Count("services", distinct=True))
            .order_by("sort_order", "name"))
    return JsonResponse({
        "commission_percent": f"{cfg.commission_percent:.2f}",
        "support_phone": cfg.support_phone,
        "categories": [{"id": c.id, "name": c.name, "slug": c.slug,
                        "icon": c.icon, "active": c.active,
                        "services": c.n_services} for c in cats],
    })


@csrf_exempt
@require_POST
def admin_category_toggle(request, pk):
    _, err = _require_admin(request)
    if err:
        return err
    cat = ServiceCategory.objects.filter(pk=pk).first()
    if cat is None:
        return JsonResponse({"error": "category not found"}, status=404)
    cat.active = not cat.active
    cat.save(update_fields=["active"])
    return JsonResponse({"ok": True, "id": cat.id, "active": cat.active})
