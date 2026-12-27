"""Pay dues, payouts, earnings detail, admin finance."""
import csv
import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .admin_api import audit, require_perm
from .api import _require_provider
from .models import Booking, PaymentTransaction, PayoutRequest, WalletEntry
from .ratelimit import rate_limited
from .payments import (MIN_PAYOUT, WALLET_DUE_LIMIT, commission_percent,
                       gateway_is_test, money, submit_utr, upi_configured,
                       upi_qr_payload, verify_utr_paid, wallet_balance,
                       _order_id)


def _body(request):
    try:
        return json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return {}


@csrf_exempt
@require_POST
def provider_pay_dues(request):
    profile, err = _require_provider(request)
    if err:
        return err
    limited = rate_limited(request, "payment", 30, 600, identifier=str(profile.id))
    if limited:
        return limited
    balance = wallet_balance(profile)
    if balance >= 0:
        return JsonResponse({"error": "No dues to pay", "balance": str(balance)}, status=400)
    # Worker can pay ANY amount toward dues (empty = full dues).
    raw = _body(request).get("amount")
    try:
        amount = money(raw) if raw not in (None, "") else money(-balance)
    except Exception:
        return JsonResponse({"error": "Enter a valid amount"}, status=400)
    if amount <= 0:
        return JsonResponse({"error": "Amount must be at least ₹1"}, status=400)
    amount = min(amount, money(-balance))
    txn = PaymentTransaction.objects.filter(
        provider=profile, purpose="pay_dues",
        status__in=("created", "utr_review"), amount=amount).first()
    if txn is None:
        txn = PaymentTransaction.objects.create(
            purpose="pay_dues", provider=profile, amount=amount,
            order_id=_order_id("DUES"), is_test=gateway_is_test(),
            note="TEST payment - UPI ID not configured" if gateway_is_test() else "UPI dues")
    txn.is_test = gateway_is_test()
    return JsonResponse({"order_id": txn.order_id, "amount": str(amount),
                         "qr_payload": upi_qr_payload(amount, txn.order_id),
                         "test_mode": txn.is_test, "upi_configured": upi_configured(),
                         "status": txn.status,
                         "message": ("TEST MODE - NammaWork UPI ID not set yet"
                                     if txn.is_test else
                                     "Pay by UPI, then submit the UTR. "
                                     "Dues clear after verification.")})


@csrf_exempt
@require_POST
def provider_payout_request(request):
    profile, err = _require_provider(request)
    if err:
        return err
    limited = rate_limited(request, "payout", 10, 3600, identifier=str(profile.id))
    if limited:
        return limited
    data = _body(request)
    try:
        amount = money(Decimal(str(data.get("amount", ""))))
    except (InvalidOperation, ValueError):
        return JsonResponse({"error": "Enter a valid amount"}, status=400)
    upi = str(data.get("upi_id") or profile.upi_id or "").strip()
    if amount < MIN_PAYOUT:
        return JsonResponse({"error": f"Minimum withdrawal is ₹{MIN_PAYOUT}"}, status=400)
    if "@" not in upi:
        return JsonResponse({"error": "Enter your UPI ID for payout"}, status=400)
    with transaction.atomic():
        # Lock wallet rows for this worker to prevent double withdrawal.
        list(WalletEntry.objects.select_for_update().filter(provider=profile)[:1])
        balance = wallet_balance(profile)
        if amount > balance:
            return JsonResponse(
                {"error": f"Wallet balance is ₹{balance}. Cannot withdraw ₹{amount}."},
                status=400)
        payout = PayoutRequest.objects.create(provider=profile, amount=amount, upi_id=upi)
        WalletEntry.objects.create(
            provider=profile, entry_type=f"payout_hold:{payout.pk}", amount=-amount,
            note=f"Payout requested to {upi} (held)")
    return JsonResponse({"id": payout.pk, "amount": str(amount), "status": "requested",
                         "wallet_balance": str(wallet_balance(profile))})


