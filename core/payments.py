"""NammaWork worker payment system.

Rules (owner spec, 2026-12-25):
- Commission % set by admin (PlatformSettings, default 20), saved per booking.
- Cash: worker keeps cash, commission deducted from wallet (-20%).
- Online: QR exact amount on worker page only; ONLY verified gateway
  webhook marks paid; then worker earning (80%) credited to wallet.
- Wallet + = NammaWork owes worker; - = worker owes commission.
  Due > Rs.500 blocks accepting new jobs. Pay-dues via gateway webhook.
- Payout: min Rs.100 to UPI, amount held at request, finance pays + UTR.
- Ledger entries are never edited/deleted; corrections are new entries
  with a reason.
- Test mode until real gateway keys are set: PAYMENT_GATEWAY_KEY env.
  Webhook HMAC secret: PAYMENT_WEBHOOK_SECRET env (test default below,
  clearly labelled; test money is never shown as real).
"""
import hashlib
import hmac
import json
import os
import secrets
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import Booking, PaymentTransaction, PayoutRequest, PlatformSettings, WalletEntry

WALLET_DUE_LIMIT = Decimal("500")
MIN_PAYOUT = Decimal("100")
TEST_WEBHOOK_SECRET = "nammawork-test-webhook-secret"


def gateway_is_test():
    key = os.environ.get("RAZORPAY_KEY_ID", "")
    if key:
        return key.startswith("rzp_test_")
    return not os.environ.get("PAYMENT_GATEWAY_KEY")


def webhook_secret():
    return os.environ.get("PAYMENT_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET)


def commission_percent():
    return PlatformSettings.get().commission_percent or Decimal("20")


def wallet_balance(profile):
    from django.db.models import Sum
    return WalletEntry.objects.filter(provider=profile).aggregate(
        s=Sum("amount"))["s"] or Decimal("0")


def money(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def settle_amounts(booking):
    """Service charge only; materials carry no commission."""
    amount = booking.final_amount or (
        booking.service.base_price if booking.service and booking.service.base_price
        else Decimal("0"))
    amount = money(amount)
    pct = booking.commission_percent or commission_percent()
    commission = money(amount * pct / Decimal("100"))
    booking.final_amount = amount
    booking.commission_percent = pct
    booking.commission_amount = commission
    booking.worker_earning = amount - commission
    return amount, commission


def _order_id(prefix):
    return f"{prefix}-{secrets.token_hex(6).upper()}"


@transaction.atomic
def create_online_payment(booking):
    """Create (or reuse open) gateway order + exact-amount QR payload."""
    settle_amounts(booking)
    booking.payment_method = "online"
    if booking.payment_status != "paid":
        booking.payment_status = "pending"
    booking.save(update_fields=["final_amount", "commission_percent", "commission_amount",
                                "worker_earning", "payment_method", "payment_status",
                                "updated_at"])
    total = money(booking.final_amount + (booking.material_amount or 0))
    txn = PaymentTransaction.objects.filter(
        booking=booking, purpose="online_job", status="created").first()
    if txn is None:
        txn = PaymentTransaction.objects.create(
            purpose="online_job", booking=booking, provider=booking.provider,
            amount=total, order_id=_order_id("NMW"), is_test=gateway_is_test(),
            note="TEST payment" if gateway_is_test() else "")
    qr = (f"upi://pay?pa={'demo@invalid' if txn.is_test else 'nammawork@upi'}"
          f"&pn=NammaWork{' - TEST' if txn.is_test else ''}&am={total}&cu=INR&tn={txn.order_id}")
    return txn, qr


@transaction.atomic
def complete_cash(booking):
    amount, commission = settle_amounts(booking)
    booking.payment_method = "cash"
    booking.payment_status = "paid"
    booking.save(update_fields=["final_amount", "commission_percent", "commission_amount",
                                "worker_earning", "payment_method", "payment_status",
                                "updated_at"])
    WalletEntry.objects.get_or_create(
        booking=booking, entry_type="cash_commission",
        defaults={"provider": booking.provider, "amount": -commission,
                  "note": f"{booking.commission_percent}% commission due for cash job {booking.ref_code}"})


def _apply_paid_txn(txn):
    """Called only from verified webhook. Idempotent via status + ledger
    get_or_create."""
    if txn.purpose == "online_job" and txn.booking_id:
        b = Booking.objects.select_for_update().get(pk=txn.booking_id)
        settle_amounts(b)
        b.payment_method = "online"
        b.payment_status = "paid"
        b.save(update_fields=["final_amount", "commission_percent", "commission_amount",
                              "worker_earning", "payment_method", "payment_status",
                              "updated_at"])
        WalletEntry.objects.get_or_create(
            booking=b, entry_type="online_earning",
            defaults={"provider": b.provider, "amount": b.worker_earning,
                      "note": f"Online earning for job {b.ref_code}"
                              + (" (TEST)" if txn.is_test else "")})
    elif txn.purpose == "pay_dues" and txn.provider_id:
        WalletEntry.objects.get_or_create(
            booking=None, entry_type=f"dues_paid:{txn.order_id}",
            defaults={"provider_id": txn.provider_id, "amount": txn.amount,
                      "note": f"Commission dues paid {txn.order_id}"
                              + (" (TEST)" if txn.is_test else "")})


@csrf_exempt
@require_POST
def payment_webhook(request):
    """Gateway webhook. Body JSON: {order_id, gateway_txn_id, status,
    amount}. Header X-Signature: hex HMAC-SHA256 of raw body."""
    raw = request.body or b""
    sig = request.headers.get("X-Signature", "")
    expected = hmac.new(webhook_secret().encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return JsonResponse({"error": "invalid signature"}, status=401)
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    order_id = str(data.get("order_id", ""))
    gw = str(data.get("gateway_txn_id", "")) or None
    status = str(data.get("status", ""))
    with transaction.atomic():
        txn = (PaymentTransaction.objects.select_for_update()
               .filter(order_id=order_id).first())
        if txn is None:
            return JsonResponse({"error": "order not found"}, status=404)
        if txn.status == "paid":
            return JsonResponse({"ok": True, "duplicate": True})  # repeated webhook
        if data.get("amount") is not None and money(data["amount"]) != txn.amount:
            return JsonResponse({"error": "amount mismatch"}, status=400)
        if status == "failed":
            txn.status = "failed"
            txn.gateway_txn_id = gw
            txn.save(update_fields=["status", "gateway_txn_id", "updated_at"])
            return JsonResponse({"ok": True, "status": "failed"})
        if status != "paid":
            return JsonResponse({"error": "unknown status"}, status=400)
        if gw and PaymentTransaction.objects.filter(gateway_txn_id=gw).exclude(pk=txn.pk).exists():
            return JsonResponse({"ok": True, "duplicate": True})
        txn.status = "paid"
        txn.gateway_txn_id = gw
        txn.save(update_fields=["status", "gateway_txn_id", "updated_at"])
        _apply_paid_txn(txn)
    return JsonResponse({"ok": True, "status": "paid", "test": txn.is_test})


def sign_webhook(body_bytes):
    """Helper for tests / test-mode simulator."""
    return hmac.new(webhook_secret().encode(), body_bytes, hashlib.sha256).hexdigest()
