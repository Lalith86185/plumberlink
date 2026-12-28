"""Admin website API — separate static admin site (nammaworkadmin).

Staff-only, role-based (owner / verifier / support / finance; superuser
is owner). Login returns a signed Bearer token (30 days, owner chose remember-me) because the
admin site is on a different domain than this API, so session cookies
are blocked cross-site (same reason as the worker site). Optional TOTP
two-factor login per staff user. Every important action is audit-logged.
"""
import base64
import csv
import hashlib
import hmac
import json
import secrets
import struct
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.contrib.auth.models import User
from django.core import signing
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import (AdminAuditLog, AdminRole, AdminTwoFactor, AICallNote,
                     Booking, Complaint, CustomerProfile, Locality,
                     Notification, NotificationLog, PaymentTransaction,
                     PayoutRequest, PlatformSettings, ProviderProfile,
                     Review, Service, ServiceCategory, WalletEntry)
from .payments import wallet_balance
from .ratelimit import (auth_locked, clear_auth_failures, rate_limited,
                        record_auth_failure, _client_ip)

TOKEN_SALT = "nammawork-admin"
TOKEN_MAX_AGE = 60 * 60 * 24 * 30  # 30 days (remember me)

# ---------------------------------------------------------------- roles
ALL_PERMISSIONS = ["dashboard", "workers", "bookings", "customers",
                   "complaints", "notifications", "support", "finance",
                   "reports", "catalog", "settings", "team", "audit"]
ROLE_PERMISSIONS = {
    "owner": ALL_PERMISSIONS,
    "verifier": ["dashboard", "workers"],
    "support": ["dashboard", "bookings", "customers", "complaints",
                "notifications", "support"],
    "finance": ["dashboard", "finance", "reports"],
    # Staff account with no role row yet: least access until owner assigns.
    "staff": ["dashboard"],
}


def role_of(user):
    if user is None:
        return None
    if user.is_superuser:
        return "owner"
    row = AdminRole.objects.filter(user=user).first()
    return row.role if row else "staff"


def permissions_of(user):
    return ROLE_PERMISSIONS.get(role_of(user), ["dashboard"])


def has_perm(user, perm):
    return user is not None and perm in permissions_of(user)


def _body(request):
    try:
        return json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return {}


def make_admin_token(user):
    return signing.dumps({"uid": user.id}, salt=TOKEN_SALT)


def _raw_user(request):
    # Bearer token (separate admin site) wins over any session cookie.
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            data = signing.loads(auth[7:], salt=TOKEN_SALT,
                                 max_age=TOKEN_MAX_AGE)
        except signing.BadSignature:
            return None
        return User.objects.filter(pk=data.get("uid")).first()
    return request.user if request.user.is_authenticated else None


def staff_user(request):
    """Staff user from session login or admin Bearer token, else None."""
    user = _raw_user(request)
    if user is not None and user.is_active and user.is_staff:
        return user
    return None


def _require_admin(request):
    user = staff_user(request)
    if user is None:
        raw = _raw_user(request)
        if raw is not None and raw.is_active:
            return None, JsonResponse(
                {"error": "staff access required"}, status=403)
        return None, JsonResponse({"error": "admin login required"}, status=401)
    return user, None


def require_perm(request, perm):
    """(user, error_response). 401 not logged in, 403 role not allowed."""
    user, err = _require_admin(request)
    if err:
        return None, err
    if not has_perm(user, perm):
        return None, JsonResponse(
            {"error": f"Your role ({role_of(user)}) cannot access this. "
                      "Ask the owner if you need it."}, status=403)
    return user, None


# ---------------------------------------------------------------- audit
def audit(user, action, target_type="", target_id="", details=""):
    try:
        AdminAuditLog.objects.create(
            actor=user if (user is not None and getattr(user, "pk", None)) else None,
            actor_name=(user.username if user is not None else "")[:120],
            action=action[:60], target_type=str(target_type)[:40],
            target_id=str(target_id)[:60], details=str(details)[:500])
    except Exception:
        pass  # audit must never break the actual action


def audit_attempt(username, action, details=""):
    try:
        AdminAuditLog.objects.create(
            actor=None, actor_name=str(username)[:120], action=action[:60],
            details=str(details)[:500])
    except Exception:
        pass


# ---------------------------------------------------------------- notify
def notify_worker(profile, title, body="", booking_ref=""):
    Notification.objects.create(audience="worker", provider=profile,
                                title=title[:160], body=body[:300],
                                booking_ref=booking_ref[:30])


def notify_customer(phone, title, body="", booking_ref=""):
    Notification.objects.create(audience="customer", phone=str(phone)[:20],
                                title=title[:160], body=body[:300],
                                booking_ref=booking_ref[:30])


# ---------------------------------------------------------------- TOTP
def _fernet():
    try:
        from cryptography.fernet import Fernet
    except Exception:
        return None
    key = base64.urlsafe_b64encode(
        hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    return Fernet(key)


def _encrypt_secret(secret):
    f = _fernet()
    if f is not None:
        return "f:" + f.encrypt(secret.encode()).decode()
    # Stdlib fallback: XOR stream from HMAC counters + encrypt-then-MAC.
    key = hashlib.sha256(("totp:" + settings.SECRET_KEY).encode()).digest()
    nonce = secrets.token_bytes(16)
    plain = secret.encode()
    stream = b""
    counter = 0
    while len(stream) < len(plain):
        stream += hmac.new(key, nonce + struct.pack(">I", counter),
                           hashlib.sha256).digest()
        counter += 1
    cipher = bytes(a ^ b for a, b in zip(plain, stream))
    tag = hmac.new(key, b"tag" + nonce + cipher, hashlib.sha256).digest()[:16]
    return "x:" + base64.urlsafe_b64encode(nonce + tag + cipher).decode()


def _decrypt_secret(stored):
    if not stored:
        return ""
    try:
        if stored.startswith("f:"):
            f = _fernet()
            return f.decrypt(stored[2:].encode()).decode() if f else ""
        if stored.startswith("x:"):
            raw = base64.urlsafe_b64decode(stored[2:].encode())
            nonce, tag, cipher = raw[:16], raw[16:32], raw[32:]
            key = hashlib.sha256(("totp:" + settings.SECRET_KEY).encode()).digest()
            expect = hmac.new(key, b"tag" + nonce + cipher,
                              hashlib.sha256).digest()[:16]
            if not hmac.compare_digest(tag, expect):
                return ""
            stream = b""
            counter = 0
            while len(stream) < len(cipher):
                stream += hmac.new(key, nonce + struct.pack(">I", counter),
                                   hashlib.sha256).digest()
                counter += 1
            return bytes(a ^ b for a, b in zip(cipher, stream)).decode()
    except Exception:
        return ""
    return ""


def totp_code(secret_b32, at=None):
    """RFC 6238 TOTP, 30s step, 6 digits."""
    key = base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))
    counter = int((at if at is not None else time.time()) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1000000:06d}"


def totp_valid(secret_b32, code):
    code = str(code or "").strip()
    if not secret_b32 or len(code) != 6 or not code.isdigit():
        return False
    now = time.time()
    return any(hmac.compare_digest(totp_code(secret_b32, now + delta), code)
               for delta in (-30, 0, 30))


def _two_factor_row(user):
    return AdminTwoFactor.objects.filter(user=user).first()


