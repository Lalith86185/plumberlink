"""RazorpayX Payouts: admin pays worker withdrawal to UPI / bank.

Gate: RAZORPAYX_PAYOUTS=1 after RazorpayX activation + funded account.
Env (never hardcoded):
  RAZORPAYX_ACCOUNT_NUMBER  RazorpayX business account number (required)
  RAZORPAYX_KEY_ID/SECRET   fallback RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET
  RAZORPAYX_WEBHOOK_SECRET  fallback RAZORPAY_WEBHOOK_SECRET

Flow: Contact (worker) -> Fund Account (UPI VPA from payout request, or
bank account supplied transiently by admin — full number NEVER stored,
last4 only) -> Payout with X-Payout-Idempotency = ff-payout-<pk> so a
double-tap / retry can never send twice. Any amount is allowed (owner
rule, no minimum in our code; if RazorpayX itself rejects a tiny amount
the error is shown and manual UTR / Cashfree fallback stays available).
Paid is marked ONLY from a fetched payout status=processed (poll or
signed webhook), never from the create response alone if still queued.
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

API = "https://api.razorpay.com/v1"


class RazorpayXError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def payouts_enabled():
    return os.environ.get("RAZORPAYX_PAYOUTS", "").strip() in ("1", "true", "yes")


def _keys():
    key = (os.environ.get("RAZORPAYX_KEY_ID", "").strip()
           or os.environ.get("RAZORPAY_KEY_ID", "").strip())
    secret = (os.environ.get("RAZORPAYX_KEY_SECRET", "").strip()
              or os.environ.get("RAZORPAYX_SECRET", "").strip()
              or os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
              or os.environ.get("RAZORPAY_SECRET", "").strip())
    return key, secret


def account_number():
    return os.environ.get("RAZORPAYX_ACCOUNT_NUMBER", "").strip()


def payouts_configured():
    key, secret = _keys()
    return payouts_enabled() and bool(key and secret and account_number())


def webhook_secret():
    return (os.environ.get("RAZORPAYX_WEBHOOK_SECRET", "").strip()
            or os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip())


def verify_webhook_signature(raw_body, signature):
    secret = webhook_secret()
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def _api(method, path, payload=None, idempotency_key=None):
    key, secret = _keys()
    auth = base64.b64encode(f"{key}:{secret}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}",
               "Content-Type": "application/json"}
    if idempotency_key:
        headers["X-Payout-Idempotency"] = idempotency_key
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(API + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except Exception:
            body = {}
        err = body.get("error") or {}
        raise RazorpayXError(
            err.get("description") or body.get("message")
            or f"RazorpayX HTTP {e.code}", e.code)
    except RazorpayXError:
        raise
    except Exception as e:
        raise RazorpayXError(f"RazorpayX unreachable: {e}", 502)


def ensure_contact(profile):
    if profile.razorpay_contact_id:
        return profile.razorpay_contact_id
    _, body = _api("POST", "/contacts", {
        "name": (profile.bank_holder_name or profile.display_name
                 or "FastFix Worker")[:100],
        "contact": re.sub(r"\D", "", profile.phone or "")[-10:],
        "email": profile.email or "",
        "type": "vendor",
        "reference_id": f"ff_worker_{profile.pk}",
    })
    contact_id = str(body.get("id") or "")
    if not contact_id:
        raise RazorpayXError("RazorpayX contact creation failed", 502)
    profile.razorpay_contact_id = contact_id
    profile.save(update_fields=["razorpay_contact_id"])
    return contact_id


def ensure_fund_account(payout, bank=None):
    """UPI fund account by default. bank={account_number,ifsc,holder}
    (admin-supplied, transient) -> bank fund account, mode IMPS.
    Returns (fund_account_id, mode). Reuses stored fund account when the
    instrument is unchanged."""
    profile = payout.provider
    if bank and bank.get("account_number"):
        acct = re.sub(r"\s", "", str(bank["account_number"]))
        ifsc = str(bank.get("ifsc") or profile.bank_ifsc or "").strip().upper()
        holder = str(bank.get("holder") or profile.bank_holder_name
                     or profile.display_name or "FastFix Worker").strip()
        if not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", ifsc):
            raise RazorpayXError("Valid IFSC is required for bank payout", 400)
        instrument = f"bank:{acct[-4:]}:{ifsc}"
        payload = {"contact_id": ensure_contact(profile),
                   "account_type": "bank_account",
                   "bank_account": {"name": holder[:100], "ifsc": ifsc,
                                    "account_number": acct}}
        mode = "IMPS"
        last4 = acct[-4:]
    else:
        vpa = (payout.upi_id or profile.upi_id or "").strip()
        if "@" not in vpa:
            raise RazorpayXError(
                "Worker UPI ID is missing. Add UPI ID or pay manually (UTR).",
                400)
        instrument = f"vpa:{vpa.lower()}"
        payload = {"contact_id": ensure_contact(profile),
                   "account_type": "vpa", "vpa": {"address": vpa}}
        mode = "UPI"
        last4 = ""
    if (profile.razorpay_fund_account_id
            and profile.razorpay_fund_instrument == instrument):
        return profile.razorpay_fund_account_id, mode
    _, body = _api("POST", "/fund_accounts", payload)
    fund_id = str(body.get("id") or "")
    if not fund_id:
        raise RazorpayXError("RazorpayX fund account creation failed", 502)
    profile.razorpay_fund_account_id = fund_id
    profile.razorpay_fund_instrument = instrument[:120]
    fields = ["razorpay_fund_account_id", "razorpay_fund_instrument"]
    if last4 and profile.bank_account_last4 != last4:
        profile.bank_account_last4 = last4
        fields.append("bank_account_last4")
    profile.save(update_fields=fields)
    return fund_id, mode


@transaction.atomic
def start_payout(payout, bank=None):
    """Contact + fund account + payout. Idempotent per payout request."""
    from .models import PayoutRequest
    payout = PayoutRequest.objects.select_for_update().get(pk=payout.pk)
    if payout.status == "paid":
        return payout
    if payout.status == "processing" and payout.razorpay_payout_id:
        return payout  # double-tap: never send twice
    if not payouts_configured():
        raise RazorpayXError(
            "RazorpayX Payouts not activated. Activate RazorpayX, fund the "
            "account, set RAZORPAYX_PAYOUTS=1 and RAZORPAYX_ACCOUNT_NUMBER "
            "in Render, or pay via Cashfree / manually and Mark paid (UTR).",
            503)
    if payout.amount <= 0:
        raise RazorpayXError("Payout amount must be above ₹0", 400)
    fund_id, mode = ensure_fund_account(payout, bank=bank)
    _, body = _api("POST", "/payouts", {
        "account_number": account_number(),
        "fund_account_id": fund_id,
        "amount": int((payout.amount * 100).to_integral_value()),
        "currency": "INR",
        "mode": mode,
        "purpose": "payout",
        "queue_if_low_balance": True,
        "reference_id": f"FFPAYOUT_{payout.pk}",
        "narration": f"FastFix payout {payout.pk}",
    }, idempotency_key=f"ff-payout-{payout.pk}")
    payout.method = "razorpayx"
    payout.razorpay_payout_id = str(body.get("id") or "")
    payout.razorpay_status = str(body.get("status") or "queued")
    payout.status = "processing"
    payout.save(update_fields=["method", "razorpay_payout_id",
                               "razorpay_status", "status", "updated_at"])
    return apply_payout_status(payout, body)


def apply_payout_status(payout, body):
    """processed -> paid (+UTR). failed/reversed/cancelled -> back to
    requested for retry/manual (hold stays, no double credit)."""
    status = str(body.get("status") or "").lower()
    if status:
        payout.razorpay_status = status
    if body.get("id"):
        payout.razorpay_payout_id = str(body["id"])
    utr = str(body.get("utr") or "")
    if status == "processed":
        payout.status = "paid"
        if utr:
            payout.utr = utr[:40]
    elif status in ("failed", "reversed", "cancelled", "rejected"):
        payout.status = "requested"
        payout.razorpay_payout_id = ""  # fresh attempt allowed
        payout.note = (f"RazorpayX payout {status}: "
                       f"{body.get('status_details', {}).get('description', '') if isinstance(body.get('status_details'), dict) else ''}")[:200]
    payout.save(update_fields=["razorpay_status", "razorpay_payout_id",
                               "status", "utr", "note", "updated_at"])
    return payout


def refresh_payout(payout):
    if not payout.razorpay_payout_id:
        return payout
    _, body = _api("GET", f"/payouts/{payout.razorpay_payout_id}")
    return apply_payout_status(payout, body)
