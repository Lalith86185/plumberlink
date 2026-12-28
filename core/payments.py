"""NammaWork UPI payment system (free, no payment-gateway commission).

Flow: dynamic UPI QR / upi://pay intent for the exact amount with the
order id as transaction reference -> payer pays in any UPI app -> payer
submits the UTR -> payment stays PENDING (utr_review) -> marked paid
only when (a) finance/admin verifies the UTR against the bank statement,
or (b) a signed webhook arrives from the self-hosted open-source UPI
Gateway (github.com/mynkdev-21/upi-gateway, Laravel/MySQL, separate
hosting) if UPI_GATEWAY_WEBHOOK_SECRET is configured. A customer claim
alone NEVER marks a payment paid and never completes a job.

- Commission % set by admin (PlatformSettings, default 20), saved per booking.
- Cash: worker keeps cash, commission deducted from wallet (-20%).
- Verified UPI: worker earning (80% + materials) credited to wallet.
- Wallet + = NammaWork owes worker; - = worker owes commission.
  Due over the limit blocks accepting new jobs. Pay-dues via same UPI flow.
- Payout: any amount (min Rs.0.01, e.g. Rs.0.60) to worker UPI, held at request, finance pays + UTR.
- Ledger entries are never edited/deleted; corrections are new entries.
- NammaWork UPI ID: NAMMAWORK_UPI_ID env or PlatformSettings.upi_id.
  Until the owner sets it, QR uses demo@invalid and is labelled TEST —
  no real money can be collected and nothing is shown as real.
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

WALLET_DUE_LIMIT = Decimal("100")
MIN_PAYOUT = Decimal("0.01")
def nammawork_upi_id():
    env = os.environ.get("NAMMAWORK_UPI_ID", "").strip()
    if env:
        return env
    try:
        return (PlatformSettings.get().upi_id or "").strip()
    except Exception:
        return ""


def upi_payee_name():
    env = os.environ.get("NAMMAWORK_UPI_NAME", "").strip()
    if env:
        return env
    try:
        return (PlatformSettings.get().upi_payee_name or "NammaWork").strip()
    except Exception:
        return "NammaWork"


def upi_configured():
    return bool(nammawork_upi_id())


def gateway_is_test():
    """True until a real NammaWork UPI ID is configured (demo QR only)."""
    return not upi_configured()


def webhook_secret():
    """Signed-webhook secret for the self-hosted UPI gateway. No default:
    without it the webhook endpoint refuses every call."""
    return (os.environ.get("UPI_GATEWAY_WEBHOOK_SECRET", "")
            or os.environ.get("PAYMENT_WEBHOOK_SECRET", ""))


def upi_qr_payload(amount, order_id):
    from urllib.parse import quote
    pa = nammawork_upi_id() or "demo@invalid"
    pn = upi_payee_name() + (" - TEST" if gateway_is_test() else "")
    return (f"upi://pay?pa={quote(pa)}&pn={quote(pn)}&am={money(amount)}"
            f"&cu=INR&tn={quote(order_id)}&tr={quote(order_id)}")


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
    amount = booking.final_amount or booking.quoted_amount or (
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
        booking=booking, purpose="online_job",
        status__in=("created", "utr_review")).first()
    if txn is None:
        txn = PaymentTransaction.objects.create(
            purpose="online_job", booking=booking, provider=booking.provider,
            amount=total, order_id=_order_id("NMW"), is_test=gateway_is_test(),
            note="TEST payment - UPI ID not configured" if gateway_is_test() else "UPI")
    txn.is_test = gateway_is_test()
    return txn, upi_qr_payload(total, txn.order_id)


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
    """Called only after UTR/gateway verification. Idempotent via status + ledger
    get_or_create."""
    if txn.purpose == "online_job" and txn.booking_id:
        b = Booking.objects.select_for_update().get(pk=txn.booking_id)
        settle_amounts(b)
        b.payment_method = "online"
        b.payment_status = "paid"
        if b.status == "in_progress":
            b.status = "completed"  # Pay Online only: verified payment completes job
        b.save(update_fields=["final_amount", "commission_percent", "commission_amount",
                              "worker_earning", "payment_method", "payment_status",
                              "status", "updated_at"])
        if getattr(txn, "split_status", "none") in ("pending", "settled"):
            return  # Easy Split: worker share goes direct to bank, no wallet credit
        WalletEntry.objects.get_or_create(
            booking=b, entry_type="online_earning",
            defaults={"provider": b.provider,
                      "amount": (txn.worker_amount if txn.worker_amount is not None
                                 else b.worker_earning),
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
    if not webhook_secret():
        return JsonResponse(
            {"error": "UPI gateway webhook is not configured on this server"},
            status=503)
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
        txn.verification_method = "upi_gateway"
        if data.get("utr") and not txn.utr:
            txn.utr = str(data["utr"])[:40]
        txn.save(update_fields=["status", "gateway_txn_id", "utr",
                                "verification_method", "updated_at"])
        _apply_paid_txn(txn)
    return JsonResponse({"ok": True, "status": "paid", "test": txn.is_test})


def submit_utr(txn, utr):
    """Record payer-submitted UTR. Returns (ok, error). Stays pending."""
    import re
    utr = re.sub(r"[^A-Za-z0-9]", "", str(utr or "")).upper()
    if not (8 <= len(utr) <= 22):
        return False, "Enter the UTR / transaction ID from your UPI app"
    if txn.status == "paid":
        return False, "This payment is already verified as paid"
    clash = PaymentTransaction.objects.filter(utr=utr).exclude(pk=txn.pk).exists()
    if clash:
        return False, "This UTR is already used for another payment"
    txn.utr = utr
    txn.status = "utr_review"
    txn.save(update_fields=["utr", "status", "updated_at"])
    return True, ""


@transaction.atomic
def verify_utr_paid(txn, method="manual_utr"):
    """Finance verified UTR in bank (or gateway). Idempotent."""
    txn = PaymentTransaction.objects.select_for_update().get(pk=txn.pk)
    if txn.status == "paid":
        return txn, True
    txn.status = "paid"
    txn.verification_method = method
    txn.save(update_fields=["status", "verification_method", "updated_at"])
    _apply_paid_txn(txn)
    return txn, False


def sign_webhook(body_bytes):
    """Helper for tests (signs with the configured webhook secret)."""
    return hmac.new(webhook_secret().encode(), body_bytes, hashlib.sha256).hexdigest()