# ---------------------------------------------------------------- login
@csrf_exempt
@require_POST
def admin_login(request):
    data = _body(request)
    username = str(data.get("username", "")).strip()
    limited = rate_limited(request, "admin_login", 10, 300,
                           identifier=username.lower()) or \
        auth_locked(request, "admin_login", username.lower())
    if limited:
        # Audit lockout hits too (hashed IP, no password ever logged).
        ip_hash = hashlib.sha256(
            _client_ip(request).encode()).hexdigest()[:16]
        audit_attempt(username, "login_locked", details=f"ip_hash={ip_hash}")
        return limited
    password = str(data.get("password", ""))
    user = authenticate(username=username, password=password)
    if user is None or not user.is_active or not user.is_staff:
        ip_hash = hashlib.sha256(
            _client_ip(request).encode()).hexdigest()[:16]
        audit_attempt(username, "login_failed", details=f"ip_hash={ip_hash}")
        locked = record_auth_failure(request, "admin_login",
                                     username.lower())
        return locked or JsonResponse(
            {"error": "wrong username or password"}, status=401)
    row = _two_factor_row(user)
    if row is not None and row.enabled:
        code = str(data.get("totp_code", "")).strip()
        if not code:
            audit(user, "login_2fa_required")
            return JsonResponse({"two_factor_required": True,
                                 "username": user.username})
        if not totp_valid(_decrypt_secret(row.secret_encrypted), code):
            audit(user, "login_failed", details="wrong 2FA code")
            locked = record_auth_failure(request, "admin_login",
                                         username.lower())
            return locked or JsonResponse(
                {"error": "wrong 2FA code", "two_factor_required": True},
                status=401)
    clear_auth_failures(request, "admin_login", username.lower())
    audit(user, "login_success")
    return JsonResponse({"token": make_admin_token(user),
                         "username": user.username,
                         "role": role_of(user),
                         "permissions": permissions_of(user)})


@require_GET
def admin_me(request):
    user, err = _require_admin(request)
    if err:
        return err
    row = _two_factor_row(user)
    return JsonResponse({"username": user.username, "email": user.email,
                         "role": role_of(user),
                         "permissions": permissions_of(user),
                         "two_factor_enabled": bool(row and row.enabled)})


# ---------------------------------------------------------------- 2FA own
@require_GET
def admin_2fa_status(request):
    user, err = _require_admin(request)
    if err:
        return err
    row = _two_factor_row(user)
    return JsonResponse({"enabled": bool(row and row.enabled)})


@csrf_exempt
@require_POST
def admin_2fa_setup(request):
    """Start 2FA setup. Secret shown only to this logged-in user, once here."""
    user, err = _require_admin(request)
    if err:
        return err
    existing = _two_factor_row(user)
    if existing is not None and existing.enabled and not totp_valid(
            _decrypt_secret(existing.secret_encrypted),
            _body(request).get("totp_code", "")):
        return JsonResponse(
            {"error": "2FA already on. Enter current code to set up again."},
            status=400)
    secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
    row, _ = AdminTwoFactor.objects.get_or_create(user=user)
    row.secret_encrypted = _encrypt_secret(secret)
    row.enabled = False
    row.save()
    label = quote(f"NammaWork Admin:{user.username}")
    uri = (f"otpauth://totp/{label}?secret={secret}"
           f"&issuer={quote('NammaWork Admin')}&digits=6&period=30")
    return JsonResponse({"secret": secret, "otpauth_uri": uri,
                         "message": "Add this in your authenticator app, "
                                    "then enter the 6-digit code to confirm."})


@csrf_exempt
@require_POST
def admin_2fa_confirm(request):
    user, err = _require_admin(request)
    if err:
        return err
    row = _two_factor_row(user)
    if row is None or not row.secret_encrypted:
        return JsonResponse({"error": "start 2FA setup first"}, status=400)
    if not totp_valid(_decrypt_secret(row.secret_encrypted),
                      _body(request).get("totp_code", "")):
        return JsonResponse({"error": "wrong code, try again"}, status=400)
    row.enabled = True
    row.save(update_fields=["enabled", "updated_at"])
    audit(user, "2fa_enabled")
    return JsonResponse({"ok": True, "enabled": True})


@csrf_exempt
@require_POST
def admin_2fa_disable(request):
    user, err = _require_admin(request)
    if err:
        return err
    row = _two_factor_row(user)
    if row is None or not row.enabled:
        return JsonResponse({"error": "2FA is not enabled"}, status=400)
    if not totp_valid(_decrypt_secret(row.secret_encrypted),
                      _body(request).get("totp_code", "")):
        return JsonResponse({"error": "wrong code, 2FA stays on"}, status=400)
    row.enabled = False
    row.secret_encrypted = ""
    row.save(update_fields=["enabled", "secret_encrypted", "updated_at"])
    audit(user, "2fa_disabled")
    return JsonResponse({"ok": True, "enabled": False})


# ---------------------------------------------------------------- JSON
def _doc_json(verified, masked, verified_at, reference, rejection_reason,
              method=""):
    return {"verified": bool(verified), "masked": masked or "",
            "verified_at": verified_at.isoformat() if verified_at else None,
            "reference": reference or "",
            "method": method or "",
            "rejection_reason": rejection_reason or ""}


def _repair_digilocker(p):
    """A real DigiLocker reference is only written by digilocker_complete
    AFTER Sandbox returned success status. Older rows could hold that
    reference + last-4 but aadhaar_verified=False when the document
    fetch failed. Repair those; never touch rejected/manual rows."""
    ref = (p.digilocker_reference or "").strip()
    if (p.aadhaar_verified or not ref or ref == "requested"
            or ref.startswith("ADM-") or p.aadhaar_rejection_reason):
        return
    p.aadhaar_verified = True
    p.aadhaar_verification_method = "digilocker"
    if not p.aadhaar_verified_at:
        p.aadhaar_verified_at = p.updated_at or timezone.now()
    p.save(update_fields=["aadhaar_verified", "aadhaar_verification_method",
                          "aadhaar_verified_at", "updated_at"])


