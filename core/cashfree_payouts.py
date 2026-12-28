"""Cashfree Payouts v2: admin pays worker withdrawal via UPI transfer.

Gate: CASHFREE_PAYOUTS=1 (+ keys). Keys: CASHFREE_PAYOUT_APP_ID /
CASHFREE_PAYOUT_SECRET_KEY, falling back to the PG keys
CASHFREE_APP_ID / CASHFREE_SECRET_KEY. Env: CASHFREE_ENV sandbox|production.
Cashfree transfer minimum is Rs.1 — smaller payouts (e.g. Rs.0.60) stay
manual UTR. Paid is marked ONLY from a fetched transfer status SUCCESS
(poll or webhook-triggered fetch), never from the webhook body alone.
Full bank account numbers are not stored (last4 only), so transfers go
to the worker UPI ID on the payout request.
"""
import json
import os
import re
import urllib.error
import urllib.request
from decimal import Decimal

from django.db import transaction

from .cashfree import CashfreeError, cashfree_env

HOSTS = {"sandbox": "https://sandbox.cashfree.com/payout",
         "production": "https://api.cashfree.com/payout"}
API_VERSION = "2024-01-01"
MIN_TRANSFER = Decimal("1")


def payouts_enabled():
    return os.environ.get("CASHFREE_PAYOUTS", "").strip() in ("1", "true", "yes")


def _keys():
    app = (os.environ.get("CASHFREE_PAYOUT_APP_ID", "").strip()
           or os.environ.get("CASHFREE_APP_ID", "").strip())
    secret = (os.environ.get("CASHFREE_PAYOUT_SECRET_KEY", "").strip()
              or os.environ.get("CASHFREE_SECRET_KEY", "").strip())
    return app, secret


def payouts_configured():
    app, secret = _keys()
    return payouts_enabled() and bool(app and secret)


def _api(method, path, payload=None):
    app, secret = _keys()
    headers = {"x-client-id": app, "x-client-secret": secret,
               "x-api-version": API_VERSION, "Content-Type": "application/json"}
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(HOSTS[cashfree_env()] + path, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except Exception:
            body = {}
        raise CashfreeError(body.get("message") or f"Cashfree Payouts HTTP {e.code}",
                            e.code)
    except Exception as e:
        raise CashfreeError(f"Cashfree Payouts unreachable: {e}", 502)


def beneficiary_id_for(profile):
    return f"ff_worker_{profile.pk}"


def ensure_beneficiary(payout):
    """Create beneficiary (UPI VPA) if needed; already-exists is fine."""
    profile = payout.provider
    bene_id = beneficiary_id_for(profile)
    name = re.sub(r"[^A-Za-z ]", "", profile.bank_holder_name
                  or profile.display_name or "FastFix Worker").strip() or "FastFix Worker"
    payload = {
        "beneficiary_id": bene_id,
        "beneficiary_name": name[:100],
        "beneficiary_instrument_details": {"vpa": payout.upi_id},
        "beneficiary_contact_details": {
            "beneficiary_phone": re.sub(r"\D", "", profile.phone or "")[-10:],
            "beneficiary_email": profile.email or "",
        },
    }
    try:
        _api("POST", "/beneficiary", payload)
    except CashfreeError as e:
        if e.status not in (409,) and "already" not in str(e).lower():
            raise
    return bene_id


@transaction.atomic
def start_transfer(payout):
    """Beneficiary + transfer. Returns payout. Raises CashfreeError."""
    from .models import PayoutRequest
    payout = PayoutRequest.objects.select_for_update().get(pk=payout.pk)
    if payout.status == "paid":
        return payout
    if payout.status == "processing" and payout.transfer_id:
        return payout  # double-tap: never send twice
    if not payouts_configured():
        raise CashfreeError(
            "Cashfree Payouts not activated. Set CASHFREE_PAYOUTS=1 in Render "
            "after Cashfree approves Payouts, or pay manually and Mark paid (UTR).",
            503)
    if payout.amount < MIN_TRANSFER:
        raise CashfreeError(
            f"Cashfree transfer minimum is ₹1. Pay ₹{payout.amount} manually "
            "via UPI and Mark paid (UTR).", 400)
    bene_id = ensure_beneficiary(payout)
    transfer_id = payout.transfer_id or f"FFPAYOUT_{payout.pk}"
    _, body = _api("POST", "/transfers", {
        "transfer_id": transfer_id,
        "transfer_amount": float(payout.amount),
        "transfer_currency": "INR",
        "transfer_mode": "upi",
        "beneficiary_details": {"beneficiary_id": bene_id},
        "transfer_remarks": f"FastFix payout {payout.pk}",
    })
    payout.method = "cashfree"
    payout.beneficiary_id = bene_id
    payout.transfer_id = transfer_id
    payout.cf_transfer_id = str(body.get("cf_transfer_id") or "")
    payout.cf_status = str(body.get("status") or body.get("status_code") or "RECEIVED")
    payout.status = "processing"
    payout.save(update_fields=["method", "beneficiary_id", "transfer_id",
                               "cf_transfer_id", "cf_status", "status",
                               "updated_at"])
    return apply_transfer_status(payout, body)


def apply_transfer_status(payout, body):
    """SUCCESS -> paid (+UTR if present). FAILED/REVERSED -> back to
    requested for manual/retry (hold stays, no double credit)."""
    status = str(body.get("status") or body.get("status_code") or "").upper()
    if status:
        payout.cf_status = status
    if body.get("cf_transfer_id"):
        payout.cf_transfer_id = str(body["cf_transfer_id"])
    utr = str(body.get("transfer_utr") or body.get("utr")
              or body.get("bank_reference") or "")
    if status in ("SUCCESS", "COMPLETED"):
        payout.status = "paid"
        if utr:
            payout.utr = utr[:40]
    elif status in ("FAILED", "REVERSED", "REJECTED"):
        payout.status = "requested"
        payout.transfer_id = ""  # allow a fresh transfer attempt
        payout.note = (f"Cashfree transfer {status}: "
                       f"{body.get('status_description') or ''}")[:200]
    payout.save(update_fields=["cf_status", "cf_transfer_id", "status", "utr",
                               "transfer_id", "note", "updated_at"])
    return payout


def refresh_transfer(payout):
    if not payout.transfer_id:
        return payout
    _, body = _api("GET", f"/transfers?transfer_id={payout.transfer_id}")
    # Status API may wrap in data/list depending on version.
    if isinstance(body.get("data"), dict):
        body = body["data"]
    elif isinstance(body.get("data"), list) and body["data"]:
        body = body["data"][0]
    return apply_transfer_status(payout, body)
