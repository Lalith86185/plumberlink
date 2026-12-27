"""Anti-hacking / bot-scan protection (Reel DgHgJgJIhs1 lesson).

Free, in-process protections that sit in front of every route:
- BotProbeMiddleware: common scanner paths (.env, .git, wp-admin,
  phpmyadmin, *.php, backup.sql ...) get a plain 404, are counted per
  IP in cache, and the IP is temporarily blocked (429) after a
  threshold. Health check is never blocked (Render/Cloudflare probes).
- ApiGuardMiddleware: API write requests must have a sane content type
  and body size (JSON small, uploads capped) -> 415 / 413.
- SecurityHeadersMiddleware: nosniff, referrer, permissions, frame
  denial, HSTS on HTTPS, CSP (report-only for HTML by default because
  the static apps use inline JS + OpenFreeMap; enforce for API JSON).

All thresholds are env-tunable via settings; cache trouble fails open
for normal traffic (never take the site down to stop bots). Logs are
structured JSON with hashed IPs - no phone numbers, no bodies.
"""
import hashlib
import json
import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse

from .ratelimit import _client_ip

logger = logging.getLogger("nammawork.security")

HEALTH_PATH = "/api/v1/health/"

# Paths a legitimate FastFix user/app never requests. Django has no
# .php/.asp routes, no WordPress, no phpMyAdmin - any hit is a scanner.
_PROBE_RE = re.compile(
    r"(^|/)(\.env(\..*)?|\.git(/.*)?|\.svn(/.*)?|\.aws(/.*)?|"
    r"\.ssh(/.*)?|id_rsa.*|wp-admin(/.*)?|wp-login\.php|wp-content(/.*)?|"
    r"wp-includes(/.*)?|wordpress(/.*)?|xmlrpc\.php|phpmyadmin(/.*)?|"
    r"pma(/.*)?|adminer(\.php)?|config\.php|configuration\.php|"
    r"wp-config\.php|backup.*\.(sql|zip|tar|gz)|.*\.sql|.*\.bak|"
    r".*\.php|.*\.asp|.*\.aspx|.*\.jsp|.*\.cgi|.*\.env|"
    r"credentials.*|service-account.*\.json|composer\.(json|lock)|"
    r"package-lock\.json|yarn\.lock|\.DS_Store|server-status|"
    r"actuator(/.*)?|solr(/.*)?|telescope(/.*)?)$",
    re.IGNORECASE)
# Explicitly legitimate well-known paths (SSL validation, security.txt).
_ALLOW_PREFIXES = ("/.well-known/acme-challenge/", "/.well-known/security.txt")


def is_probe_path(path):
    p = (path or "/").lower()
    if p.startswith(_ALLOW_PREFIXES):
        return False
    return bool(_PROBE_RE.search(p.rstrip("/") or "/"))


def _ip_hash(request):
    return hashlib.sha256(_client_ip(request).encode()).hexdigest()[:16]


def _log(event, request, **extra):
    logger.warning(json.dumps({
        "event": event, "method": request.method, "path": request.path,
        "ip_hash": _ip_hash(request), **extra}))


class BotProbeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == HEALTH_PATH:
            return self.get_response(request)
        threshold = getattr(settings, "BOT_PROBE_BLOCK_THRESHOLD", 10)
        window = getattr(settings, "BOT_PROBE_WINDOW_SECONDS", 3600)
        block_for = getattr(settings, "BOT_PROBE_BLOCK_SECONDS", 3600)
        ip = _ip_hash(request)
        block_key = f"botprobe:block:{ip}"
        try:
            if cache.get(block_key):
                _log("bot_blocked", request)
                resp = JsonResponse(
                    {"error": "Too many requests. Please try again later."},
                    status=429)
                resp["Retry-After"] = str(block_for)
                return resp
        except Exception:
            pass  # cache trouble must never break normal traffic
        if is_probe_path(request.path):
            count = 1
            try:
                key = f"botprobe:count:{ip}"
                if not cache.add(key, 1, timeout=window):
                    try:
                        count = cache.incr(key)
                    except ValueError:
                        cache.set(key, 1, timeout=window)
                if count >= threshold:
                    cache.set(block_key, 1, timeout=block_for)
            except Exception:
                pass
            _log("bot_probe", request, probe_count=count,
                 blocked=count >= threshold)
            return HttpResponse("Not found", status=404,
                                content_type="text/plain")
        return self.get_response(request)


class ApiGuardMiddleware:
    """Content-type + body-size guard for API write requests."""

    _ALLOWED = ("application/json", "multipart/form-data",
                "application/x-www-form-urlencoded")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (request.path.startswith("/api/")
                and request.method in ("POST", "PUT", "PATCH", "DELETE")):
            length = request.headers.get("Content-Length", "")
            try:
                size = int(length) if length else 0
            except ValueError:
                return JsonResponse({"error": "bad request"}, status=400)
            ctype = (request.headers.get("Content-Type", "")
                     .split(";")[0].strip().lower())
            json_limit = getattr(settings, "API_JSON_MAX_BYTES", 256 * 1024)
            body_limit = getattr(settings, "API_BODY_MAX_BYTES",
                                 8 * 1024 * 1024)
            limit = json_limit if ctype == "application/json" else body_limit
            if size > limit:
                _log("api_body_too_large", request, size=size)
                return JsonResponse({"error": "request too large"},
                                    status=413)
            if size > 0 and ctype not in self._ALLOWED:
                _log("api_bad_content_type", request, content_type=ctype)
                return JsonResponse({"error": "unsupported content type"},
                                    status=415)
        return self.get_response(request)


_HTML_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https:; "
    "style-src 'self' 'unsafe-inline' https:; "
    "img-src 'self' data: blob: https:; font-src 'self' data: https:; "
    "connect-src 'self' https: wss:; media-src 'self' blob: https:; "
    "worker-src 'self' blob:; frame-src https:; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
_API_CSP = ("default-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'")


class SecurityHeadersMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault("X-Content-Type-Options", "nosniff")
        response.setdefault("Referrer-Policy",
                            "strict-origin-when-cross-origin")
        response.setdefault(
            "Permissions-Policy",
            "geolocation=(self), camera=(self), microphone=(), "
            "payment=(self), usb=(), interest-cohort=()")
        # No FastFix page is meant to be framed (clickjacking).
        response["X-Frame-Options"] = "DENY"
        response.setdefault("Cross-Origin-Opener-Policy",
                            "same-origin-allow-popups")
        if request.is_secure() and not settings.DEBUG:
            response.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains")
        # CSP: API JSON is locked down (enforced). HTML is report-only
        # by default (inline JS/maps in static apps) until nonces land;
        # CSP_MODE=enforce|report-only|off in env.
        mode = getattr(settings, "CSP_MODE", "report-only")
        if request.path.startswith("/api/"):
            response.setdefault("Content-Security-Policy", _API_CSP)
        elif mode == "enforce":
            response.setdefault("Content-Security-Policy", _HTML_CSP)
        elif mode == "report-only":
            response.setdefault("Content-Security-Policy-Report-Only",
                                _HTML_CSP)
        return response