def _worker_json(p):
    _repair_digilocker(p)
    complaints = getattr(p, "complaints_count_ann", None)
    if complaints is None:
        complaints = p.complaints.count()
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
        "emergency_contact_name": p.emergency_contact_name,
        "emergency_contact_phone": p.emergency_contact_phone,
        "login_photos": [{"id": lp.id, "created_at": lp.created_at.isoformat(),
                          "image": "data:image/jpeg;base64," + lp.image_base64}
                         for lp in p.login_photos.all()[:10]],
        "digilocker_reference": p.digilocker_reference or "",
        "aadhaar_verified": p.aadhaar_verified,
        "aadhaar_verified_at": (p.aadhaar_verified_at.isoformat()
                                if p.aadhaar_verified_at else None),
        "aadhaar_verification_method": p.aadhaar_verification_method or "",
        "aadhaar_last4": p.aadhaar_last4 or "",
        "pan_last4": p.pan_last4 or "",
        "upi_id": p.upi_id,
        "rating_avg": p.rating_avg,
        "rating_count": p.rating_count,
        "is_approved": p.is_approved,
        "is_available": p.is_available,
        "is_suspended": p.is_suspended,
        "suspension_reason": p.suspension_reason,
        "rejection_reason": p.rejection_reason,
        "is_demo": p.is_demo,
        "is_featured": p.is_featured,
        "complaints_count": complaints,
        "repeat_offender": complaints >= 3,
        "wallet_balance": str(wallet_balance(p)),
        "kyc": {
            "phone": _doc_json(p.phone_verified, p.phone[-4:],
                               p.phone_verified_at, "", ""),
            "aadhaar": _doc_json(p.aadhaar_verified,
                                 ("••••" + p.aadhaar_last4) if p.aadhaar_last4 else "",
                                 p.aadhaar_verified_at, p.digilocker_reference,
                                 p.aadhaar_rejection_reason,
                                 p.aadhaar_verification_method),
            "pan": _doc_json(p.pan_verified,
                             ("••••" + p.pan_last4) if p.pan_last4 else "",
                             p.pan_verified_at, p.pan_reference,
                             p.pan_rejection_reason),
            "bank": _doc_json(p.bank_verified,
                              ("••••" + p.bank_account_last4) if p.bank_account_last4 else "",
                              p.bank_verified_at, p.bank_reference,
                              p.bank_rejection_reason),
            # legacy flat keys (older admin UI / checks)
            "phone_verified": p.phone_verified,
            "aadhaar_verified": p.aadhaar_verified,
            "aadhaar_last4": p.aadhaar_last4,
            "pan_verified": p.pan_verified,
            "pan_last4": p.pan_last4,
            "bank_verified": p.bank_verified,
            "bank_account_last4": p.bank_account_last4,
            "digilocker_reference": p.digilocker_reference or "",
            "aadhaar_verified_at": (p.aadhaar_verified_at.isoformat()
                                    if p.aadhaar_verified_at else None),
            "aadhaar_verification_method": p.aadhaar_verification_method or "",
            "bank_ifsc": p.bank_ifsc,
            "bank_holder_name": p.bank_holder_name,
        },
        "created_at": p.created_at.isoformat(),
    }


def _booking_json(b):
    return {
        "id": b.id,
        "ref": b.ref_code,
        "status": b.status,
        "customer_name": b.customer_name,
        "customer_phone": b.customer_phone,
        "worker": b.provider.display_name if b.provider else "",
        "worker_id": b.provider_id,
        "service": b.service.name if b.service else "",
        "service_id": b.service_id,
        "category": (b.service.category.name
                     if b.service and b.service.category_id else ""),
        "locality": b.locality.name if b.locality else "",
        "locality_id": b.locality_id,
        "area_detail": b.area_detail,
        "preferred_date": b.preferred_date.isoformat() if b.preferred_date else "",
        "preferred_time": b.preferred_time,
        "final_amount": str(b.final_amount) if b.final_amount is not None else None,
        "payment_method": b.payment_method,
        "payment_status": b.payment_status,
        "quoted_amount": str(b.quoted_amount) if b.quoted_amount is not None else None,
        "cancel_reason": b.cancel_reason,
        "cancelled_at": b.cancelled_at.isoformat() if b.cancelled_at else None,
        "cancelled_by": b.cancelled_by,
        "refund_due": b.payment_status == "refund_due",
        "commission_amount": str(b.commission_amount) if b.commission_amount is not None else None,
        "worker_earning": str(b.worker_earning) if b.worker_earning is not None else None,
        "created_at": b.created_at.isoformat(),
    }


def _customer_json(c):
    complaints = getattr(c, "complaints_count_ann", None)
    if complaints is None:
        complaints = Complaint.objects.filter(
            customer_phone__endswith=c.phone[-10:]).count()
    return {
        "id": c.id,
        "name": c.user.get_full_name() or c.user.first_name or c.user.username,
        "phone": c.phone,
        "bookings": getattr(c, "n_bookings", 0),
        "is_blocked": c.is_blocked,
        "block_reason": c.block_reason,
        "complaints_count": complaints,
        "repeat_offender": complaints >= 3,
        "created_at": c.created_at.isoformat(),
    }


# ---------------------------------------------------------------- dashboard
@require_GET
def admin_dashboard(request):
    user, err = require_perm(request, "dashboard")
    if err:
        return err
    providers = ProviderProfile.objects.all()
    bookings = Booking.objects.all()
    by_status = dict(bookings.values("status")
                     .annotate(n=Count("id")).values_list("status", "n"))
    dues = (WalletEntry.objects.values("provider_id")
            .annotate(balance=Sum("amount")).filter(balance__lt=0))
    completed = bookings.filter(status="completed")
    agg = completed.aggregate(commission=Sum("commission_amount"),
                              amount=Sum("final_amount"),
                              worker=Sum("worker_earning"))
    refunds = PaymentTransaction.objects.filter(purpose="refund")
    pending_verification = providers.filter(
        Q(is_approved=False) | Q(aadhaar_verified=False)
        | Q(pan_verified=False) | Q(bank_verified=False)).count()
    return JsonResponse({
        "username": user.username,
        "role": role_of(user),
        "workers_total": providers.count(),
        "workers_pending": providers.filter(is_approved=False).count(),
        "workers_approved": providers.filter(is_approved=True).count(),
        "workers_online": providers.filter(
            is_approved=True, is_available=True, is_suspended=False).count(),
        "workers_suspended": providers.filter(is_suspended=True).count(),
        "workers_demo": providers.filter(is_demo=True).count(),
        "pending_verifications": pending_verification,
        "kyc_incomplete": providers.filter(is_approved=True).filter(
            Q(aadhaar_verified=False) | Q(pan_verified=False)
            | Q(bank_verified=False)).count(),
        "customers_total": CustomerProfile.objects.count(),
        "customers_blocked": CustomerProfile.objects.filter(is_blocked=True).count(),
        "bookings_total": bookings.count(),
        "bookings_today": bookings.filter(
            created_at__date=timezone.localdate()).count(),
        "bookings_by_status": by_status,
        "open_complaints": Complaint.objects.exclude(
            status=Complaint.STATUS_RESOLVED).count(),
        "earnings": {
            "commission_total": str(agg["commission"] or 0),
            "completed_amount": f"{agg['amount'] or 0:.2f}",
            "worker_earnings_total": str(agg["worker"] or 0),
            "payouts_paid_total": str(PayoutRequest.objects.filter(
                status="paid").aggregate(t=Sum("amount"))["t"] or 0),
            "refunds_total": str(refunds.aggregate(t=Sum("amount"))["t"] or 0),
            "refunds_count": refunds.count(),
            "failed_payments": PaymentTransaction.objects.filter(
                status="failed").count(),
        },
        "commission_total": str(agg["commission"] or 0),
        "dues_total": str(sum((-d["balance"] for d in dues), Decimal("0"))),
        "dues_workers": dues.count(),
        "payouts_pending": PayoutRequest.objects.filter(status="requested").count(),
        "support_open": AICallNote.objects.exclude(
            status=AICallNote.STATUS_RESOLVED).count(),
        "support_overdue": sum(1 for n in AICallNote.objects.exclude(
            status=AICallNote.STATUS_RESOLVED) if n.is_overdue),
        "categories_active": ServiceCategory.objects.filter(active=True).count(),
        "recent_bookings": ([_booking_json(b) for b in bookings.select_related(
            "provider", "service__category", "locality")[:10]]
            if has_perm(user, "bookings") else []),
        "pending_workers": ([_worker_json(p) for p in providers.filter(
            is_approved=False).select_related("user").prefetch_related(
            "areas", "offered_services__service__category")
            .annotate(complaints_count_ann=Count("complaints", distinct=True))
            .order_by("-created_at")[:10]]
            if has_perm(user, "workers") else []),
    })


