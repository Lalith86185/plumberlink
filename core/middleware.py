"""Structured request logging + response-time header (free observability).

One JSON line per API request to stdout (Render log stream): method, path
(no query string — it can contain phone numbers), status, duration_ms and
a request id. This is what makes p95 measurable later: aggregate
duration_ms by path from the logs. No bodies, no phone numbers, no tokens.
"""
import json
import logging
import time
import uuid

logger = logging.getLogger("nammawork.request")


class RequestLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        start = time.perf_counter()
        request_id = uuid.uuid4().hex[:12]
        try:
            response = self.get_response(request)
        except Exception as exc:
            logger.error(json.dumps({
                "event": "http_exception", "request_id": request_id,
                "method": request.method, "path": request.path,
                "error_type": type(exc).__name__}))
            raise
        duration_ms = round((time.perf_counter() - start) * 1000, 1)
        response["X-Request-Id"] = request_id
        response["X-Response-Time-ms"] = str(duration_ms)
        if request.path.startswith("/api/"):
            logger.info(json.dumps({
                "event": "http_request",
                "request_id": request_id,
                "method": request.method,
                "path": request.path,
                "status": response.status_code,
                "duration_ms": duration_ms,
            }))
        return response
