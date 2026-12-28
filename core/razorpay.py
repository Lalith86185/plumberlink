"""Razorpay orders for FastFix bookings (alongside Cashfree).

Env only, never hardcoded:
  RAZORPAY_KEY_ID          rzp_test_... / rzp_live_...
  RAZORPAY_KEY_SECRET      (RAZORPAY_SECRET also accepted)
  RAZORPAY_WEBHOOK_SECRET  webhook HMAC secret (dashboard webhook)

Flow: server creates order -> browser opens Razorpay Checkout
(UPI QR/card/netbanking) -> paid marked ONLY after checkout signature
HMAC(order_id|payment_id) verifies AND server fetch of the payment
shows captured/authorized with exact amount. Webhook (signed) also
confirms via fetch. Split recorded: worker 80% service +100%
materials, FastFix 20%. Unconfigured = graceful 503.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.request
from decimal import Decimal

from django.db import transaction

from .cashfree import split_amounts
from .models import Booking, PaymentTransaction
from .payments import _apply_paid_txn, money

API = "https://api.razorpay.com/v1"


def razorpay_key_id():
    return os.environ.get("RAZORPAY_KEY_ID", "").strip()


def razorpay_secret():
    return (os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
            or os.environ.get("RAZORPAY_SECRET", "").strip())


def razorpay_configured():
    return bool(razorpay_key_id() and razorpay_secret())


def razorpay_mode():
    return "test" if razorpay_key_id().startswith("rzp_test") else "live"


class RazorpayError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _api(method, path, payload=None):
    auth = base64.b64encode(
        f"{razorpay_key_id()}:{razorpay_secret()}".encode()).decode()
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Authorization": f"Basic {auth}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
            msg = (body.get("error") or {}).get("description") or body.get("message")
        except Exception:
            msg = None
        raise RazorpayError(msg or f"Razorpay HTTP {e.code}", e.code)
    except RazorpayError:
        raise
    except Exception as e:
        raise RazorpayError(f"Razorpay unreachable: {e}", 502)


@transaction.atomic
def create_razorpay_order(booking):
    """Create (or reuse open) Razorpay order. Returns (txn, order dict).
    Double-tap reuses the same order, never a duplicate charge."""
    if not razorpay_configured():
        raise RazorpayError("Razorpay is not configured yet", 503)
    total, worker, commission = split_amounts(booking)
    if total <= 0:
        raise RazorpayError("Booking amount is not set yet", 400)
    booking.payment_method = "online"
    if booking.payment_status != "paid":
        booking.payment_status = "pending"
    booking.save(update_fields=["final_amount", "commission_percent",
                                "commission_amount", "worker_earning",
                                "payment_method", "payment_status", "updated_at"])
    txn = (PaymentTransaction.objects.select_for_update()
           .filter(booking=booking, purpose="online_job", gateway="razorpay",
                   status="created", amount=total)
           .exclude(payment_session_id="").order_by("-created_at").first())
    if txn is not None:
        return txn, {"id": txn.payment_session_id,
                     "amount": int(total * 100), "currency": "INR"}
    _s, data = _api("POST", "/orders", {
        "amount": int(money(total) * 100), "currency": "INR",
        "receipt": booking.ref_code[:40],
        "notes": {"booking_ref": booking.ref_code,
                  "worker_amount": str(worker),
                  "commission_amount": str(commission)}})
    order_id = str(data.get("id") or "")
    if not order_id:
        raise RazorpayError("Razorpay did not return an order", 502)
    txn = PaymentTransaction.objects.create(
        purpose="online_job", booking=booking, provider=booking.provider,
        amount=total, order_id=order_id, status="created",
        gateway="razorpay", payment_session_id=order_id,
        worker_amount=worker, commission_amount=commission,
        split_status="none", is_test=(razorpay_mode() == "test"),
        note=f"Razorpay {razorpay_mode()} order for {booking.ref_code}")
    return txn, data


def verify_checkout_signature(order_id, payment_id, signature):
    secret = razorpay_secret()
    if not secret or not order_id or not payment_id or not signature:
        return False
    expected = hmac.new(secret.encode(),
                        f"{order_id}|{payment_id}".encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(raw_body, signature):
    secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body or b"",
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


@transaction.atomic
def confirm_razorpay_paid(order_id, payment_id=None, signature=None):
    """Mark paid only on verified signature (when given) + fetched
    payment captured/authorized with exact amount. Idempotent.
    Returns (txn, duplicate, state paid|pending|failed)."""
    txn = (PaymentTransaction.objects.select_for_update()
           .filter(order_id=order_id, gateway="razorpay").first())
    if txn is None:
        raise RazorpayError("payment order not found", 404)
    if txn.status == "paid":
        return txn, True, "paid"
    if txn.booking_id and Booking.objects.filter(
            pk=txn.booking_id, payment_status="paid").exists():
        return txn, True, "paid"  # paid another way, never double-credit
    if signature is not None and not verify_checkout_signature(
            order_id, payment_id or "", signature):
        raise RazorpayError("invalid payment signature", 400)
    if not payment_id:
        _s, order = _api("GET", f"/orders/{order_id}")
        if str(order.get("status", "")).lower() != "paid":
            return txn, False, "pending"
        _s, pays = _api("GET", f"/orders/{order_id}/payments")
        items = pays.get("items") or []
        captured = [p for p in items if str(p.get("status", "")).lower()
                    in ("captured", "authorized")]
        if not captured:
            return txn, False, "pending"
        payment = captured[0]
        payment_id = str(payment.get("id") or "")
    else:
        _s, payment = _api("GET", f"/payments/{payment_id}")
    if str(payment.get("order_id") or "") != order_id:
        raise RazorpayError("payment does not belong to this order", 400)
    if payment.get("amount") is not None and \
            money(Decimal(str(payment["amount"])) / 100) != txn.amount:
        raise RazorpayError("amount mismatch", 400)
    status = str(payment.get("status", "")).lower()
    if status == "failed":
        return txn, False, "failed"
    if status not in ("captured", "authorized"):
        return txn, False, "pending"
    clash = (PaymentTransaction.objects.filter(gateway_txn_id=payment_id)
             .exclude(pk=txn.pk).exists())
    if clash:
        return txn, True, "paid"
    if txn.booking_id:
        _t, worker, commission = split_amounts(txn.booking)
        txn.worker_amount = worker
        txn.commission_amount = commission
    txn.status = "paid"
    txn.gateway_txn_id = payment_id
    txn.verification_method = "razorpay"
    if payment.get("method"):
        txn.note = (txn.note + f" method={payment['method']}")[:200]
    txn.save(update_fields=["status", "gateway_txn_id", "worker_amount",
                            "commission_amount", "verification_method",
                            "note", "updated_at"])
    _apply_paid_txn(txn)  # credits 80% wallet, auto-completes job
    return txn, False, "paid"