@require_GET
def provider_earnings_detail(request):
    profile, err = _require_provider(request)
    if err:
        return err
    done = Booking.objects.filter(provider=profile, status="completed")
    now = timezone.now()

    def total(qs):
        return str(qs.aggregate(t=Sum("worker_earning"))["t"] or 0)

    commission_paid = WalletEntry.objects.filter(
        provider=profile, entry_type__startswith="dues_paid").aggregate(
        t=Sum("amount"))["t"] or 0
    balance = wallet_balance(profile)
    return JsonResponse({
        "wallet_balance": str(balance),
        "due": str(-balance) if balance < 0 else "0",
        "blocked": balance < -WALLET_DUE_LIMIT,
        "today": total(done.filter(updated_at__date=now.date())),
        "last_7_days": total(done.filter(updated_at__gte=now - timedelta(days=7))),
        "last_30_days": total(done.filter(updated_at__gte=now - timedelta(days=30))),
        "total": total(done),
        "completed_jobs": done.count(),
        "commission_paid": str(commission_paid),
        "commission_percent": str(commission_percent()),
        "test_mode": gateway_is_test(),
        "jobs": [{"ref": b.ref_code, "service": b.service.name if b.service else "",
                  "amount": str(b.final_amount or 0),
                  "commission": str(b.commission_amount or 0),
                  "earning": str(b.worker_earning or 0),
                  "method": b.payment_method, "date": b.updated_at.date().isoformat()}
                 for b in done.order_by("-updated_at")[:50]],
        "payouts": [{"id": p.pk, "amount": str(p.amount), "status": p.status,
                     "utr": p.utr, "upi_id": p.upi_id,
                     "date": p.created_at.date().isoformat()}
                    for p in profile.payout_requests.all()[:50]],
        "entries": [{"type": e.entry_type, "amount": str(e.amount), "note": e.note,
                     "booking": e.booking.ref_code if e.booking else None,
                     "created_at": e.created_at.isoformat()}
                    for e in profile.wallet_entries.select_related("booking")[:50]],
    })


def _finance_user(request):
    """Finance-role (or owner) user, else None. Sets request._finance_err."""
    user, err = require_perm(request, "finance")
    request._finance_err = err
    return user


@require_GET
def admin_finance(request):
    if _finance_user(request) is None:
        return request._finance_err
    txns = PaymentTransaction.objects.select_related("booking", "provider")[:200]
    payouts = PayoutRequest.objects.select_related("provider")[:200]
    dues = (WalletEntry.objects.values("provider_id", "provider__display_name")
            .annotate(balance=Sum("amount")).filter(balance__lt=0))
    return JsonResponse({
        "test_mode": gateway_is_test(), "upi_configured": upi_configured(),
        "payments": [{"order_id": t.order_id, "purpose": t.purpose,
                      "amount": str(t.amount), "status": t.status,
                      "booking": t.booking.ref_code if t.booking else None,
                      "worker": t.provider.display_name if t.provider else None,
                      "utr": t.utr, "verification_method": t.verification_method,
                      "test": t.is_test, "date": t.created_at.isoformat()}
                     for t in txns],
        "commission_total": str(Booking.objects.filter(status="completed").aggregate(
            t=Sum("commission_amount"))["t"] or 0),
        "dues": [{"worker_id": d["provider_id"], "worker": d["provider__display_name"],
                  "due": str(-d["balance"])} for d in dues],
        "payouts": [{"id": p.pk, "worker": p.provider.display_name,
                     "amount": str(p.amount), "status": p.status, "utr": p.utr,
                     "upi_id": p.upi_id} for p in payouts],
        "refunds": [{"order_id": t.order_id, "amount": str(t.amount),
                     "status": t.status, "note": t.note,
                     "worker": t.provider.display_name if t.provider else None,
                     "booking": t.booking.ref_code if t.booking else None,
                     "date": t.created_at.isoformat()}
                    for t in txns if t.purpose == "refund"],
        "failed_payments": [{"order_id": t.order_id, "purpose": t.purpose,
                             "amount": str(t.amount), "status": t.status,
                             "booking": t.booking.ref_code if t.booking else None,
                             "worker": t.provider.display_name if t.provider else None,
                             "date": t.created_at.isoformat()}
                            for t in txns if t.status == "failed"],
        "failed_transfers": [{"id": p.pk, "worker": p.provider.display_name,
                              "amount": str(p.amount), "status": p.status,
                              "upi_id": p.upi_id, "note": p.note,
                              "date": p.created_at.isoformat()}
                             for p in payouts if p.status == "rejected"],
        "summary": {
            "customer_payments_total": str(PaymentTransaction.objects.filter(
                purpose="online_job", status="paid").aggregate(
                t=Sum("amount"))["t"] or 0),
            "payouts_paid_total": str(PayoutRequest.objects.filter(
                status="paid").aggregate(t=Sum("amount"))["t"] or 0),
            "refunds_total": str(PaymentTransaction.objects.filter(
                purpose="refund").aggregate(t=Sum("amount"))["t"] or 0),
            "failed_payments_count": PaymentTransaction.objects.filter(
                status="failed").count(),
        },
    })


