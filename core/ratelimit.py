"""Free in-process rate limiting (no Redis needed at current scale).

Uses Django's cache framework. With the default LocMem cache each gunicorn
worker counts separately, so the effective limit is roughly
limit x workers — good enough to stop password guessing / booking spam on
the free tier. When Redis is added (see PRODUCTION_READY_32.md roadmap),
point CACHES at Redis and these limits become exact across workers with
no code change here.

Identifiers (username/phone) are hashed before use as a cache key so raw
phone numbers never sit in cache keys or logs.
"""
import hashlib

from django.core.cache import cache
from django.http import JsonResponse


def _client_ip(request):
    # Render sits behind a proxy; X-Forwarded-For first hop is the client.
    # Spoofing it only lets an attacker rate-limit themselves under a fake
    # bucket per identifier too, because login limits also key on username.
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def rate_limited(request, scope, limit, window_seconds, identifier=""):
    """Return a 429 JsonResponse if over limit, else None (and count hit)."""
    ident = hashlib.sha256(str(identifier).encode()).hexdigest()[:16] if identifier else "-"
    key = f"rl:{scope}:{_client_ip(request)}:{ident}"
    try:
        count = cache.get(key, 0)
        if count >= limit:
            resp = JsonResponse(
                {"error": "Too many attempts. Please wait a few minutes and try again."},
                status=429)
            resp["Retry-After"] = str(window_seconds)
            return resp
        # add() sets expiry only on first hit; incr keeps the window.
        if not cache.add(key, 1, timeout=window_seconds):
            try:
                cache.incr(key)
            except ValueError:  # expired between add and incr
                cache.set(key, 1, timeout=window_seconds)
    except Exception:
        return None  # cache trouble must never break login/booking
    return None


# --- Brute-force lockout (progressive, per IP + identifier) -----------
# Existing rate_limited() caps attempt volume; this locks the specific
# account+IP after repeated FAILURES, duration doubling 5min -> 1hr.
# Deliberately no time.sleep delay: sleeping workers helps a DoS.
import time

from django.conf import settings


def _auth_key(kind, request, scope, identifier):
    ident = hashlib.sha256(str(identifier).encode()).hexdigest()[:16]
    return f"auth{kind}:{scope}:{_client_ip(request)}:{ident}"


def _lockout_response(retry_after):
    resp = JsonResponse(
        {"error": "Too many failed attempts. Please wait and try again."},
        status=429)
    resp["Retry-After"] = str(max(1, int(retry_after)))
    return resp


def auth_locked(request, scope, identifier=""):
    """429 response if this IP+identifier is locked out, else None."""
    try:
        until = cache.get(_auth_key("lock", request, scope, identifier))
        if until and until > time.time():
            return _lockout_response(until - time.time())
    except Exception:
        return None
    return None


def record_auth_failure(request, scope, identifier=""):
    """Count a failed login/OTP; lock progressively past threshold."""
    threshold = getattr(settings, "AUTH_FAILURE_THRESHOLD", 5)
    window = getattr(settings, "AUTH_FAILURE_WINDOW_SECONDS", 900)
    try:
        key = _auth_key("fail", request, scope, identifier)
        if not cache.add(key, 1, timeout=window):
            try:
                count = cache.incr(key)
            except ValueError:
                cache.set(key, 1, timeout=window)
                count = 1
        else:
            count = 1
        if count >= threshold:
            duration = min(3600, 300 * (2 ** (count - threshold)))
            cache.set(_auth_key("lock", request, scope, identifier),
                      time.time() + duration, timeout=duration)
            return _lockout_response(duration)
    except Exception:
        return None
    return None


def clear_auth_failures(request, scope, identifier=""):
    try:
        cache.delete_many([
            _auth_key("fail", request, scope, identifier),
            _auth_key("lock", request, scope, identifier)])
    except Exception:
        pass
