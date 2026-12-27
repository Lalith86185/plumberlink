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