@require_GET
def admin_finance_csv(request):
    user = _finance_user(request)
    if user is None:
        return request._finance_err
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = 'attachment; filename="nammawork-finance.csv"'
    w = csv.writer(resp)
    w.writerow(["type", "order_id/ref", "worker", "amount", "status", "test", "date"])
    for t in PaymentTransaction.objects.select_related("provider").all():
        w.writerow(["payment", t.order_id,
                    t.provider.display_name if t.provider else "", t.amount,
                    t.status, t.is_test, t.created_at.isoformat()])
    for e in WalletEntry.objects.select_related("provider", "booking").all():
        w.writerow(["ledger:" + e.entry_type,
                    e.booking.ref_code if e.booking else "",
                    e.provider.display_name, e.amount, "", "", e.created_at.isoformat()])
    for p in PayoutRequest.objects.select_related("provider").all():
        w.writerow(["payout", p.pk, p.provider.display_name, p.amount,
                    p.status, p.utr, p.created_at.isoformat()])
    audit(user, "finance_export_csv", "finance", "", "")
    return resp


@csrf_exempt
@require_POST
def admin_payout_decide(request, pk):
    user = _finance_user(request)
    if user is None:
        return request._finance_err
    data = _body(request)
    action = str(data.get("action", ""))
    with transaction.atomic():
        payout = PayoutRequest.objects.select_for_update().filter(pk=pk).first()
        if payout is None or payout.status != "requested":
            return JsonResponse({"error": "payout not pending"}, status=400)
        if action == "paid":
            utr = str(data.get("utr", "")).strip()
            if not utr:
                return JsonResponse({"error": "UTR number is required"}, status=400)
            payout.status = "paid"
            payout.utr = utr
        elif action == "rejected":
            payout.status = "rejected"
            payout.note = str(data.get("reason", ""))[:200]
            WalletEntry.objects.create(
                provider=payout.provider, entry_type=f"payout_reversal:{payout.pk}",
                amount=payout.amount, note="Payout rejected, hold released")
        else:
            return JsonResponse({"error": "action must be paid or rejected"}, status=400)
        payout.save(update_fields=["status", "utr", "note", "updated_at"])
    audit(user, f"payout_{payout.status}", "payout", payout.pk,
          f"{payout.provider.display_name} ₹{payout.amount} UTR={payout.utr}")
    return JsonResponse({"id": payout.pk, "status": payout.status, "utr": payout.utr})


@csrf_exempt
@require_POST
def admin_refund(request, ref):
    user = _finance_user(request)
    if user is None:
        return request._finance_err
    data = _body(request)
    reason = str(data.get("reason", "")).strip()
    if not reason:
        return JsonResponse({"error": "Refund reason is required"}, status=400)
    with transaction.atomic():
        b = Booking.objects.select_for_update().filter(ref_code=ref).first()
        if b is None or b.payment_status != "paid" or b.payment_method != "online":
            return JsonResponse({"error": "only paid online bookings can be refunded"},
                                status=400)
        if PaymentTransaction.objects.filter(booking=b, purpose="refund").exists():
            return JsonResponse({"error": "already refunded"}, status=400)
        txn = PaymentTransaction.objects.create(
            purpose="refund", booking=b, provider=b.provider,
            amount=b.final_amount or 0, order_id=_order_id("REF"),
            status="refunded", is_test=gateway_is_test(), note=reason[:200])
        b.payment_status = "unpaid"
        b.save(update_fields=["payment_status", "updated_at"])
        WalletEntry.objects.create(
            provider=b.provider, booking=b, entry_type="refund_reversal",
            amount=-(b.worker_earning or 0),
            note=f"Refund reversal for {b.ref_code}: {reason}"[:200])
    audit(user, "refund", "booking", b.ref_code,
          f"₹{txn.amount}: {reason}")
    return JsonResponse({"order_id": txn.order_id, "status": "refunded",
                         "test_mode": txn.is_test})