# ---------------------------------------------------------------- workers
@require_GET
def admin_workers(request):
    _, err = require_perm(request, "workers")
    if err:
        return err
    tab = request.GET.get("tab", "pending")
    q = request.GET.get("q", "").strip()
    qs = (ProviderProfile.objects.select_related("user")
          .prefetch_related("areas", "offered_services__service__category")
          .annotate(complaints_count_ann=Count("complaints", distinct=True))
          .order_by("-created_at"))
    if tab == "pending":
        qs = qs.filter(is_approved=False)
    elif tab == "approved":
        qs = qs.filter(is_approved=True, is_suspended=False)
    elif tab == "suspended":
        qs = qs.filter(is_suspended=True)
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


_DOC_FIELDS = {
    "phone": ("phone_verified", "phone_verified_at", None, None),
    "aadhaar": ("aadhaar_verified", "aadhaar_verified_at",
                "digilocker_reference", "aadhaar_rejection_reason"),
    "pan": ("pan_verified", "pan_verified_at", "pan_reference",
            "pan_rejection_reason"),
    "bank": ("bank_verified", "bank_verified_at", "bank_reference",
             "bank_rejection_reason"),
}


@csrf_exempt
@require_POST
def admin_worker_action(request, pk):
    user, err = require_perm(request, "workers")
    if err:
        return err
    profile = ProviderProfile.objects.select_related("user").filter(pk=pk).first()
    if profile is None:
        return JsonResponse({"error": "worker not found"}, status=404)
    data = _body(request)
    action = str(data.get("action", ""))
    reason = str(data.get("reason", "")).strip()[:255]
    now = timezone.now()

    if action.startswith("verify_") and action[7:] in _DOC_FIELDS:
        doc = action[7:]
        verified_f, at_f, ref_f, reason_f = _DOC_FIELDS[doc]
        setattr(profile, verified_f, True)
        setattr(profile, at_f, now)
        reference = str(data.get("reference", "")).strip()[:120]
        if ref_f:
            current = (getattr(profile, ref_f) or "").strip()
            setattr(profile, ref_f, reference or
                    (current if current and current != "requested"
                     else f"ADM-{now:%Y%m%d}-{profile.id}-{doc.upper()}"))
        if reason_f:
            setattr(profile, reason_f, "")
        if doc == "aadhaar":
            profile.aadhaar_verification_method = "manual"
        profile.save()
        audit(user, f"worker_verify_{doc}", "worker", profile.id,
              profile.display_name)
    elif action.startswith("reject_") and action[7:] in _DOC_FIELDS \
            and action[7:] != "phone":
        doc = action[7:]
        if not reason:
            return JsonResponse(
                {"error": "rejection reason is required"}, status=400)
        verified_f, at_f, ref_f, reason_f = _DOC_FIELDS[doc]
        setattr(profile, verified_f, False)
        setattr(profile, at_f, None)
        setattr(profile, reason_f, reason)
        profile.save()
        audit(user, f"worker_reject_{doc}", "worker", profile.id,
              f"{profile.display_name}: {reason}")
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
        if profile.is_suspended:
            return JsonResponse(
                {"error": "Worker is suspended. Reactivate first."}, status=400)
        profile.is_approved = True
        profile.rejection_reason = ""
        profile.save()
        audit(user, "worker_approve", "worker", profile.id, profile.display_name)
        notify_worker(profile, "✅ You are approved on NammaWork",
                      "You can now go online and accept jobs.")
    elif action == "reject":
        profile.is_approved = False
        profile.rejection_reason = reason
        profile.save()
        audit(user, "worker_reject", "worker", profile.id,
              f"{profile.display_name}: {reason}")
    elif action == "suspend":
        profile.is_suspended = True
        profile.suspension_reason = reason
        profile.is_available = False
        profile.save()
        audit(user, "worker_suspend", "worker", profile.id,
              f"{profile.display_name}: {reason}")
        notify_worker(profile, "⛔ Your NammaWork account is suspended",
                      reason or "Contact NammaWork support.")
    elif action == "reactivate":
        profile.is_suspended = False
        profile.suspension_reason = ""
        profile.save()
        audit(user, "worker_reactivate", "worker", profile.id,
              profile.display_name)
        notify_worker(profile, "✅ Your NammaWork account is active again",
                      "You can go online and accept jobs.")
    elif action == "waive_dues":
        # Owner/finance only: clear test/wrong dues to exactly \u20b90.
        if role_of(user) not in ("owner", "finance"):
            return JsonResponse({"error": "Only owner/finance can waive dues"}, status=403)
        from django.db import transaction as _tx
        with _tx.atomic():
            list(WalletEntry.objects.select_for_update().filter(provider=profile)[:1])
            balance = wallet_balance(profile)
            if balance < 0:
                WalletEntry.objects.create(
                    provider=profile, booking=None,
                    entry_type=f"dues_waived:{int(now.timestamp())}",
                    amount=-balance,
                    note=f"Dues waived by admin {user.username}" + (f": {reason}" if reason else ""))
                audit(user, "worker_waive_dues", "worker", profile.id,
                      f"{profile.display_name}: waived {-balance}, balance 0")
    elif action == "feature":
        profile.is_featured = True
        profile.save()
        audit(user, "worker_feature", "worker", profile.id, profile.display_name)
    elif action == "unfeature":
        profile.is_featured = False
        profile.save()
        audit(user, "worker_unfeature", "worker", profile.id, profile.display_name)
    else:
        return JsonResponse({"error": "unknown action"}, status=400)
    return JsonResponse({"ok": True, "worker": _worker_json(profile)})


# ---------------------------------------------------------------- bookings
@require_GET
def admin_bookings(request):
    _, err = require_perm(request, "bookings")
    if err:
        return err
    status = request.GET.get("status", "").strip()
    q = request.GET.get("q", "").strip()
    qs = (Booking.objects.select_related("provider", "service__category",
                                         "locality")
          .order_by("-created_at"))
    if status:
        qs = qs.filter(status=status)
    if q:
        qs = qs.filter(Q(ref_code__icontains=q) | Q(customer_name__icontains=q)
                       | Q(customer_phone__icontains=q)
                       | Q(provider__display_name__icontains=q))
    assignable = (ProviderProfile.objects.filter(
        is_approved=True, is_suspended=False)
        .order_by("display_name")[:200])
    return JsonResponse({
        "results": [_booking_json(b) for b in qs[:100]],
        "assignable_workers": [{"id": p.id, "name": p.display_name,
                                "online": p.is_available} for p in assignable],
    })


