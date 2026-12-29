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
from .cashfree_payouts import payouts_configured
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
    if balance < -WALLET_DUE_LIMIT and profile.is_available:
        profile.is_available = False
        profile.save(update_fields=["is_available"])
    split_txns = PaymentTransaction.objects.filter(
        provider=profile, gateway__in=("cashfree","razorpay","payu"), status="paid")
    def split_total(status):
        return str(split_txns.filter(split_status=status).aggregate(
            t=Sum("worker_amount"))["t"] or 0)
    return JsonResponse({
        "today_earnings": total(done.filter(updated_at__date=now.date())),
        "pending_settlement": split_total("pending"),
        "paid_to_bank": split_total("settled"),
        "bank_account_last4": profile.bank_account_last4,
        "bank_holder_name": profile.bank_holder_name,
        "bank_ifsc": profile.bank_ifsc,
        "vendor_status": profile.cashfree_vendor_status,
        "transactions": [{
            "service": t.booking.service.name if t.booking and t.booking.service else "Job",
            "ref": t.booking.ref_code if t.booking else t.order_id,
            "amount": str(t.worker_amount or 0), "paid_amount": str(t.amount), "purpose": t.purpose, "gateway": t.gateway,
            "status": ("settled" if t.split_status == "settled" else
                       "pending" if t.split_status == "pending" else t.status),
            "split_status": t.split_status,
            "settlement_utr": t.settlement_utr,
            "date": t.created_at.date().isoformat()}
            for t in split_txns.select_related("booking", "booking__service")[:50]],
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
                     "method": p.method, "cf_status": p.cf_status,
                     "razorpay_status": p.razorpay_status,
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
                      "gateway": t.gateway,
                      "worker_amount": str(t.worker_amount) if t.worker_amount is not None else None,
                      "commission_amount": str(t.commission_amount) if t.commission_amount is not None else None,
                      "test": t.is_test, "date": t.created_at.isoformat()}
                     for t in txns],
        "commission_total": str(Booking.objects.filter(status="completed").aggregate(
            t=Sum("commission_amount"))["t"] or 0),
        "dues": [{"worker_id": d["provider_id"], "worker": d["provider__display_name"],
                  "due": str(-d["balance"])} for d in dues],
        "cashfree_payouts": payouts_configured(),
        "razorpayx_payouts": __import__("core.razorpayx", fromlist=["x"]).payouts_configured(),
        "payouts": [{"id": p.pk, "worker": p.provider.display_name,
                     "phone": p.provider.phone,
                     "amount": str(p.amount), "status": p.status, "utr": p.utr,
                     "method": p.method, "cf_status": p.cf_status,
                     "razorpay_status": p.razorpay_status,
                     "date": p.created_at.isoformat(),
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
    if action in ("pay_razorpayx", "check_razorpayx"):
        from .razorpayx import RazorpayXError, refresh_payout, start_payout
        payout = PayoutRequest.objects.filter(pk=pk).first()
        if payout is None or payout.status not in ("requested", "processing"):
            return JsonResponse({"error": "payout not pending"}, status=400)
        bank = data.get("bank") if isinstance(data.get("bank"), dict) else None
        try:
            payout = (start_payout(payout, bank=bank)
                      if action == "pay_razorpayx" else refresh_payout(payout))
        except RazorpayXError as e:
            return JsonResponse({"error": str(e)}, status=e.status)
        audit(user, f"payout_razorpayx_{payout.status}", "payout", payout.pk,
              f"{payout.provider.display_name} ₹{payout.amount} {payout.razorpay_status}")
        return JsonResponse({"id": payout.pk, "status": payout.status,
                             "razorpay_status": payout.razorpay_status,
                             "utr": payout.utr})
    if action in ("pay_cashfree", "check_cashfree"):
        from .cashfree import CashfreeError
        from .cashfree_payouts import refresh_transfer, start_transfer
        payout = PayoutRequest.objects.filter(pk=pk).first()
        if payout is None or payout.status not in ("requested", "processing"):
            return JsonResponse({"error": "payout not pending"}, status=400)
        try:
            payout = (start_transfer(payout) if action == "pay_cashfree"
                      else refresh_transfer(payout))
        except CashfreeError as e:
            return JsonResponse({"error": str(e)}, status=e.status)
        audit(user, f"payout_cashfree_{payout.status}", "payout", payout.pk,
              f"{payout.provider.display_name} ₹{payout.amount} {payout.cf_status}")
        return JsonResponse({"id": payout.pk, "status": payout.status,
                             "cf_status": payout.cf_status, "utr": payout.utr})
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


# ---------------------------------------------------------------- Cashfree
def _cashfree_booking(request, ref):
    """Logged-in customer who owns the booking (account or phone match)."""
    from .api import _require_customer
    import re as _re
    profile, err = _require_customer(request)
    if err:
        return None, err
    booking = (Booking.objects.select_related("provider", "service")
               .filter(ref_code=ref).first())
    if booking is None:
        return None, JsonResponse({"error": "booking not found"}, status=404)
    owns = booking.customer_id == profile.user_id or (
        _re.sub(r"\D", "", booking.customer_phone or "")[-10:]
        == _re.sub(r"\D", "", profile.phone or "")[-10:])
    if not owns:
        return None, JsonResponse({"error": "booking not found"}, status=404)
    return booking, None


def _cashfree_unconfigured():
    return JsonResponse(
        {"error": "Cashfree payment is not available yet. "
                  "Please try again shortly.",
         "cashfree_configured": False}, status=503)


@csrf_exempt
@require_POST
def customer_cashfree_order(request, ref):
    """Create Cashfree order for the booking amount; browser opens
    Checkout JS with payment_session_id. Unconfigured -> 503 fallback."""
    from .cashfree import (CashfreeError, cashfree_configured, cashfree_env,
                           create_cashfree_order)
    booking, err = _cashfree_booking(request, ref)
    if err:
        return err
    limited = rate_limited(request, "cashfree_order", 20, 600, identifier=ref)
    if limited:
        return limited
    if booking.payment_status == "paid":
        return JsonResponse({"error": "This booking is already paid",
                             "status": "paid"}, status=400)
    if booking.status in ("cancelled", "rejected"):
        return JsonResponse({"error": "This booking is not payable"}, status=400)
    if not cashfree_configured():
        return _cashfree_unconfigured()
    try:
        txn, session_id = create_cashfree_order(booking)
    except CashfreeError as e:
        if e.status == 503:
            return _cashfree_unconfigured()
        return JsonResponse({"error": str(e)}, status=e.status)
    return JsonResponse({
        "order_id": txn.order_id, "payment_session_id": session_id,
        "amount": str(txn.amount), "currency": "INR",
        "worker_amount": str(txn.worker_amount),
        "commission_amount": str(txn.commission_amount),
        "mode": cashfree_env(), "cashfree_configured": True,
        "status": txn.status})


@csrf_exempt
@require_POST
def customer_cashfree_verify(request, ref):
    """After Checkout, server fetches the order from Cashfree; paid only
    on PAID + exact amount. Safe to call repeatedly (duplicate-safe)."""
    from .cashfree import CashfreeError, cashfree_configured, confirm_cashfree_paid
    booking, err = _cashfree_booking(request, ref)
    if err:
        return err
    if not cashfree_configured():
        return _cashfree_unconfigured()
    order_id = str(_body(request).get("order_id", "")).strip()
    txn = PaymentTransaction.objects.filter(
        order_id=order_id, booking=booking, gateway="cashfree").first()
    if txn is None:
        return JsonResponse({"error": "payment order not found"}, status=404)
    try:
        txn, duplicate, state = confirm_cashfree_paid(order_id)
    except CashfreeError as e:
        return JsonResponse({"error": str(e)}, status=e.status)
    booking.refresh_from_db()
    return JsonResponse({
        "order_id": txn.order_id, "status": state, "duplicate": duplicate,
        "payment_status": booking.payment_status,
        "amount": str(txn.amount),
        "worker_amount": str(txn.worker_amount) if txn.worker_amount is not None else None,
        "commission_amount": str(txn.commission_amount) if txn.commission_amount is not None else None})


def _provider_cashfree_booking(request, ref):
    profile, err = _require_provider(request)
    if err:
        return None, None, err
    booking = (Booking.objects.select_related("provider", "service")
               .filter(ref_code=ref, provider=profile).first())
    if booking is None:
        return None, None, JsonResponse({"error": "booking not found"}, status=404)
    return profile, booking, None


@csrf_exempt
@require_POST
def provider_cashfree_order(request, ref):
    """Worker taps Pay Online: create Cashfree order, pro app opens
    Cashfree Checkout (UPI QR shown there) for customer to scan/pay."""
    from .cashfree import (CashfreeError, cashfree_configured, cashfree_env,
                           create_cashfree_order)
    profile, booking, err = _provider_cashfree_booking(request, ref)
    if err:
        return err
    limited = rate_limited(request, "cashfree_order", 20, 600, identifier=ref)
    if limited:
        return limited
    if booking.payment_status == "paid":
        return JsonResponse({"error": "This booking is already paid",
                             "status": "paid"}, status=400)
    if booking.status not in ("in_progress", "completed"):
        return JsonResponse(
            {"error": "Payment is after work is completed."}, status=400)
    if not cashfree_configured():
        return _cashfree_unconfigured()
    try:
        txn, session_id = create_cashfree_order(booking)
    except CashfreeError as e:
        if e.status == 503:
            return _cashfree_unconfigured()
        return JsonResponse({"error": str(e)}, status=e.status)
    return JsonResponse({
        "order_id": txn.order_id, "payment_session_id": session_id,
        "amount": str(txn.amount), "currency": "INR",
        "mode": cashfree_env(), "cashfree_configured": True,
        "status": txn.status})


@csrf_exempt
@require_POST
def provider_cashfree_verify(request, ref):
    """Verify Cashfree payment; paid auto-completes the job."""
    from .cashfree import CashfreeError, cashfree_configured, confirm_cashfree_paid
    profile, booking, err = _provider_cashfree_booking(request, ref)
    if err:
        return err
    if not cashfree_configured():
        return _cashfree_unconfigured()
    order_id = str(_body(request).get("order_id", "")).strip()
    txn = PaymentTransaction.objects.filter(
        order_id=order_id, booking=booking, gateway="cashfree").first()
    if txn is None:
        return JsonResponse({"error": "payment order not found"}, status=404)
    try:
        txn, duplicate, state = confirm_cashfree_paid(order_id)
    except CashfreeError as e:
        return JsonResponse({"error": str(e)}, status=e.status)
    booking.refresh_from_db()
    return JsonResponse({
        "order_id": txn.order_id, "status": state, "duplicate": duplicate,
        "payment_status": booking.payment_status,
        "booking_status": booking.status,
        "amount": str(txn.amount)})


@csrf_exempt
@require_POST
def cashfree_webhook(request):
    """Signed Cashfree webhook. Signature verified on the raw body, then
    the order is fetched server-side; paid only on PAID + exact amount.
    Repeat deliveries are duplicate-safe."""
    from .cashfree import (CashfreeError, cashfree_configured,
                           confirm_cashfree_paid, verify_webhook_signature)
    if not cashfree_configured():
        return JsonResponse({"error": "Cashfree is not configured"}, status=503)
    raw = request.body or b""
    if not verify_webhook_signature(
            request.headers.get("x-webhook-timestamp", ""), raw,
            request.headers.get("x-webhook-signature", "")):
        return JsonResponse({"error": "invalid signature"}, status=401)
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    inner = data.get("data") or {}
    if "SETTLEMENT" in str(data.get("type", "")).upper() or \
            "VENDOR" in str(data.get("type", "")).upper():
        from .cashfree import apply_settlement_webhook
        txn, state = apply_settlement_webhook(data)
        return JsonResponse({"ok": True, "settlement": state,
                             "ignored": txn is None})
    order_id = str((inner.get("order") or {}).get("order_id", ""))
    payment = inner.get("payment") or {}
    if not order_id:
        return JsonResponse({"ok": True, "ignored": True})
    if str(data.get("type", "")) not in (
            "PAYMENT_SUCCESS_WEBHOOK", "PAYMENT_FAILED_WEBHOOK",
            "PAYMENT_USER_DROPPED_WEBHOOK", ""):
        return JsonResponse({"ok": True, "ignored": True})
    gw = payment.get("cf_payment_id")
    try:
        txn, duplicate, state = confirm_cashfree_paid(
            order_id, gateway_txn_id=str(gw) if gw else None)
    except CashfreeError as e:
        # 404 = not our order, ack so Cashfree stops retrying.
        if e.status == 404:
            return JsonResponse({"ok": True, "ignored": True})
        return JsonResponse({"error": str(e)}, status=e.status)
    return JsonResponse({"ok": True, "status": state, "duplicate": duplicate})


@csrf_exempt
@require_POST
def provider_cashfree_dues_order(request):
    """Worker pays commission dues via Cashfree (any amount, default full)."""
    from .cashfree import CashfreeError, cashfree_configured, cashfree_env, create_dues_order
    profile, err = _require_provider(request)
    if err:
        return err
    limited = rate_limited(request, "cashfree_dues", 20, 600, identifier=str(profile.id))
    if limited:
        return limited
    if not cashfree_configured():
        return _cashfree_unconfigured()
    balance = wallet_balance(profile)
    raw = _body(request).get("amount")
    try:
        amount = money(raw) if raw not in (None, "") else money(-balance)
    except Exception:
        return JsonResponse({"error": "Enter a valid amount"}, status=400)
    try:
        txn, session_id = create_dues_order(profile, amount)
    except CashfreeError as e:
        return JsonResponse({"error": str(e)}, status=e.status)
    return JsonResponse({"order_id": txn.order_id, "payment_session_id": session_id,
                         "amount": str(txn.amount), "due": str(-balance) if balance < 0 else "0",
                         "mode": cashfree_env(), "status": txn.status})


@csrf_exempt
@require_POST
def provider_cashfree_dues_verify(request):
    from .cashfree import CashfreeError, cashfree_configured, confirm_cashfree_paid
    profile, err = _require_provider(request)
    if err:
        return err
    if not cashfree_configured():
        return _cashfree_unconfigured()
    order_id = str(_body(request).get("order_id", "")).strip()
    if not PaymentTransaction.objects.filter(order_id=order_id, provider=profile,
                                              purpose="pay_dues", gateway="cashfree").exists():
        return JsonResponse({"error": "payment order not found"}, status=404)
    try:
        txn, duplicate, state = confirm_cashfree_paid(order_id)
    except CashfreeError as e:
        return JsonResponse({"error": str(e)}, status=e.status)
    balance = wallet_balance(profile)
    return JsonResponse({"order_id": txn.order_id, "status": state, "duplicate": duplicate,
                         "amount": str(txn.amount), "wallet_balance": str(balance),
                         "due": str(-balance) if balance < 0 else "0"})


@csrf_exempt
@require_POST
def provider_cashfree_vendor(request):
    """Worker bank details -> Cashfree Easy Split vendor. Full account/PAN
    are never stored (last4 only). Until Easy Split is activated in
    Cashfree (CASHFREE_EASY_SPLIT=1), status stays pending."""
    from .cashfree import CashfreeError, create_vendor, easy_split_enabled
    profile, err = _require_provider(request)
    if err:
        return err
    limited = rate_limited(request, "cashfree_vendor", 10, 3600,
                           identifier=str(profile.id))
    if limited:
        return limited
    data = _body(request)
    try:
        profile = create_vendor(
            profile, data.get("account_number"), data.get("ifsc"),
            data.get("holder_name"), data.get("pan"))
    except CashfreeError as e:
        return JsonResponse({"error": str(e),
                             "vendor_status": profile.cashfree_vendor_status},
                            status=e.status)
    return JsonResponse({
        "vendor_id": profile.cashfree_vendor_id,
        "vendor_status": profile.cashfree_vendor_status,
        "easy_split_enabled": easy_split_enabled(),
        "bank_account_last4": profile.bank_account_last4,
        "message": ("Bank account registered for direct settlement."
                    if profile.cashfree_vendor_status == "active" else
                    "Bank details saved. Direct bank settlement activates "
                    "after Cashfree Easy Split approval.")})


@csrf_exempt
@require_POST
def cashfree_payout_webhook(request):
    """Cashfree Payouts webhook: body is only a trigger — status is
    fetched from Cashfree before anything is marked paid."""
    data = _body(request)
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    transfer_id = str(inner.get("transfer_id") or data.get("transfer_id") or "")
    if not transfer_id:
        return JsonResponse({"ok": True})
    payout = PayoutRequest.objects.filter(transfer_id=transfer_id).first()
    if payout is None or payout.status == "paid":
        return JsonResponse({"ok": True})
    try:
        from .cashfree_payouts import refresh_transfer
        refresh_transfer(payout)
    except Exception:
        pass  # poll/admin check will settle it
    return JsonResponse({"ok": True})


@csrf_exempt
@require_POST
def razorpayx_payout_webhook(request):
    """Signed RazorpayX payout webhook; status fetched before marking paid."""
    from .razorpayx import refresh_payout, verify_webhook_signature
    raw = request.body or b""
    if not verify_webhook_signature(
            raw, request.headers.get("X-Razorpay-Signature", "")):
        return JsonResponse({"error": "invalid signature"}, status=401)
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    if not str(data.get("event", "")).startswith("payout."):
        return JsonResponse({"ok": True, "ignored": True})
    entity = ((data.get("payload") or {}).get("payout") or {}).get("entity") or {}
    payout_id = str(entity.get("id") or "")
    payout = PayoutRequest.objects.filter(razorpay_payout_id=payout_id).first()
    if payout is None or payout.status == "paid":
        return JsonResponse({"ok": True})
    try:
        refresh_payout(payout)
    except Exception:
        pass  # poll/admin check will settle it
    return JsonResponse({"ok": True})


# ---------------------------------------------------------------- Razorpay
def _razorpay_unconfigured():
    return JsonResponse(
        {"error": "Razorpay payment is not available yet. "
                  "Please try again shortly.",
         "razorpay_configured": False}, status=503)


def _razorpay_order_response(booking):
    from .razorpay import (RazorpayError, create_razorpay_order,
                           razorpay_configured, razorpay_key_id, razorpay_mode)
    if booking.payment_status == "paid":
        return JsonResponse({"error": "This booking is already paid",
                             "status": "paid"}, status=400)
    if booking.status in ("cancelled", "rejected"):
        return JsonResponse({"error": "This booking is not payable"}, status=400)
    if not razorpay_configured():
        return _razorpay_unconfigured()
    try:
        txn, order = create_razorpay_order(booking)
    except RazorpayError as e:
        if e.status == 503:
            return _razorpay_unconfigured()
        return JsonResponse({"error": str(e)}, status=e.status)
    return JsonResponse({
        "order_id": txn.order_id, "razorpay_order_id": txn.order_id,
        "key_id": razorpay_key_id(), "amount": str(txn.amount),
        "amount_paise": int(txn.amount * 100), "currency": "INR",
        "worker_amount": str(txn.worker_amount),
        "commission_amount": str(txn.commission_amount),
        "mode": razorpay_mode(), "razorpay_configured": True,
        "status": txn.status,
        "customer_name": booking.customer_name or "",
        "customer_phone": booking.customer_phone or ""})


def _razorpay_verify_response(request, booking):
    from .razorpay import RazorpayError, confirm_razorpay_paid, razorpay_configured
    if not razorpay_configured():
        return _razorpay_unconfigured()
    data = _body(request)
    order_id = str(data.get("razorpay_order_id") or data.get("order_id") or "").strip()
    payment_id = str(data.get("razorpay_payment_id") or data.get("payment_id") or "").strip()
    signature = str(data.get("razorpay_signature") or data.get("signature") or "").strip()
    if not PaymentTransaction.objects.filter(
            order_id=order_id, booking=booking, gateway="razorpay").exists():
        return JsonResponse({"error": "payment order not found"}, status=404)
    try:
        txn, duplicate, state = confirm_razorpay_paid(
            order_id, payment_id=payment_id or None,
            signature=signature if signature else None)
    except RazorpayError as e:
        return JsonResponse({"error": str(e)}, status=e.status)
    booking.refresh_from_db()
    return JsonResponse({
        "order_id": txn.order_id, "payment_id": txn.gateway_txn_id,
        "status": state, "duplicate": duplicate,
        "payment_status": booking.payment_status,
        "booking_status": booking.status, "amount": str(txn.amount),
        "worker_amount": str(txn.worker_amount) if txn.worker_amount is not None else None,
        "commission_amount": str(txn.commission_amount) if txn.commission_amount is not None else None})


@csrf_exempt
@require_POST
def customer_razorpay_order(request, ref):
    booking, err = _cashfree_booking(request, ref)
    if err:
        return err
    limited = rate_limited(request, "razorpay_order", 20, 600, identifier=ref)
    if limited:
        return limited
    return _razorpay_order_response(booking)


@csrf_exempt
@require_POST
def customer_razorpay_verify(request, ref):
    booking, err = _cashfree_booking(request, ref)
    if err:
        return err
    return _razorpay_verify_response(request, booking)


@csrf_exempt
@require_POST
def provider_razorpay_order(request, ref):
    """Worker taps Pay Online (Razorpay): pro app opens Razorpay
    Checkout (UPI QR shown there) for customer to scan/pay."""
    profile, booking, err = _provider_cashfree_booking(request, ref)
    if err:
        return err
    limited = rate_limited(request, "razorpay_order", 20, 600, identifier=ref)
    if limited:
        return limited
    if booking.status not in ("in_progress", "completed"):
        return JsonResponse(
            {"error": "Payment is after work is completed."}, status=400)
    return _razorpay_order_response(booking)


@csrf_exempt
@require_POST
def provider_razorpay_verify(request, ref):
    profile, booking, err = _provider_cashfree_booking(request, ref)
    if err:
        return err
    return _razorpay_verify_response(request, booking)


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    """Signed Razorpay webhook; paid confirmed via server fetch."""
    from .razorpay import (RazorpayError, confirm_razorpay_paid,
                           razorpay_configured, verify_webhook_signature)
    if not razorpay_configured():
        return JsonResponse({"error": "Razorpay is not configured"}, status=503)
    raw = request.body or b""
    if not verify_webhook_signature(
            raw, request.headers.get("X-Razorpay-Signature", "")):
        return JsonResponse({"error": "invalid signature"}, status=401)
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    if str(data.get("event", "")) not in (
            "payment.captured", "payment.authorized", "order.paid"):
        return JsonResponse({"ok": True, "ignored": True})
    entity = ((data.get("payload") or {}).get("payment") or {}).get("entity") or {}
    order_entity = ((data.get("payload") or {}).get("order") or {}).get("entity") or {}
    order_id = str(entity.get("order_id") or order_entity.get("id") or "")
    payment_id = str(entity.get("id") or "") or None
    if not order_id:
        return JsonResponse({"ok": True, "ignored": True})
    try:
        txn, duplicate, state = confirm_razorpay_paid(
            order_id, payment_id=payment_id)
    except RazorpayError as e:
        if e.status == 404:
            return JsonResponse({"ok": True, "ignored": True})
        return JsonResponse({"error": str(e)}, status=e.status)
    return JsonResponse({"ok": True, "status": state, "duplicate": duplicate})


# ---------------------------------------------------------------- PayU
def _payu_unconfigured():
    return JsonResponse(
        {"error": "PayU payment is not available yet. "
                  "Please try again shortly.",
         "payu_configured": False}, status=503)


def _payu_initiate_response(booking, origin):
    from .payu import PayuError, initiate_payu, payu_configured, payu_env
    if booking.payment_status == "paid":
        return JsonResponse({"error": "This booking is already paid",
                             "status": "paid"}, status=400)
    if booking.status in ("cancelled", "rejected"):
        return JsonResponse({"error": "This booking is not payable"}, status=400)
    if not payu_configured():
        return _payu_unconfigured()
    try:
        txn, action, params = initiate_payu(booking, origin=origin)
    except PayuError as e:
        if e.status == 503:
            return _payu_unconfigured()
        return JsonResponse({"error": str(e)}, status=e.status)
    return JsonResponse({
        "order_id": txn.order_id, "txnid": txn.order_id,
        "action": action, "params": params,
        "amount": str(txn.amount), "currency": "INR",
        "worker_amount": str(txn.worker_amount),
        "commission_amount": str(txn.commission_amount),
        "mode": payu_env(), "payu_configured": True,
        "status": txn.status})


def _payu_verify_response(request, booking):
    from .payu import PayuError, confirm_payu_verify, payu_configured
    if not payu_configured():
        return _payu_unconfigured()
    data = _body(request)
    txnid = str(data.get("txnid") or data.get("order_id") or "").strip()
    if not PaymentTransaction.objects.filter(
            order_id=txnid, booking=booking, gateway="payu").exists():
        return JsonResponse({"error": "payment order not found"}, status=404)
    try:
        txn, duplicate, state = confirm_payu_verify(txnid)
    except PayuError as e:
        return JsonResponse({"error": str(e)}, status=e.status)
    booking.refresh_from_db()
    return JsonResponse({
        "order_id": txn.order_id, "payment_id": txn.gateway_txn_id,
        "status": state, "duplicate": duplicate,
        "payment_status": booking.payment_status,
        "booking_status": booking.status, "amount": str(txn.amount),
        "worker_amount": str(txn.worker_amount) if txn.worker_amount is not None else None,
        "commission_amount": str(txn.commission_amount) if txn.commission_amount is not None else None})


@csrf_exempt
@require_POST
def customer_payu_initiate(request, ref):
    booking, err = _cashfree_booking(request, ref)
    if err:
        return err
    limited = rate_limited(request, "payu_order", 20, 600, identifier=ref)
    if limited:
        return limited
    return _payu_initiate_response(booking, "customer")


@csrf_exempt
@require_POST
def customer_payu_verify(request, ref):
    booking, err = _cashfree_booking(request, ref)
    if err:
        return err
    return _payu_verify_response(request, booking)


@csrf_exempt
@require_POST
def provider_payu_initiate(request, ref):
    """Worker taps Pay Online (PayU): pro app form-POSTs to PayU hosted
    page (UPI QR shown there) for the customer to scan/pay."""
    profile, booking, err = _provider_cashfree_booking(request, ref)
    if err:
        return err
    limited = rate_limited(request, "payu_order", 20, 600, identifier=ref)
    if limited:
        return limited
    if booking.status not in ("in_progress", "completed"):
        return JsonResponse(
            {"error": "Payment is after work is completed."}, status=400)
    return _payu_initiate_response(booking, "provider")


@csrf_exempt
@require_POST
def provider_payu_verify(request, ref):
    profile, booking, err = _provider_cashfree_booking(request, ref)
    if err:
        return err
    return _payu_verify_response(request, booking)


def _payu_return_redirect(post, state):
    """Back to the app the payment started from. Only ref + state in URL."""
    import os
    from urllib.parse import quote
    from django.http import HttpResponseRedirect
    ref = str(post.get("udf1", "") or "")
    if str(post.get("udf2", "")) == "provider":
        base = os.environ.get("PAYU_PRO_RETURN_URL",
                              "https://pro.fast-fix.in/")
    else:
        base = os.environ.get("PAYU_CUSTOMER_RETURN_URL",
                              "https://fast-fix.in/")
    sep = "&" if "?" in base else "?"
    return HttpResponseRedirect(
        f"{base}{sep}payu={state}&ref={quote(ref)}", status=303)


@csrf_exempt
def payu_callback(request):
    """PayU surl/furl: form-urlencoded POST via customer browser.
    Reverse hash verified first; verified status decides the outcome,
    not which URL was hit. Idempotent; never downgrades a paid order."""
    from .payu import PayuError, confirm_payu_callback, payu_configured
    if request.method != "POST":
        return _payu_return_redirect({}, "failed")
    post = {k: v for k, v in request.POST.items()}
    if not payu_configured():
        return _payu_return_redirect(post, "failed")
    try:
        txn, duplicate, state = confirm_payu_callback(post)
    except PayuError:
        return _payu_return_redirect(post, "failed")
    return _payu_return_redirect(post, state)
