"""Razorpay Standard Checkout: create order + verify signature.

Keys come only from environment variables:
  RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET
Secret never reaches frontend. Payment is marked paid only after
signature verification (and gateway webhook remains as backup).
"""
import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
from decimal import Decimal

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .api import _require_provider
from .models import PaymentTransaction
from .payments import _apply_paid_txn, create_online_payment, money


def key_id():
    return os.environ.get("RAZORPAY_KEY_ID", "")


def key_secret():
    return os.environ.get("RAZORPAY_KEY_SECRET", "")


def configured():
    return bool(key_id() and key_secret())


def create_razorpay_order(amount_rupees, receipt):
    paise = int(money(amount_rupees) * 100)
    if paise < 100:
        raise ValueError("Minimum amount is 100 paise")
    body = json.dumps({"amount": paise, "currency": "INR",
                       "receipt": receipt[:40]}).encode()
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Basic " + base64.b64encode(
                     f"{key_id()}:{key_secret()}".encode()).decode()})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


@csrf_exempt
@require_POST
def create_order(request, ref):
    """Worker taps Pay Online -> create Razorpay order for exact job amount."""
    profile, err = _require_provider(request)
    if err:
        return err
    from .models import Booking
    booking = Booking.objects.filter(ref_code=ref, provider=profile).first()
    if booking is None:
        return JsonResponse({"error": "booking not found"}, status=404)
    if booking.status != "in_progress":
        return JsonResponse({"error": "start service before requesting payment"},
                            status=400)
    if not configured():
        return JsonResponse(
            {"error": "Razorpay keys not configured on server yet"}, status=503)
    txn, _qr = create_online_payment(booking)
    try:
        order = create_razorpay_order(txn.amount, txn.order_id)
    except urllib.error.HTTPError as e:
        return JsonResponse({"error": "Razorpay order failed",
                             "detail": e.read().decode()[:300]}, status=500)
    except Exception as e:
        return JsonResponse({"error": f"Razorpay order failed: {e}"}, status=500)
    txn.note = f"razorpay_order:{order['id']}"
    txn.is_test = key_id().startswith("rzp_test_")
    txn.save(update_fields=["note", "is_test", "updated_at"])
    return JsonResponse({
        "key_id": key_id(), "order_id": order["id"],
        "amount": order["amount"], "currency": order["currency"],
        "booking_ref": ref, "test_mode": txn.is_test,
        "name": "NammaWork", "description": f"Job {ref}"})


@csrf_exempt
@require_POST
def verify_payment(request):
    """Verify HMAC-SHA256(order_id|payment_id, secret). Only then paid."""
    profile, err = _require_provider(request)
    if err:
        return err
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    payment_id = str(data.get("razorpay_payment_id", ""))
    order_id = str(data.get("razorpay_order_id", ""))
    signature = str(data.get("razorpay_signature", ""))
    if not payment_id or not order_id or not signature:
        return JsonResponse({"error": "missing payment fields"}, status=400)
    expected = hmac.new(key_secret().encode(),
                        f"{order_id}|{payment_id}".encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return JsonResponse({"error": "signature mismatch"}, status=400)
    with transaction.atomic():
        txn = (PaymentTransaction.objects.select_for_update()
               .filter(note=f"razorpay_order:{order_id}",
                       provider=profile).first())
        if txn is None:
            return JsonResponse({"error": "order not found"}, status=404)
        if txn.status == "paid":
            return JsonResponse({"ok": True, "duplicate": True})
        txn.status = "paid"
        txn.gateway_txn_id = payment_id
        txn.save(update_fields=["status", "gateway_txn_id", "updated_at"])
        _apply_paid_txn(txn)
    return JsonResponse({"ok": True, "status": "paid", "test_mode": txn.is_test})

@csrf_exempt
@require_POST
def create_dues_order(request):
    """Worker pays commission dues via Razorpay, any amount up to full dues."""
    profile, err = _require_provider(request)
    if err:
        return err
    from .payments import wallet_balance, _order_id, gateway_is_test
    balance = wallet_balance(profile)
    if balance >= 0:
        return JsonResponse({"error": "No dues to pay"}, status=400)
    due = money(-balance)
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        data = {}
    try:
        amount = money(data.get("amount") or due)
    except Exception:
        return JsonResponse({"error": "Enter valid amount"}, status=400)
    if amount < 1:
        return JsonResponse({"error": "Minimum payment is ₹1"}, status=400)
    if amount > due:
        amount = due
    if not configured():
        return JsonResponse({"error": "Razorpay keys not configured on server yet"}, status=503)
    txn = PaymentTransaction.objects.filter(
        provider=profile, purpose="pay_dues", status="created", amount=amount).first()
    if txn is None:
        txn = PaymentTransaction.objects.create(
            purpose="pay_dues", provider=profile, amount=amount,
            order_id=_order_id("DUES"), is_test=gateway_is_test())
    try:
        order = create_razorpay_order(txn.amount, txn.order_id)
    except urllib.error.HTTPError as e:
        return JsonResponse({"error": "Razorpay order failed",
                             "detail": e.read().decode()[:300]}, status=500)
    txn.note = f"razorpay_order:{order['id']}"
    txn.is_test = key_id().startswith("rzp_test_")
    txn.save(update_fields=["note", "is_test", "updated_at"])
    return JsonResponse({"key_id": key_id(), "order_id": order["id"],
        "amount": order["amount"], "currency": order["currency"],
        "test_mode": txn.is_test, "name": "NammaWork",
        "description": "Commission dues payment"})