@csrf_exempt
@require_POST
def admin_booking_action(request, ref):
    user, err = require_perm(request, "bookings")
    if err:
        return err
    booking = (Booking.objects.select_related("provider", "service", "locality")
               .filter(ref_code=ref).first())
    if booking is None:
        return JsonResponse({"error": "booking not found"}, status=404)
    data = _body(request)
    action = str(data.get("action", ""))

    if action == "status":
        new_status = str(data.get("status", "")).strip()
        if new_status not in dict(Booking.STATUS_CHOICES):
            return JsonResponse({"error": "invalid status"}, status=400)
        if new_status == Booking.STATUS_CANCELLED:
            return JsonResponse(
                {"error": "Use Cancel order button (reason + refund check)"},
                status=400)
        old = booking.status
        booking.status = new_status
        booking.save(update_fields=["status", "updated_at"])
        audit(user, "booking_status", "booking", booking.ref_code,
              f"{old} -> {new_status}")
        notify_customer(booking.customer_phone,
                        f"Booking {booking.ref_code}: {new_status.replace('_', ' ')}",
                        "", booking.ref_code)
        if booking.provider_id:
            notify_worker(booking.provider,
                          f"Booking {booking.ref_code} is now "
                          f"{new_status.replace('_', ' ')}", "", booking.ref_code)
    elif action == "reassign":
        new_worker = ProviderProfile.objects.filter(
            pk=data.get("provider_id"), is_approved=True,
            is_suspended=False).first()
        if new_worker is None:
            return JsonResponse(
                {"error": "choose an approved, not suspended worker"},
                status=400)
        old_worker = booking.provider
        booking.provider = new_worker
        booking.save(update_fields=["provider", "updated_at"])
        audit(user, "booking_reassign", "booking", booking.ref_code,
              f"{old_worker.display_name if old_worker else '-'} -> "
              f"{new_worker.display_name}")
        notify_customer(booking.customer_phone,
                        f"New professional for {booking.ref_code}",
                        new_worker.display_name, booking.ref_code)
        notify_worker(new_worker, f"🆕 Job assigned: {booking.ref_code}",
                      booking.service.name if booking.service else "",
                      booking.ref_code)
        if old_worker and old_worker.id != new_worker.id:
            notify_worker(old_worker,
                          f"Booking {booking.ref_code} moved to another worker",
                          "", booking.ref_code)

    elif action == "cancel":
        # Customer care: worker calls, customer wants to cancel.
        # Owner/support only (finance/verifier have no bookings perm anyway).
        if role_of(user) not in ("owner", "support"):
            return JsonResponse(
                {"error": "Only owner/support can cancel an order"},
                status=403)
        reason = (str(data.get("reason", "")).strip()[:255]
                  or "Customer requested cancellation via customer care")
        from django.db import transaction as _tx
        refund_due = False
        with _tx.atomic():
            booking = (Booking.objects.select_for_update()
                       .select_related("provider", "service")
                       .get(pk=booking.pk))
            if booking.status == Booking.STATUS_CANCELLED:
                pass  # idempotent: double tap / already cancelled
            elif booking.status in (Booking.STATUS_COMPLETED,
                                    Booking.STATUS_REJECTED):
                return JsonResponse(
                    {"error": f"Cannot cancel a {booking.status} booking"},
                    status=400)
            else:
                old = booking.status
                paid_txn = (booking.payment_transactions
                            .filter(status="paid", purpose="online_job")
                            .order_by("-created_at").first())
                was_paid = booking.payment_status == "paid" or paid_txn
                booking.status = Booking.STATUS_CANCELLED
                booking.cancel_reason = reason
                booking.cancelled_at = timezone.now()
                booking.cancelled_by = user.username
                booking.start_code = ""   # reached-code no longer valid
                booking.offered_at = None  # frees worker job lock/offer
                if was_paid:
                    refund_due = True
                    booking.payment_status = "refund_due"
                    amount = (paid_txn.amount if paid_txn else
                              (booking.final_amount or booking.quoted_amount
                               or Decimal("0")))
                    PaymentTransaction.objects.get_or_create(
                        order_id=f"REFUND-{booking.ref_code}",
                        defaults={
                            "purpose": "refund", "booking": booking,
                            "provider": booking.provider, "amount": amount,
                            "status": "created",
                            "gateway": paid_txn.gateway if paid_txn else "cash",
                            "is_test": paid_txn.is_test if paid_txn else False,
                            "note": f"Refund due - admin cancel: {reason}"[:200],
                        })
                booking.save()
                # No dues/earning for a cancelled job: reverse net wallet
                # entries tied to this booking exactly once.
                if booking.provider_id:
                    net = (WalletEntry.objects.filter(
                        booking=booking).aggregate(t=Sum("amount"))["t"]
                        or Decimal("0"))
                    if net != 0 and not WalletEntry.objects.filter(
                            booking=booking,
                            entry_type="cancel_reversal").exists():
                        WalletEntry.objects.create(
                            provider=booking.provider, booking=booking,
                            entry_type="cancel_reversal", amount=-net,
                            note=f"Cancelled {booking.ref_code}: {reason}"[:200])
                audit(user, "booking_cancel", "booking", booking.ref_code,
                      f"{old} -> cancelled by {user.username}: {reason}"
                      + ("; REFUND DUE" if refund_due else ""))
                notify_customer(
                    booking.customer_phone,
                    f"❌ Booking {booking.ref_code} cancelled",
                    reason + (" Refund will be processed." if refund_due else ""),
                    booking.ref_code)
                if booking.provider_id:
                    notify_worker(
                        booking.provider,
                        f"❌ Job cancelled: {booking.ref_code}",
                        "Customer cancelled via customer care. "
                        "You are free for new jobs. No dues for this job.",
                        booking.ref_code)
        return JsonResponse({"ok": True, "booking": _booking_json(booking),
                             "refund_due": refund_due
                             or booking.payment_status == "refund_due"})
    else:
        return JsonResponse({"error": "unknown action"}, status=400)
    return JsonResponse({"ok": True, "booking": _booking_json(booking)})


# ---------------------------------------------------------------- customers
@require_GET
def admin_customers(request):
    _, err = require_perm(request, "customers")
    if err:
        return err
    q = request.GET.get("q", "").strip()
    qs = (CustomerProfile.objects.select_related("user")
          .annotate(n_bookings=Count("user__customer_bookings", distinct=True))
          .order_by("-created_at"))
    if q:
        qs = qs.filter(Q(phone__icontains=q)
                       | Q(user__first_name__icontains=q)
                       | Q(user__username__icontains=q))
    return JsonResponse({"results": [_customer_json(c) for c in qs[:100]]})


@require_GET
def admin_customer_detail(request, pk):
    _, err = require_perm(request, "customers")
    if err:
        return err
    c = (CustomerProfile.objects.select_related("user")
         .annotate(n_bookings=Count("user__customer_bookings", distinct=True))
         .filter(pk=pk).first())
    if c is None:
        return JsonResponse({"error": "customer not found"}, status=404)
    bookings = (Booking.objects.filter(
        Q(customer=c.user) | Q(customer_phone__endswith=c.phone[-10:]))
        .select_related("provider", "service__category", "locality")
        .order_by("-created_at")[:100])
    complaints = Complaint.objects.filter(
        customer_phone__endswith=c.phone[-10:]).order_by("-created_at")[:50]
    return JsonResponse({
        "customer": _customer_json(c),
        "bookings": [_booking_json(b) for b in bookings],
        "complaints": [_complaint_json(x) for x in complaints],
    })


@csrf_exempt
@require_POST
def admin_customer_action(request, pk):
    user, err = require_perm(request, "customers")
    if err:
        return err
    c = CustomerProfile.objects.select_related("user").filter(pk=pk).first()
    if c is None:
        return JsonResponse({"error": "customer not found"}, status=404)
    data = _body(request)
    action = str(data.get("action", ""))
    reason = str(data.get("reason", "")).strip()[:255]
    if action == "block":
        c.is_blocked = True
        c.block_reason = reason
        c.save(update_fields=["is_blocked", "block_reason"])
        audit(user, "customer_block", "customer", c.id,
              f"{c.phone}: {reason}")
    elif action == "unblock":
        c.is_blocked = False
        c.block_reason = ""
        c.save(update_fields=["is_blocked", "block_reason"])
        audit(user, "customer_unblock", "customer", c.id, c.phone)
    else:
        return JsonResponse({"error": "unknown action"}, status=400)
    return JsonResponse({"ok": True, "customer": _customer_json(c)})


