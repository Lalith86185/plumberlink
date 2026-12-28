"""Cashfree Payment Gateway (PG) orders for FastFix bookings.

Env only, never hardcoded:
  CASHFREE_APP_ID      x-client-id
  CASHFREE_SECRET_KEY  x-client-secret (also webhook HMAC key)
  CASHFREE_ENV         "sandbox" (default) or "production"/"prod"
  CASHFREE_RETURN_URL  optional, default https://fast-fix.in/
  CASHFREE_NOTIFY_URL  optional, default backend webhook URL below

Flow: server creates order for the booking amount -> browser opens
Cashfree Checkout JS with payment_session_id -> paid is marked ONLY
after server-side fetch of the order shows order_status PAID with the
exact amount (verify endpoint or signed webhook + fetch). A browser
callback alone never marks paid. Split recorded on the transaction:
worker 80% of service (+100% materials), FastFix 20% commission.
Unconfigured (no keys) = graceful 503, customer falls back to UPI QR.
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

from .models import Booking, PaymentTransaction
from .payments import _apply_paid_txn, money, settle_amounts, wallet_balance, _order_id

API_VERSION = "2025-01-01"
HOSTS = {"sandbox": "https://sandbox.cashfree.com/pg",
         "production": "https://api.cashfree.com/pg"}


def cashfree_env():
    env = os.environ.get("CASHFREE_ENV", "sandbox").strip().lower()
    return "production" if env in ("production", "prod", "live") else "sandbox"


def cashfree_configured():
    return bool(os.environ.get("CASHFREE_APP_ID", "").strip()
                and os.environ.get("CASHFREE_SECRET_KEY", "").strip())


def _headers():
    return {"x-client-id": os.environ.get("CASHFREE_APP_ID", "").strip(),
            "x-client-secret": os.environ.get("CASHFREE_SECRET_KEY", "").strip(),
            "x-api-version": API_VERSION,
            "Content-Type": "application/json"}


def _api(method, path, payload=None):
    """Cashfree REST call. Returns (status, dict). Raises CashfreeError."""
    url = HOSTS[cashfree_env()] + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=_headers(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except Exception:
            body = {}
        raise CashfreeError(body.get("message") or f"Cashfree HTTP {e.code}", e.code)
    except Exception as e:
        raise CashfreeError(f"Cashfree unreachable: {e}", 502)


class CashfreeError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def split_amounts(booking):
    """(total, worker_amount, commission_amount). Commission 20% of the
    service charge only; materials go 100% to the worker."""
    amount, commission = settle_amounts(booking)
    materials = money(booking.material_amount or 0)
    total = money(amount + materials)
    worker = money(booking.worker_earning + materials)
    return total, worker, money(commission)


@transaction.atomic
def create_cashfree_order(booking):
    """Create (or reuse open) Cashfree order for a booking.

    Returns (txn, payment_session_id). Reusing the open order makes a
    double-tap / retry return the same order instead of a duplicate
    charge. Raises CashfreeError if unconfigured or Cashfree rejects.
    """
    if not cashfree_configured():
        raise CashfreeError("Cashfree is not configured yet", 503)
    total, worker, commission = split_amounts(booking)
    if total <= 0:
        raise CashfreeError("Booking amount is not set yet", 400)
    booking.payment_method = "online"
    if booking.payment_status != "paid":
        booking.payment_status = "pending"
    booking.save(update_fields=["final_amount", "commission_percent",
                                "commission_amount", "worker_earning",
                                "payment_method", "payment_status", "updated_at"])
    txn = (PaymentTransaction.objects.select_for_update()
           .filter(booking=booking, purpose="online_job", gateway="cashfree",
                   status="created", amount=total)
           .exclude(payment_session_id="").order_by("-created_at").first())
    if txn is not None:
        return txn, txn.payment_session_id
    order_id = _order_id("CF")
    phone = re.sub(r"\D", "", booking.customer_phone or "")[-10:]
    payload = {
        "order_id": order_id,
        "order_amount": float(total),
        "order_currency": "INR",
        "customer_details": {
            "customer_id": f"cust_{phone or booking.pk}",
            "customer_phone": phone,
            "customer_name": (booking.customer_name or "FastFix customer")[:120],
        },
        "order_meta": {
            "return_url": os.environ.get(
                "CASHFREE_RETURN_URL", "https://fast-fix.in/"),
            "notify_url": os.environ.get(
                "CASHFREE_NOTIFY_URL",
                "https://plumberlink.onrender.com/api/v1/payments/cashfree/webhook/"),
        },
        "order_note": f"FastFix booking {booking.ref_code}",
        "order_tags": {"booking_ref": booking.ref_code,
                       "worker_amount": str(worker),
                       "commission_amount": str(commission)},
    }
    # Easy Split: worker share direct to bank when vendor is active.
    provider = booking.provider
    use_split = bool(easy_split_enabled() and provider
                     and provider.cashfree_vendor_status == "active"
                     and provider.cashfree_vendor_id and worker > 0)
    if use_split:
        payload["order_splits"] = [{
            "vendor_id": provider.cashfree_vendor_id,
            "amount": float(worker)}]
    _status, data = _api("POST", "/orders", payload)
    session_id = str(data.get("payment_session_id") or "")
    if not session_id:
        raise CashfreeError("Cashfree did not return a payment session", 502)
    txn = PaymentTransaction.objects.create(
        purpose="online_job", booking=booking, provider=booking.provider,
        amount=total, order_id=order_id, status="created",
        gateway="cashfree", payment_session_id=session_id,
        worker_amount=worker, commission_amount=commission,
        split_status="pending" if use_split else "none",
        vendor_id=provider.cashfree_vendor_id if use_split else "",
        is_test=(cashfree_env() == "sandbox"),
        note=f"Cashfree {cashfree_env()} order for {booking.ref_code}")
    return txn, session_id


@transaction.atomic
def create_dues_order(profile, amount):
    """Cashfree order for worker commission dues (any amount up to dues).
    Paid marks dues cleared via _apply_paid_txn (dues_paid entry)."""
    if not cashfree_configured():
        raise CashfreeError("Cashfree is not configured yet", 503)
    balance = wallet_balance(profile)
    if balance >= 0:
        raise CashfreeError("No dues to pay", 400)
    amount = min(money(amount), money(-balance))
    if amount <= 0:
        raise CashfreeError("Amount must be at least \u20b91", 400)
    txn = (PaymentTransaction.objects.select_for_update()
           .filter(provider=profile, purpose="pay_dues", gateway="cashfree",
                   status="created", amount=amount)
           .exclude(payment_session_id="").order_by("-created_at").first())
    if txn is not None:
        return txn, txn.payment_session_id
    order_id = _order_id("CFDUES")
    phone = re.sub(r"\D", "", profile.phone or "")[-10:]
    payload = {
        "order_id": order_id, "order_amount": float(amount),
        "order_currency": "INR",
        "customer_details": {"customer_id": f"worker_{profile.pk}",
                             "customer_phone": phone,
                             "customer_name": (profile.display_name or "FastFix professional")[:120]},
        "order_meta": {"return_url": "https://pro.fast-fix.in/",
                       "notify_url": os.environ.get("CASHFREE_NOTIFY_URL",
                           "https://plumberlink.onrender.com/api/v1/payments/cashfree/webhook/")},
        "order_note": f"FastFix commission dues worker {profile.pk}",
        "order_tags": {"purpose": "pay_dues", "worker_id": str(profile.pk)},
    }
    _status, data = _api("POST", "/orders", payload)
    session_id = str(data.get("payment_session_id") or "")
    if not session_id:
        raise CashfreeError("Cashfree did not return a payment session", 502)
    txn = PaymentTransaction.objects.create(
        purpose="pay_dues", provider=profile, amount=amount,
        order_id=order_id, status="created", gateway="cashfree",
        payment_session_id=session_id, is_test=(cashfree_env() == "sandbox"),
        note=f"Cashfree {cashfree_env()} dues order worker {profile.pk}")
    return txn, session_id


def fetch_order(order_id):
    _status, data = _api("GET", f"/orders/{order_id}")
    return data


@transaction.atomic
def confirm_cashfree_paid(order_id, gateway_txn_id=None):
    """Fetch the order from Cashfree and mark paid only on PAID + exact
    amount. Idempotent: a repeat verify/webhook returns duplicate=True
    and never credits the wallet twice. Returns (txn, duplicate, state)
    where state is paid|pending|failed."""
    txn = (PaymentTransaction.objects.select_for_update()
           .filter(order_id=order_id, gateway="cashfree").first())
    if txn is None:
        raise CashfreeError("payment order not found", 404)
    if txn.status == "paid":
        return txn, True, "paid"
    if txn.booking_id and Booking.objects.filter(
            pk=txn.booking_id, payment_status="paid").exists():
        # Already paid another way (cash/UPI): never double-credit.
        return txn, True, "paid"
    data = fetch_order(order_id)
    order_status = str(data.get("order_status") or "").upper()
    if data.get("order_amount") is not None and \
            money(Decimal(str(data["order_amount"]))) != txn.amount:
        raise CashfreeError("amount mismatch", 400)
    if order_status in ("EXPIRED", "TERMINATED"):
        txn.status = "failed"
        txn.save(update_fields=["status", "updated_at"])
        return txn, False, "failed"
    if order_status != "PAID":
        return txn, False, "pending"
    if gateway_txn_id:
        clash = (PaymentTransaction.objects.filter(gateway_txn_id=gateway_txn_id)
                 .exclude(pk=txn.pk).exists())
        if clash:
            return txn, True, "paid"
        txn.gateway_txn_id = gateway_txn_id
    # Refresh split from the booking so the record always shows 80/20.
    if txn.booking_id:
        _total, worker, commission = split_amounts(txn.booking)
        txn.worker_amount = worker
        txn.commission_amount = commission
    txn.status = "paid"
    txn.verification_method = "cashfree"
    txn.save(update_fields=["status", "gateway_txn_id", "worker_amount",
                            "commission_amount", "verification_method",
                            "updated_at"])
    _apply_paid_txn(txn)
    return txn, False, "paid"


def verify_webhook_signature(timestamp, raw_body, signature):
    """x-webhook-signature = base64(HMAC_SHA256(timestamp + rawBody,
    secret)). Raw body, never re-serialised JSON."""
    secret = os.environ.get("CASHFREE_SECRET_KEY", "").strip()
    if not secret or not timestamp or not signature:
        return False
    message = timestamp.encode() + (raw_body or b"")
    expected = base64.b64encode(
        hmac.new(secret.encode(), message, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(expected, signature)


# ------------------------------------------------------------- Easy Split
def easy_split_enabled():
    return os.environ.get("CASHFREE_EASY_SPLIT", "").strip().lower() in (
        "1", "true", "yes", "on")


def vendor_id_for(profile):
    return profile.cashfree_vendor_id or f"ff_worker_{profile.pk}"


def create_vendor(profile, account_number, ifsc, holder_name, pan):
    """Register worker as Cashfree Easy Split vendor.

    Full account number / PAN are sent to Cashfree once and NEVER stored
    (only last4 + holder + IFSC + vendor id/status). If Easy Split is not
    activated yet (env flag off / keys missing), masked details are saved
    with status=pending so activation later only needs a re-submit.
    Returns profile. Raises CashfreeError on invalid input / API reject.
    """
    from django.utils import timezone
    acct = re.sub(r"\D", "", str(account_number or ""))
    ifsc = re.sub(r"\s", "", str(ifsc or "")).upper()
    pan = re.sub(r"\s", "", str(pan or "")).upper()
    holder = str(holder_name or profile.bank_holder_name
                 or profile.display_name or "").strip()
    if not (9 <= len(acct) <= 18):
        raise CashfreeError("Enter a valid bank account number", 400)
    if not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", ifsc):
        raise CashfreeError("Enter a valid IFSC code", 400)
    if pan and not re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", pan):
        raise CashfreeError("Enter a valid PAN", 400)
    if not holder:
        raise CashfreeError("Enter bank account holder name", 400)
    profile.bank_account_last4 = acct[-4:]
    profile.bank_ifsc = ifsc
    profile.bank_holder_name = holder[:120]
    if pan:
        profile.pan_last4 = pan[-4:]
    profile.cashfree_vendor_id = vendor_id_for(profile)
    fields = ["bank_account_last4", "bank_ifsc", "bank_holder_name",
              "pan_last4", "cashfree_vendor_id", "cashfree_vendor_status",
              "cashfree_vendor_created_at", "cashfree_vendor_error", "updated_at"]
    if not (cashfree_configured() and easy_split_enabled()):
        profile.cashfree_vendor_status = "pending"
        profile.cashfree_vendor_error = "Easy Split activation pending"
        profile.save(update_fields=fields)
        return profile
    payload = {
        "vendor_id": profile.cashfree_vendor_id,
        "status": "ACTIVE",
        "name": holder[:120],
        "email": profile.email or f"worker{profile.pk}@fast-fix.in",
        "phone": re.sub(r"\D", "", profile.phone or "")[-10:],
        "verify_account": True,
        "dashboard_access": False,
        "schedule_option": int(os.environ.get("CASHFREE_SETTLEMENT_SCHEDULE", "1")),
        "bank": {"account_holder": holder[:120],
                 "account_number": acct, "ifsc": ifsc},
        "kyc_details": {"account_type": "Individual",
                        "business_type": "Individual",
                        **({"pan": pan} if pan else {})},
    }
    try:
        _status, data = _api("POST", "/easy-split/vendors", payload)
    except CashfreeError as e:
        profile.cashfree_vendor_status = "failed"
        profile.cashfree_vendor_error = str(e)[:255]
        profile.save(update_fields=fields)
        raise
    profile.cashfree_vendor_id = str(
        data.get("vendor_id") or profile.cashfree_vendor_id)
    profile.cashfree_vendor_status = "active"
    profile.cashfree_vendor_created_at = timezone.now()
    profile.cashfree_vendor_error = ""
    profile.save(update_fields=fields)
    return profile


def apply_settlement_webhook(data):
    """Update split settlement from a Cashfree settlement/vendor webhook.
    Returns (txn, state) or (None, 'ignored'). Duplicate-safe."""
    from django.utils import timezone
    inner = data.get("data") or data
    settle = inner.get("settlement") or inner.get("vendor_settlement") or inner
    order_id = str((inner.get("order") or {}).get("order_id")
                   or settle.get("order_id") or "")
    vendor_id = str(settle.get("vendor_id") or inner.get("vendor_id") or "")
    status = str(settle.get("status") or inner.get("status")
                 or data.get("type") or "").upper()
    qs = PaymentTransaction.objects.filter(gateway="cashfree")
    txn = None
    if order_id:
        txn = qs.filter(order_id=order_id).first()
    if txn is None and vendor_id:
        txn = (qs.filter(vendor_id=vendor_id, split_status="pending")
               .order_by("created_at").first())
    if txn is None:
        return None, "ignored"
    if any(w in status for w in ("SETTLED", "SUCCESS", "PAID", "COMPLETED")):
        txn.split_status = "settled"
        txn.settled_at = txn.settled_at or timezone.now()
    elif any(w in status for w in ("FAILED", "REJECTED", "RETURNED")):
        txn.split_status = "failed"
    else:
        txn.split_status = "pending" if txn.vendor_id else txn.split_status
    txn.settlement_id = str(settle.get("settlement_id")
                            or settle.get("id") or txn.settlement_id)[:120]
    txn.settlement_utr = str(settle.get("utr") or settle.get("settlement_utr")
                             or txn.settlement_utr)[:60]
    txn.save(update_fields=["split_status", "settled_at", "settlement_id",
                            "settlement_utr", "updated_at"])
    return txn, txn.split_status