@csrf_exempt
@require_POST
def admin_correction(request):
    user = _finance_user(request)
    if user is None:
        return request._finance_err
    data = _body(request)
    reason = str(data.get("reason", "")).strip()
    if not reason:
        return JsonResponse({"error": "Correction reason is required"}, status=400)
    try:
        amount = money(Decimal(str(data.get("amount", ""))))
    except (InvalidOperation, ValueError):
        return JsonResponse({"error": "valid amount required"}, status=400)
    from .models import ProviderProfile
    profile = ProviderProfile.objects.filter(pk=data.get("provider_id")).first()
    if profile is None:
        return JsonResponse({"error": "worker not found"}, status=404)
    entry = WalletEntry.objects.create(
        provider=profile, entry_type="correction", amount=amount,
        note=f"Correction by {user.username}: {reason}"[:200])
    audit(user, "correction", "worker", profile.id,
          f"{profile.display_name} ₹{amount}: {reason}")
    return JsonResponse({"entry_id": entry.pk, "amount": str(amount),
                         "wallet_balance": str(wallet_balance(profile))})


# ---------------------------------------------------------------- UPI UTR
def _utr_response(txn):
    return JsonResponse({
        "order_id": txn.order_id, "status": txn.status, "utr": txn.utr,
        "amount": str(txn.amount),
        "message": "UTR submitted. Payment stays pending until NammaWork "
                   "verifies it in the bank. Job completes only after that."})


@csrf_exempt
@require_POST
def booking_submit_utr(request, ref):
    """Customer (phone must match booking) or assigned worker submits UTR."""
    data = _body(request)
    limited = rate_limited(request, "submit_utr", 10, 600, identifier=ref)
    if limited:
        return limited
    booking = Booking.objects.select_related("provider").filter(ref_code=ref).first()
    if booking is None:
        return JsonResponse({"error": "booking not found"}, status=404)
    profile, _err = _require_provider(request)
    is_worker = profile is not None and booking.provider_id == profile.id
    import re
    phone = re.sub(r"\D", "", str(data.get("phone", "")))
    is_customer = bool(phone) and \
        re.sub(r"\D", "", booking.customer_phone)[-10:] == phone[-10:]
    if not (is_worker or is_customer):
        return JsonResponse({"error": "booking not found"}, status=404)
    txn = (PaymentTransaction.objects.filter(
        booking=booking, purpose="online_job",
        status__in=("created", "utr_review")).order_by("-created_at").first())
    if txn is None:
        return JsonResponse(
            {"error": "No pending UPI payment for this job. "
                      "Worker must request online payment first."}, status=400)
    ok, err = submit_utr(txn, data.get("utr", ""))
    if not ok:
        return JsonResponse({"error": err}, status=400)
    return _utr_response(txn)


@csrf_exempt
@require_POST
def provider_dues_submit_utr(request):
    profile, err = _require_provider(request)
    if err:
        return err
    limited = rate_limited(request, "submit_utr", 10, 600,
                           identifier=str(profile.id))
    if limited:
        return limited
    data = _body(request)
    txn = (PaymentTransaction.objects.filter(
        provider=profile, purpose="pay_dues",
        status__in=("created", "utr_review")).order_by("-created_at").first())
    if txn is None:
        return JsonResponse({"error": "No pending dues payment. Tap Pay dues first."},
                            status=400)
    ok, err = submit_utr(txn, data.get("utr", ""))
    if not ok:
        return JsonResponse({"error": err}, status=400)
    return _utr_response(txn)


@csrf_exempt
@require_POST
def admin_verify_utr(request, order_id):
    """Finance verifies UTR against bank statement, then marks paid.

    action=paid (only after seeing the money) or action=rejected
    (UTR wrong/not received -> back to created so payer can resubmit).
    """
    user = _finance_user(request)
    if user is None:
        return request._finance_err
    data = _body(request)
    action = str(data.get("action", "paid"))
    txn = PaymentTransaction.objects.filter(order_id=order_id).first()
    if txn is None:
        return JsonResponse({"error": "payment not found"}, status=404)
    if action == "rejected":
        if txn.status == "paid":
            return JsonResponse({"error": "already verified paid"}, status=400)
        txn.status = "created"
        txn.utr = None
        txn.save(update_fields=["status", "utr", "updated_at"])
        audit(user, "utr_rejected", "payment", txn.order_id, "")
        return JsonResponse({"order_id": txn.order_id, "status": txn.status})
    if action != "paid":
        return JsonResponse({"error": "action must be paid or rejected"}, status=400)
    if txn.status not in ("utr_review", "paid"):
        return JsonResponse(
            {"error": "No UTR submitted for this payment yet"}, status=400)
    txn, duplicate = verify_utr_paid(txn, method="manual_utr")
    audit(user, "utr_verified_paid", "payment", txn.order_id,
          f"UTR={txn.utr} amount={txn.amount}")
    return JsonResponse({"order_id": txn.order_id, "status": txn.status,
                         "utr": txn.utr, "duplicate": duplicate})