# ---------------------------------------------------------------- support
@require_GET
def admin_support(request):
    _, err = require_perm(request, "support")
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
    user, err = require_perm(request, "support")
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
    audit(user, f"support_{action}", "support", note.ref_code)
    return JsonResponse({"ok": True, "status": note.status})


# ---------------------------------------------------------------- catalog
def _category_json(c):
    return {"id": c.id, "name": c.name, "slug": c.slug, "icon": c.icon,
            "tagline": c.tagline, "description": c.description,
            "active": c.active, "sort_order": c.sort_order,
            "services": getattr(c, "n_services", c.services.count())}


def _service_admin_json(s):
    return {"id": s.id, "name": s.name, "slug": s.slug,
            "category_id": s.category_id,
            "category": s.category.name if s.category_id else "",
            "base_price": f"{s.base_price:.2f}" if s.base_price is not None else None,
            "duration": s.duration, "active": s.active,
            "short_description": s.short_description}


def _locality_json(loc):
    return {"id": loc.id, "name": loc.name, "slug": loc.slug,
            "city": loc.city, "active": loc.active}


@require_GET
def admin_catalog(request):
    _, err = require_perm(request, "catalog")
    if err:
        return err
    cats = (ServiceCategory.objects.all()
            .annotate(n_services=Count("services", distinct=True))
            .order_by("sort_order", "name"))
    services = (Service.objects.select_related("category")
                .order_by("category__sort_order", "category__name",
                          "sort_order", "name")[:300])
    localities = Locality.objects.all().order_by("city", "name")[:300]
    return JsonResponse({
        "categories": [_category_json(c) for c in cats],
        "services": [_service_admin_json(s) for s in services],
        "localities": [_locality_json(loc) for loc in localities],
    })


def _apply_fields(obj, data, fields):
    for f in fields:
        if f in data:
            setattr(obj, f, data[f])


@csrf_exempt
@require_POST
def admin_category_save(request, pk=None):
    user, err = require_perm(request, "catalog")
    if err:
        return err
    data = _body(request)
    cat = ServiceCategory.objects.filter(pk=pk).first() if pk else ServiceCategory()
    if pk and cat is None:
        return JsonResponse({"error": "category not found"}, status=404)
    _apply_fields(cat, data, ["name", "icon", "tagline", "description",
                              "active", "sort_order"])
    cat.name = str(cat.name or "").strip()[:100]
    if not cat.name:
        return JsonResponse({"error": "category name required"}, status=400)
    cat.icon = str(cat.icon or "🔧")[:8]
    cat.save()
    audit(user, "category_edit" if pk else "category_create",
          "category", cat.id, cat.name)
    return JsonResponse({"ok": True, "category": _category_json(cat)})


@csrf_exempt
@require_POST
def admin_category_toggle(request, pk):
    user, err = require_perm(request, "catalog")
    if err:
        return err
    cat = ServiceCategory.objects.filter(pk=pk).first()
    if cat is None:
        return JsonResponse({"error": "category not found"}, status=404)
    cat.active = not cat.active
    cat.save(update_fields=["active"])
    audit(user, "category_toggle", "category", cat.id,
          f"{cat.name} active={cat.active}")
    return JsonResponse({"ok": True, "id": cat.id, "active": cat.active})


@csrf_exempt
@require_POST
def admin_service_save(request, pk=None):
    user, err = require_perm(request, "catalog")
    if err:
        return err
    data = _body(request)
    svc = (Service.objects.select_related("category").filter(pk=pk).first()
           if pk else Service())
    if pk and svc is None:
        return JsonResponse({"error": "service not found"}, status=404)
    if "category_id" in data:
        cat = ServiceCategory.objects.filter(pk=data["category_id"]).first()
        if cat is None:
            return JsonResponse({"error": "category not found"}, status=400)
        svc.category = cat
    _apply_fields(svc, data, ["name", "duration", "active",
                              "short_description", "sort_order"])
    if "base_price" in data:
        if data["base_price"] in (None, ""):
            svc.base_price = None
        else:
            try:
                svc.base_price = Decimal(str(data["base_price"]))
            except InvalidOperation:
                return JsonResponse({"error": "valid rate required"}, status=400)
            if svc.base_price < 0:
                return JsonResponse({"error": "rate cannot be negative"},
                                    status=400)
    svc.name = str(svc.name or "").strip()[:120]
    if not svc.name or not svc.category_id:
        return JsonResponse({"error": "service name and category required"},
                            status=400)
    svc.save()
    audit(user, "service_edit" if pk else "service_create",
          "service", svc.id, f"{svc.name} rate={svc.base_price}")
    return JsonResponse({"ok": True, "service": _service_admin_json(svc)})


@csrf_exempt
@require_POST
def admin_locality_save(request, pk=None):
    user, err = require_perm(request, "catalog")
    if err:
        return err
    data = _body(request)
    loc = Locality.objects.filter(pk=pk).first() if pk else Locality()
    if pk and loc is None:
        return JsonResponse({"error": "area not found"}, status=404)
    _apply_fields(loc, data, ["name", "city", "active"])
    loc.name = str(loc.name or "").strip()[:100]
    loc.city = str(loc.city or "Bengaluru").strip()[:100]
    if not loc.name:
        return JsonResponse({"error": "area name required"}, status=400)
    if Locality.objects.filter(name=loc.name).exclude(pk=loc.pk).exists():
        return JsonResponse({"error": "area already exists"}, status=400)
    loc.save()
    audit(user, "locality_edit" if pk else "locality_create",
          "locality", loc.id, f"{loc.name}, {loc.city}")
    return JsonResponse({"ok": True, "locality": _locality_json(loc)})


# ---------------------------------------------------------------- settings
@csrf_exempt
def admin_settings(request):
    """GET: commission + categories. POST: update commission/support phone.

    Reading is allowed for owner only too (settings tab is owner area;
    2FA section in the UI uses its own endpoints for any staff)."""
    user, err = require_perm(request, "settings")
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
        if "upi_id" in data:
            upi = str(data["upi_id"]).strip()[:80]
            if upi and "@" not in upi:
                return JsonResponse({"error": "UPI ID must look like name@bank"},
                                    status=400)
            cfg.upi_id = upi
        if "upi_payee_name" in data:
            cfg.upi_payee_name = str(data["upi_payee_name"]).strip()[:80] or "NammaWork"
        cfg.save()
        audit(user, "settings_save", "settings", cfg.pk,
              f"commission={cfg.commission_percent}%")
    cats = (ServiceCategory.objects.all()
            .annotate(n_services=Count("services", distinct=True))
            .order_by("sort_order", "name"))
    return JsonResponse({
        "commission_percent": f"{cfg.commission_percent:.2f}",
        "support_phone": cfg.support_phone,
        "upi_id": cfg.upi_id, "upi_payee_name": cfg.upi_payee_name,
        "upi_configured": bool(cfg.upi_id),
        "categories": [_category_json(c) for c in cats],
    })


# ---------------------------------------------------------------- complaints
def _complaint_json(x):
    phone_count = 0
    provider_count = 0
    if x.customer_phone:
        phone_count = Complaint.objects.filter(
            customer_phone__endswith=x.customer_phone[-10:]).count()
    if x.provider_id:
        provider_count = Complaint.objects.filter(provider_id=x.provider_id).count()
    return {
        "id": x.id, "status": x.status, "category": x.category,
        "message": x.message, "customer_name": x.customer_name,
        "customer_phone": x.customer_phone,
        "booking_ref": x.booking.ref_code if x.booking_id else "",
        "worker": x.provider.display_name if x.provider_id else "",
        "worker_id": x.provider_id,
        "assigned_to": x.assigned_to.username if x.assigned_to_id else None,
        "resolution": x.resolution,
        "customer_complaints": phone_count,
        "worker_complaints": provider_count,
        "repeat_offender": phone_count >= 3 or provider_count >= 3,
        "created_at": x.created_at.isoformat(),
    }


