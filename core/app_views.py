"""PWA shells for the two apps. Screens are JS over API v1 (core/api.py).

Customer app: /app/      Pro app: /pro-app/      Admin website: /admin-panel/
"""
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

_SW = """
const CACHE = 'nammawork-__APP__-v1';
self.addEventListener('install', e => { self.skipWaiting(); });
self.addEventListener('activate', e => { e.waitUntil(clients.claim()); });
self.addEventListener('fetch', e => {
  // Network-first: bookings/status must never be served stale from cache.
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
});
"""


@require_GET
def customer_app(request):
    return render(request, "core/customer_app.html")


@require_GET
def pro_app(request):
    return render(request, "core/pro_app.html")


@require_GET
def customer_sw(request):
    resp = HttpResponse(_SW.replace("__APP__", "customer"),
                        content_type="application/javascript")
    resp["Service-Worker-Allowed"] = "/app/"
    return resp


@require_GET
def pro_sw(request):
    resp = HttpResponse(_SW.replace("__APP__", "pro"),
                        content_type="application/javascript")
    resp["Service-Worker-Allowed"] = "/pro-app/"
    return resp
