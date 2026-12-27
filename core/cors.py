"""Minimal CORS for the static frontend on liveblog365 (like RK System).

The customer/pro apps are also served as a static single-file page from
nammawork.liveblog365.com; it calls this API cross-origin. Only our own
frontend origins are allowed, with credentials for pro login sessions.
"""
ALLOWED_ORIGINS = {
    "https://fast-fix.in",
    "https://www.fast-fix.in",
    "https://pro.fast-fix.in",
    "https://admin.fast-fix.in",
    "https://nammawork.liveblog365.com",
    "https://nammaworkpro.liveblog365.com",
    "https://nammaworkadmin.liveblog365.com",
    "https://plumberlink.onrender.com",
}


class CorsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        origin = request.headers.get("Origin", "")
        if request.method == "OPTIONS" and origin in ALLOWED_ORIGINS:
            from django.http import HttpResponse
            resp = HttpResponse(status=204)
        else:
            resp = self.get_response(request)
        if origin in ALLOWED_ORIGINS:
            resp["Access-Control-Allow-Origin"] = origin
            resp["Access-Control-Allow-Credentials"] = "true"
            resp["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
            resp["Vary"] = "Origin"
        return resp