@csrf_exempt
def admin_complaints(request):
    user, err = require_perm(request, "complaints")
    if err:
        return err
    if request.method == "POST":
        data = _body(request)
        message = str(data.get("message", "")).strip()
        if not message:
            return JsonResponse({"error": "complaint message required"},
                                status=400)
        booking = None
        if data.get("booking_ref"):
            booking = Booking.objects.filter(
                ref_code=str(data["booking_ref"]).strip()).first()
        provider = None
        if data.get("provider_id"):
            provider = ProviderProfile.objects.filter(
                pk=data["provider_id"]).first()
        elif booking is not None:
            provider = booking.provider
        x = Complaint.objects.create(
            booking=booking, provider=provider,
            customer_name=str(data.get("customer_name", ""))[:120],
            customer_phone=str(data.get("customer_phone", ""))[:20],
            category=str(data.get("category", ""))[:60],
            message=message[:2000])
        audit(user, "complaint_create", "complaint", x.id, x.category)
        return JsonResponse({"ok": True, "complaint": _complaint_json(x)},
                            status=201)
    status = request.GET.get("status", "").strip()
    qs = (Complaint.objects.select_related("booking", "provider", "assigned_to")
          .order_by("-created_at"))
    if status:
        qs = qs.filter(status=status)
    return JsonResponse({"results": [_complaint_json(x) for x in qs[:100]]})


@csrf_exempt
@require_POST
def admin_complaint_action(request, pk):
    user, err = require_perm(request, "complaints")
    if err:
        return err
    x = Complaint.objects.filter(pk=pk).first()
    if x is None:
        return JsonResponse({"error": "complaint not found"}, status=404)
    data = _body(request)
    status = str(data.get("status", "")).strip()
    if status:
        if status not in dict(Complaint.STATUS_CHOICES):
            return JsonResponse({"error": "invalid status"}, status=400)
        x.status = status
    if "resolution" in data:
        x.resolution = str(data["resolution"])[:2000]
    if data.get("assign_to_me"):
        x.assigned_to = user
        if x.status == Complaint.STATUS_OPEN:
            x.status = Complaint.STATUS_IN_PROGRESS
    x.save()
    audit(user, "complaint_status", "complaint", x.id, x.status)
    return JsonResponse({"ok": True, "complaint": _complaint_json(x)})


@require_GET
def admin_reviews(request):
    _, err = require_perm(request, "complaints")
    if err:
        return err
    qs = (Review.objects.select_related("provider", "booking")
          .order_by("-created_at")[:100])
    return JsonResponse({"results": [{
        "id": r.id, "rating": r.rating, "comment": r.comment,
        "customer_name": r.customer_name,
        "worker": r.provider.display_name if r.provider_id else "",
        "booking_ref": r.booking.ref_code if r.booking_id else "",
        "is_demo": r.is_demo, "created_at": r.created_at.isoformat(),
    } for r in qs]})


@csrf_exempt
@require_POST
def admin_review_delete(request, pk):
    user, err = require_perm(request, "complaints")
    if err:
        return err
    r = Review.objects.select_related("provider").filter(pk=pk).first()
    if r is None:
        return JsonResponse({"error": "review not found"}, status=404)
    provider = r.provider
    detail = f"{r.rating} star by {r.customer_name} for {provider.display_name}"
    r.delete()
    provider.refresh_rating()
    audit(user, "review_delete", "review", pk, detail)
    return JsonResponse({"ok": True})


# ---------------------------------------------------------------- notify
@require_GET
def admin_notify_log(request):
    _, err = require_perm(request, "notifications")
    if err:
        return err
    logs = NotificationLog.objects.select_related("sent_by")[:50]
    workers = (ProviderProfile.objects.filter(is_approved=True,
                                              is_suspended=False)
               .order_by("display_name")[:200])
    return JsonResponse({
        "results": [{
            "id": log.id, "channel": log.channel, "audience": log.audience,
            "target": log.target, "title": log.title, "body": log.body,
            "status": log.status, "detail": log.detail,
            "sent_by": log.sent_by.username if log.sent_by_id else None,
            "created_at": log.created_at.isoformat(),
        } for log in logs],
        "workers": [{"id": p.id, "name": p.display_name} for p in workers],
        "channel_note": "App messages are sent in the app. SMS/WhatsApp "
                        "provider is not configured yet (DLT pending), so "
                        "those are recorded as NOT sent.",
    })


@csrf_exempt
@require_POST
def admin_notify_send(request):
    user, err = require_perm(request, "notifications")
    if err:
        return err
    data = _body(request)
    channel = str(data.get("channel", "app")).strip()
    audience = str(data.get("audience", "")).strip()
    title = str(data.get("title", "")).strip()[:160]
    body = str(data.get("body", "")).strip()[:500]
    if channel not in ("app", "sms", "whatsapp"):
        return JsonResponse({"error": "invalid channel"}, status=400)
    if audience not in ("worker", "customer", "all_workers", "all_customers"):
        return JsonResponse({"error": "invalid audience"}, status=400)
    if not title:
        return JsonResponse({"error": "title required"}, status=400)

    target = ""
    recipients = []  # ("worker", profile) / ("customer", phone)
    if audience == "worker":
        profile = ProviderProfile.objects.filter(
            pk=data.get("provider_id")).first()
        if profile is None:
            return JsonResponse({"error": "choose a worker"}, status=400)
        target = f"{profile.display_name} (#{profile.id})"
        recipients = [("worker", profile)]
    elif audience == "customer":
        phone = "".join(ch for ch in str(data.get("phone", "")) if ch.isdigit())
        if len(phone) < 10:
            return JsonResponse({"error": "enter customer mobile number"},
                                status=400)
        target = phone
        recipients = [("customer", phone)]
    elif audience == "all_workers":
        recipients = [("worker", p) for p in ProviderProfile.objects.filter(
            is_approved=True, is_suspended=False)[:1000]]
        target = f"{len(recipients)} approved workers"
    else:
        recipients = [("customer", c.phone) for c in
                      CustomerProfile.objects.filter(is_blocked=False)[:1000]]
        target = f"{len(recipients)} customers"

    if channel == "app":
        Notification.objects.bulk_create([
            Notification(audience=kind,
                         provider=obj if kind == "worker" else None,
                         phone=obj if kind == "customer" else "",
                         title=title, body=body[:300])
            for kind, obj in recipients])
        status = "sent_app"
        detail = f"{len(recipients)} app notification(s) created"
        message = f"✅ Sent in app to {len(recipients)} person(s)."
    else:
        status = "not_configured"
        detail = (f"{channel.upper()} provider not configured (DLT pending). "
                  "Message was NOT sent.")
        message = (f"⚠️ NOT sent. {channel.upper()} provider is not "
                   "configured yet. Recorded in log only.")
    log = NotificationLog.objects.create(
        channel=channel, audience=audience, target=target[:120],
        title=title, body=body, status=status, detail=detail, sent_by=user)
    audit(user, "notification_send", "notification", log.id,
          f"{channel}/{audience} {status}: {title}")
    return JsonResponse({"ok": True, "status": status, "message": message,
                         "recipients": len(recipients), "log_id": log.id})


