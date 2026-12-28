"""PayU Hosted Checkout for FastFix bookings (alongside Cashfree/Razorpay).

Env only, never hardcoded, never in frontend/logs:
  PAYU_MERCHANT_KEY   merchant key (reaches browser only as form field)
  PAYU_MERCHANT_SALT  backend-only salt (hash computation)
  PAYU_ENV            "test" (default) or "production"
  APP_BASE_URL        public backend base for surl/furl
                      (default https://plumberlink.onrender.com)

Flow: server builds params + SHA-512 request hash -> browser auto-submits
a real form POST to PayU's hosted page -> PayU POSTs result to surl/furl
-> reverse hash verified (constant-time) + amount/txnid cross-checked
against the stored transaction before marking paid; on hash mismatch the
Verify Payment API (verify_payment) is the authoritative fallback.
Split recorded: worker 80% service +100% materials, FastFix 20%.
Unconfigured = graceful 503. Each initiate mints a NEW txnid (PayU
rejects reused txnids on retry).
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

from django.db import transaction

from .cashfree import split_amounts
from .models import Booking, PaymentTransaction
from .payments import _apply_paid_txn, money

logger = logging.getLogger(__name__)

PAYMENT_URLS = {"test": "https://test.payu.in/_payment",
                "production": "https://secure.payu.in/_payment"}
VERIFY_URLS = {
    "test": "https://test.payu.in/merchant/postservice.php?form=2",
    "production": "https://info.payu.in/merchant/postservice.php?form=2"}


def payu_key():
    return os.environ.get("PAYU_MERCHANT_KEY", "").strip()


def _payu_salt():
    return os.environ.get("PAYU_MERCHANT_SALT", "").strip()


def payu_env():
    env = os.environ.get("PAYU_ENV", "test").strip().lower()
    return "production" if env in ("production", "prod", "live") else "test"


def payu_configured():
    return bool(payu_key() and _payu_salt())


def _base_url():
    return (os.environ.get("APP_BASE_URL", "").strip()
            or os.environ.get("PAYU_BASE_URL", "").strip()
            or "https://plumberlink.onrender.com").rstrip("/")


class PayuError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _sha512(text):
    return hashlib.sha512(text.encode()).hexdigest()


def _clean(value, limit=100):
    return re.sub(r"[|\r\n]", " ", str(value or "")).strip()[:limit]


@transaction.atomic
def initiate_payu(booking, origin="customer"):
    """Create a PayU transaction + signed form params for the browser to
    POST to PayU. Returns (txn, action_url, params). Salt never included."""
    if not payu_configured():
        raise PayuError("PayU is not configured yet", 503)
    total, worker, commission = split_amounts(booking)
    if total <= 0:
        raise PayuError("Booking amount is not set yet", 400)
    booking.payment_method = "online"
    if booking.payment_status != "paid":
        booking.payment_status = "pending"
    booking.save(update_fields=["final_amount", "commission_percent",
                                "commission_amount", "worker_earning",
                                "payment_method", "payment_status", "updated_at"])
    txnid = "FF" + secrets.token_hex(8).upper()  # 18 chars, unique/attempt
    amount = f"{money(total):.2f}"
    firstname = _clean(booking.customer_name) or "FastFix customer"
    email = ""
    if booking.customer_id and getattr(booking.customer, "email", ""):
        email = booking.customer.email.strip()
    if not email or "|" in email:
        email = os.environ.get("PAYU_DEFAULT_EMAIL",
                               "payments@fast-fix.in").strip()
    phone = re.sub(r"\D", "", booking.customer_phone or "")[-10:]
    productinfo = _clean(f"FastFix booking {booking.ref_code}")
    udf1, udf2 = booking.ref_code, origin
    # Request hash: sha512(key|txnid|amount|productinfo|firstname|email|
    # udf1|udf2|udf3|udf4|udf5||||||salt) — exact field order/pipe count.
    hash_input = "|".join([payu_key(), txnid, amount, productinfo,
                           firstname, email, udf1, udf2, "", "", "",
                           "", "", "", "", "", _payu_salt()])
    params = {
        "key": payu_key(), "txnid": txnid, "amount": amount,
        "productinfo": productinfo, "firstname": firstname,
        "email": email, "phone": phone,
        "surl": _base_url() + "/api/v1/payments/payu/success/",
        "furl": _base_url() + "/api/v1/payments/payu/failure/",
        "udf1": udf1, "udf2": udf2, "udf3": "", "udf4": "", "udf5": "",
        "hash": _sha512(hash_input),
    }
    txn = PaymentTransaction.objects.create(
        purpose="online_job", booking=booking, provider=booking.provider,
        amount=total, order_id=txnid, status="created", gateway="payu",
        worker_amount=worker, commission_amount=commission,
        split_status="none", is_test=(payu_env() == "test"),
        note=f"PayU {payu_env()} hosted checkout for {booking.ref_code}")
    logger.info("payu initiate txnid=%s booking=%s amount=%s",
                txnid, booking.ref_code, amount)
    return txn, PAYMENT_URLS[payu_env()], params


def _reverse_hash_candidates(post):
    """Documented reverse-hash strings (+ Web Checkout Pro variants).
    Never logged (contains salt)."""
    salt, key = _payu_salt(), payu_key()
    status = str(post.get("status", ""))
    udfs = [str(post.get(f"udf{i}", "")) for i in range(1, 6)]
    email = str(post.get("email", ""))
    firstname = str(post.get("firstname", ""))
    productinfo = str(post.get("productinfo", ""))
    amount = str(post.get("amount", ""))
    txnid = str(post.get("txnid", ""))
    tail = [email, firstname, productinfo, amount, txnid, key]
    cands = [
        "|".join([salt, status] + [""] * 5
                 + list(reversed(udfs)) + tail),          # with UDFs
        "|".join([salt, status] + [""] * 10 + tail),      # without UDFs
    ]
    if post.get("additional_charges"):
        cands.append("|".join(
            [str(post["additional_charges"]), salt, status]
            + [""] * 5 + list(reversed(udfs)) + tail))
    if post.get("splitInfo"):
        cands.append("|".join(
            [salt, status, str(post["splitInfo"])]
            + [""] * 5 + list(reversed(udfs)) + tail))
    # Variants: posted key, unmappedstatus, name+lastname, net amount,
    # 7 empty pipes after status.
    posted_key = str(post.get("key", "") or key)
    names = [firstname]
    if post.get("lastname"):
        names.append(firstname + str(post["lastname"]))
    amounts = [amount]
    if post.get("net_amount_debit"):
        amounts.append(str(post["net_amount_debit"]))
    statuses = [status]
    if post.get("unmappedstatus") and str(post["unmappedstatus"]) != status:
        statuses.append(str(post["unmappedstatus"]))
    for st in statuses:
        for nm in names:
            for amt in amounts:
                for kk in {key, posted_key}:
                    t = [email, nm, productinfo, amt, txnid, kk]
                    cands.append("|".join([salt, st] + [""] * 5
                                          + list(reversed(udfs)) + t))
                    cands.append("|".join([salt, st] + [""] * 6
                                          + list(reversed(udfs)) + t))
    return cands


def verify_reverse_hash(post):
    received = str(post.get("hash", "")).strip()
    if not received or not _payu_salt():
        return False
    received_values = [received]
    if received.startswith("{"):
        try:
            parsed = json.loads(received)
            received_values = [str(v) for v in parsed.values() if v]
        except (ValueError, AttributeError):
            return False
    for cand in _reverse_hash_candidates(post):
        expected = _sha512(cand)
        for value in received_values:
            if hmac.compare_digest(expected, value.lower()):
                return True
    return False


def _verify_api(txnid):
    """PayU Verify Payment API. Returns the transaction dict for txnid
    or None if PayU has no record. Raises PayuError on transport error."""
    command = "verify_payment"
    payload = urllib.parse.urlencode({
        "key": payu_key(), "command": command, "var1": txnid,
        "hash": _sha512(f"{payu_key()}|{command}|{txnid}|{_payu_salt()}"),
    }).encode()
    req = urllib.request.Request(
        VERIFY_URLS[payu_env()], data=payload, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise PayuError(f"PayU verify HTTP {e.code}", 502)
    except Exception as e:
        raise PayuError(f"PayU verify unreachable: {e}", 502)
    details = data.get("transaction_details") or {}
    entry = details.get(txnid)
    return entry if isinstance(entry, dict) else None


def _amount_matches(raw, txn):
    try:
        return money(Decimal(str(raw))) == txn.amount
    except (InvalidOperation, ValueError, TypeError):
        return False


@transaction.atomic
def _mark_paid(txn, gateway_txn_id, method=""):
    if txn.booking_id:
        _t, worker, commission = split_amounts(txn.booking)
        txn.worker_amount = worker
        txn.commission_amount = commission
    txn.status = "paid"
    txn.gateway_txn_id = gateway_txn_id or txn.order_id
    txn.verification_method = "payu"
    if method:
        txn.note = (txn.note + f" method={method}")[:200]
    txn.save(update_fields=["status", "gateway_txn_id", "worker_amount",
                            "commission_amount", "verification_method",
                            "note", "updated_at"])
    _apply_paid_txn(txn)  # credits 80% wallet, auto-completes job
    logger.info("payu paid txnid=%s", txn.order_id)
    return txn


def _get_txn(txnid):
    return (PaymentTransaction.objects.select_for_update()
            .filter(order_id=txnid, gateway="payu").first())


def _already_paid(txn):
    if txn.status == "paid":
        return True
    return bool(txn.booking_id and Booking.objects.filter(
        pk=txn.booking_id, payment_status="paid").exists())


@transaction.atomic
def confirm_payu_verify(txnid):
    """Authoritative check via Verify Payment API.
    Returns (txn, duplicate, state paid|pending|failed)."""
    if not payu_configured():
        raise PayuError("PayU is not configured yet", 503)
    txn = _get_txn(txnid)
    if txn is None:
        raise PayuError("payment order not found", 404)
    if _already_paid(txn):
        return txn, True, "paid"
    entry = _verify_api(txnid)
    if not entry:
        return txn, False, "pending"
    status = str(entry.get("status", "")).lower()
    if status == "success":
        if entry.get("amt") is not None and not _amount_matches(entry["amt"], txn):
            raise PayuError("amount mismatch", 400)
        gw = str(entry.get("mihpayid") or txnid)
        if PaymentTransaction.objects.filter(gateway_txn_id=gw) \
                .exclude(pk=txn.pk).exists():
            return txn, True, "paid"
        return _mark_paid(txn, gw, str(entry.get("mode", ""))), False, "paid"
    if status in ("failure", "failed"):
        return txn, False, "failed"
    return txn, False, "pending"


@transaction.atomic
def confirm_payu_callback(post):
    """surl/furl handler logic. Verified status decides, not the URL.
    Returns (txn, duplicate, state). Raises PayuError on tampered/unknown."""
    if not payu_configured():
        raise PayuError("PayU is not configured yet", 503)
    txnid = str(post.get("txnid", "")).strip()
    status = str(post.get("status", "")).strip().lower()
    if not txnid or not status:
        raise PayuError("missing payment fields", 400)
    txn = _get_txn(txnid)
    if txn is None:
        raise PayuError("payment order not found", 404)
    # Hash first, even if already paid: a tampered callback is rejected.
    if not verify_reverse_hash(post):
        logger.warning("payu reverse hash mismatch txnid=%s; "
                       "falling back to verify_payment", txnid)
        try:
            result = confirm_payu_verify(txnid)
        except PayuError:
            raise PayuError("invalid payment hash", 400)
        if result[2] == "pending":
            raise PayuError("invalid payment hash", 400)
        return result
    if _already_paid(txn):
        return txn, True, "paid"
    if not _amount_matches(post.get("amount", ""), txn):
        raise PayuError("amount mismatch", 400)
    if status == "success":
        gw = str(post.get("mihpayid") or txnid)
        if PaymentTransaction.objects.filter(gateway_txn_id=gw) \
                .exclude(pk=txn.pk).exists():
            return txn, True, "paid"
        return _mark_paid(txn, gw, str(post.get("mode", ""))), False, "paid"
    if status == "failure":
        if txn.status == "created":
            txn.status = "failed"
            txn.save(update_fields=["status", "updated_at"])
        return txn, False, "failed"
    return txn, False, "pending"