# ---------------------------------------------------------------- reports
def _report_qs(request):
    qs = (Booking.objects.select_related("provider", "service__category",
                                         "locality")
          .order_by("-created_at"))
    date_from = request.GET.get("from", "").strip()
    date_to = request.GET.get("to", "").strip()
    for value, lookup in ((date_from, "created_at__date__gte"),
                          (date_to, "created_at__date__lte")):
        if value:
            try:
                parsed = datetime.strptime(value, "%Y-%m-%d").date()
            except ValueError:
                return None, JsonResponse(
                    {"error": "date must be YYYY-MM-DD"}, status=400)
            qs = qs.filter(**{lookup: parsed})
    locality = request.GET.get("locality", "").strip()
    if locality:
        qs = (qs.filter(locality_id=locality) if locality.isdigit()
              else qs.filter(locality__slug=locality))
    service = request.GET.get("service", "").strip()
    if service:
        qs = (qs.filter(service_id=service) if service.isdigit()
              else qs.filter(service__slug=service))
    category = request.GET.get("category", "").strip()
    if category:
        qs = (qs.filter(service__category_id=category) if category.isdigit()
              else qs.filter(service__category__slug=category))
    status = request.GET.get("status", "").strip()
    if status:
        qs = qs.filter(status=status)
    return qs, None


@require_GET
def admin_reports(request):
    _, err = require_perm(request, "reports")
    if err:
        return err
    qs, err = _report_qs(request)
    if err:
        return err
    by_status = dict(qs.values("status").annotate(n=Count("id"))
                     .values_list("status", "n"))
    agg = qs.filter(status="completed").aggregate(
        amount=Sum("final_amount"), commission=Sum("commission_amount"),
        worker=Sum("worker_earning"))
    return JsonResponse({
        "summary": {
            "bookings": qs.count(),
            "by_status": by_status,
            "completed_amount": f"{agg['amount'] or 0:.2f}",
            "commission": f"{agg['commission'] or 0:.2f}",
            "worker_earnings": f"{agg['worker'] or 0:.2f}",
        },
        "results": [_booking_json(b) for b in qs[:500]],
        "localities": [_locality_json(loc) for loc in
                       Locality.objects.all().order_by("city", "name")[:300]],
        "services": [_service_admin_json(s) for s in
                     Service.objects.select_related("category")
                     .order_by("category__name", "name")[:300]],
        "categories": [_category_json(c) for c in
                       ServiceCategory.objects.all()
                       .order_by("sort_order", "name")],
    })


@require_GET
def admin_reports_csv(request):
    user, err = require_perm(request, "reports")
    if err:
        return err
    qs, err = _report_qs(request)
    if err:
        return err
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = 'attachment; filename="nammawork-report.csv"'
    w = csv.writer(resp)
    w.writerow(["booking_ref", "date", "status", "customer", "customer_phone",
                "worker", "service", "category", "area", "amount",
                "payment_method", "payment_status", "commission",
                "worker_earning"])
    for b in qs[:5000]:
        w.writerow([b.ref_code, b.created_at.date().isoformat(), b.status,
                    b.customer_name, b.customer_phone,
                    b.provider.display_name if b.provider_id else "",
                    b.service.name if b.service_id else "",
                    b.service.category.name if b.service_id and b.service.category_id else "",
                    b.locality.name if b.locality_id else "",
                    b.final_amount or "", b.payment_method, b.payment_status,
                    b.commission_amount or "", b.worker_earning or ""])
    audit(user, "report_export_csv", "report", "", request.GET.urlencode())
    return resp


# ---------------------------------------------------------------- team
def _team_json(u):
    row = _two_factor_row(u)
    return {"id": u.id, "username": u.username, "email": u.email,
            "role": role_of(u), "is_active": u.is_active,
            "is_superuser": u.is_superuser,
            "two_factor_enabled": bool(row and row.enabled)}


@require_GET
def admin_team(request):
    _, err = require_perm(request, "team")
    if err:
        return err
    users = User.objects.filter(is_staff=True).order_by("username")
    return JsonResponse({"results": [_team_json(u) for u in users],
                         "roles": [r[0] for r in AdminRole.ROLE_CHOICES]})


@csrf_exempt
@require_POST
def admin_team_create(request):
    user, err = require_perm(request, "team")
    if err:
        return err
    data = _body(request)
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    role = str(data.get("role", "support")).strip()
    email = str(data.get("email", "")).strip()
    if not username or len(password) < 8:
        return JsonResponse(
            {"error": "username and password (8+ characters) required"},
            status=400)
    try:
        validate_password(password)
    except ValidationError as e:
        return JsonResponse({"error": "; ".join(e.messages)}, status=400)
    if role not in dict(AdminRole.ROLE_CHOICES):
        return JsonResponse({"error": "invalid role"}, status=400)
    if User.objects.filter(username=username).exists():
        return JsonResponse({"error": "username already taken"}, status=400)
    member = User.objects.create_user(username=username, password=password,
                                      email=email, is_staff=True)
    AdminRole.objects.create(user=member, role=role)
    audit(user, "team_create", "team", member.id, f"{username} role={role}")
    return JsonResponse({"ok": True, "member": _team_json(member)}, status=201)


@csrf_exempt
@require_POST
def admin_team_action(request, pk):
    user, err = require_perm(request, "team")
    if err:
        return err
    member = User.objects.filter(pk=pk, is_staff=True).first()
    if member is None:
        return JsonResponse({"error": "team member not found"}, status=404)
    data = _body(request)
    action = str(data.get("action", ""))
    if action == "role":
        if member.is_superuser:
            return JsonResponse(
                {"error": "owner (superuser) role cannot be changed"},
                status=400)
        role = str(data.get("role", "")).strip()
        if role not in dict(AdminRole.ROLE_CHOICES):
            return JsonResponse({"error": "invalid role"}, status=400)
        AdminRole.objects.update_or_create(user=member, defaults={"role": role})
        audit(user, "team_role", "team", member.id,
              f"{member.username} role={role}")
    elif action in ("deactivate", "reactivate"):
        if member.is_superuser and action == "deactivate":
            return JsonResponse(
                {"error": "owner account cannot be deactivated here"},
                status=400)
        if member.id == user.id:
            return JsonResponse({"error": "you cannot deactivate yourself"},
                                status=400)
        member.is_active = action == "reactivate"
        member.save(update_fields=["is_active"])
        audit(user, f"team_{action}", "team", member.id, member.username)
    else:
        return JsonResponse({"error": "unknown action"}, status=400)
    return JsonResponse({"ok": True, "member": _team_json(member)})


# ---------------------------------------------------------------- audit log
@require_GET
def admin_audit_log(request):
    _, err = require_perm(request, "audit")
    if err:
        return err
    q = request.GET.get("q", "").strip()
    qs = AdminAuditLog.objects.all()
    if q:
        qs = qs.filter(Q(action__icontains=q) | Q(actor_name__icontains=q)
                       | Q(target_id__icontains=q) | Q(details__icontains=q))
    return JsonResponse({"results": [{
        "id": log.id, "actor": log.actor_name, "action": log.action,
        "target_type": log.target_type, "target_id": log.target_id,
        "details": log.details, "created_at": log.created_at.isoformat(),
    } for log in qs[:200]]})
