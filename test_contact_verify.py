import os, json, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plumberlink.settings")
django.setup()
from unittest.mock import patch
from django.test import Client, override_settings
from django.conf import settings
from django.core import mail
settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ['testserver']
from core.models import ProviderProfile, ServiceCategory, Service
from core import api

cat, _ = ServiceCategory.objects.get_or_create(
    slug="electrician", defaults={"name": "Electrician"})
Service.objects.get_or_create(
    slug="test-svc", defaults={"name": "Test", "category": cat,
                               "base_price": 100})
c = Client()
J = "application/json"

# 1. Email send without SMTP -> 503, never fake
with override_settings(EMAIL_HOST=""):
    r = c.post("/api/v1/provider/verify-email/send/",
               data=json.dumps({"email": "w1@example.com"}), content_type=J)
assert r.status_code == 503, r.content

# 2. Email OTP send+confirm with locmem backend
with override_settings(
        EMAIL_HOST="smtp.example.com",
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="FastFix <no-reply@fast-fix.in>"):
    r = c.post("/api/v1/provider/verify-email/send/",
               data=json.dumps({"email": "W1@Example.com"}), content_type=J)
    assert r.status_code == 200, r.content
    vid = r.json()["verification_id"]
    code = mail.outbox[-1].body.split("code is ")[1][:6]
    r = c.post("/api/v1/provider/verify-email/confirm/",
               data=json.dumps({"email": "w1@example.com", "code": "000000"
                                if code != "000000" else "111111",
                                "verification_id": vid}), content_type=J)
    assert r.status_code == 401, r.content
    r = c.post("/api/v1/provider/verify-email/confirm/",
               data=json.dumps({"email": "w1@example.com", "code": code,
                                "verification_id": vid}), content_type=J)
    assert r.status_code == 200, r.content
    email_token = r.json()["email_verification_token"]

# 3. Phone verify via mocked MSG91
with patch.object(api, "_msg91_verify_token", return_value=(True, None)):
    r = c.post("/api/v1/provider/verify-phone/",
               data=json.dumps({"phone": "9876501234",
                                "access_token": "tok"}), content_type=J)
assert r.status_code == 200, r.content
phone_token = r.json()["phone_verification_token"]

# 4. Register without tokens -> blocked
base = {"display_name": "Worker One", "username": "pro_9876501234",
        "password": "OtpOnly_x9K2mQ7z", "phone": "9876501234",
        "email": "w1@example.com", "work": ["electrician"],
        "aadhaar_last4": "1234", "digilocker_consent": "true"}
r = c.post("/api/v1/provider/register/", data=json.dumps(base),
           content_type=J)
assert r.status_code == 400, r.content

# 5. Register with tokens -> 201, verified flags set
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {**base, "phone_verification_token": phone_token,
     "email_verification_token": email_token}), content_type=J)
assert r.status_code == 201, r.content
p = ProviderProfile.objects.get(phone="9876501234")
assert p.phone_verified and p.email_verified and p.email == "w1@example.com"

# 6. Duplicate phone register -> 409 already registered
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {**base, "email": "other@example.com",
     "phone_verification_token": phone_token,
     "email_verification_token": api._make_contact_token(
         "email", "other@example.com")}), content_type=J)
assert r.status_code == 409 and b"already registered" in r.content, r.content

# 7. Duplicate email register (new phone) -> 409
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {**base, "phone": "9876501235", "username": "pro_9876501235",
     "phone_verification_token": api._make_contact_token(
         "phone", "9876501235"),
     "email_verification_token": email_token}), content_type=J)
assert r.status_code == 409 and b"already registered" in r.content, r.content

# 8. Verify endpoints also block duplicates early
with patch.object(api, "_msg91_verify_token", return_value=(True, None)):
    r = c.post("/api/v1/provider/verify-phone/",
               data=json.dumps({"phone": "9876501234",
                                "access_token": "tok"}), content_type=J)
assert r.status_code == 409, r.content

# 9. DigiLocker complete: new worker with tokens ok; second session
#    same phone -> already registered; same session retry idempotent
def fake_get(key, token, path):
    if path.endswith("/status"):
        return {"data": {"status": "succeeded"}}
    return {"data": {"name": "Worker Two"}}
payload = {"session_id": "sessA", "phone": "9876501236",
           "display_name": "Worker Two", "work": ["electrician"],
           "email": "w2@example.com",
           "phone_verification_token": api._make_contact_token(
               "phone", "9876501236"),
           "email_verification_token": api._make_contact_token(
               "email", "w2@example.com")}
with patch.object(api, "_sandbox_token",
                  return_value=("key_live_x", "tok", None)), \
     patch.object(api, "_sandbox_get", side_effect=fake_get):
    r = c.post("/api/v1/provider/digilocker/complete/",
               data=json.dumps(payload), content_type=J)
    assert r.status_code == 201, r.content
    r = c.post("/api/v1/provider/digilocker/complete/",
               data=json.dumps(payload), content_type=J)
    assert r.status_code == 201, r.content  # same session retry
    r = c.post("/api/v1/provider/digilocker/complete/",
               data=json.dumps({**payload, "session_id": "sessB"}),
               content_type=J)
    assert r.status_code == 409 and b"already registered" in r.content, \
        r.content
    # duplicate email, different phone
    r = c.post("/api/v1/provider/digilocker/complete/",
               data=json.dumps(
                   {**payload, "session_id": "sessC",
                    "phone": "9876501237",
                    "phone_verification_token": api._make_contact_token(
                        "phone", "9876501237")}), content_type=J)
    assert r.status_code == 409, r.content


# 10. Email verify via MSG91 widget (mocked verifyAccessToken bound to email)
with patch.object(api, "_msg91_verify_token", return_value=(True, None)) as m:
    r = c.post("/api/v1/provider/verify-email/msg91/",
               data=json.dumps({"email": "W3@Example.com",
                                "access_token": "tok"}), content_type=J)
    assert r.status_code == 200, r.content
    assert r.json()["email_verification_token"]
    assert m.call_args.kwargs.get("email") == "w3@example.com", m.call_args
# duplicate email via MSG91 path -> 409
with patch.object(api, "_msg91_verify_token", return_value=(True, None)):
    r = c.post("/api/v1/provider/verify-email/msg91/",
               data=json.dumps({"email": "w1@example.com",
                                "access_token": "tok"}), content_type=J)
    assert r.status_code == 409, r.content
# identifier mismatch logic: message field carries email
import os as _os
_os.environ["MSG91_AUTHKEY"] = "testkey"
class _Resp:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self): return json.dumps(
        {"type": "success", "message": "W3@Example.com"}).encode()
with patch("urllib.request.urlopen", return_value=_Resp()):
    ok, err = api._msg91_verify_token("tok", "", email="w3@example.com")
    assert ok, err
    ok, err = api._msg91_verify_token("tok", "", email="other@example.com")
    assert not ok and err.status_code == 401
print("PASS contact verification + duplicate blocks + MSG91 email")

# 11. Phone-only: register with NO email and NO email token -> 201
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {"display_name": "Worker Four", "username": "pro_9876501238",
     "password": "OtpOnly_x9K2mQ7z", "phone": "9876501238",
     "work": ["electrician"], "aadhaar_last4": "1234",
     "digilocker_consent": "true",
     "phone_verification_token": api._make_contact_token(
         "phone", "9876501238")}), content_type=J)
assert r.status_code == 201, r.content
p4 = ProviderProfile.objects.get(phone="9876501238")
assert p4.phone_verified and not p4.email and not p4.email_verified
# second no-email worker also ok (NULL email, no unique clash)
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {"display_name": "Worker Five", "username": "pro_9876501239",
     "password": "OtpOnly_x9K2mQ7z", "phone": "9876501239",
     "work": ["electrician"], "aadhaar_last4": "1234",
     "digilocker_consent": "true",
     "phone_verification_token": api._make_contact_token(
         "phone", "9876501239")}), content_type=J)
assert r.status_code == 201, r.content
# email given but unverified -> ok, stored unverified; dup email still 409
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {"display_name": "Worker Six", "username": "pro_9876501240",
     "password": "OtpOnly_x9K2mQ7z", "phone": "9876501240",
     "email": "w6@example.com",
     "work": ["electrician"], "aadhaar_last4": "1234",
     "digilocker_consent": "true",
     "phone_verification_token": api._make_contact_token(
         "phone", "9876501240")}), content_type=J)
assert r.status_code == 201, r.content
p6 = ProviderProfile.objects.get(phone="9876501240")
assert p6.email == "w6@example.com" and not p6.email_verified
r = c.post("/api/v1/provider/register/", data=json.dumps(
    {"display_name": "Worker Seven", "username": "pro_9876501241",
     "password": "OtpOnly_x9K2mQ7z", "phone": "9876501241",
     "email": "w6@example.com",
     "work": ["electrician"], "aadhaar_last4": "1234",
     "digilocker_consent": "true",
     "phone_verification_token": api._make_contact_token(
         "phone", "9876501241")}), content_type=J)
assert r.status_code == 409, r.content

# 12. DigiLocker complete phone-only: no email, no email token -> 201
payload2 = {"session_id": "sessD", "phone": "9876501242",
            "display_name": "Worker Eight", "work": ["electrician"],
            "phone_verification_token": api._make_contact_token(
                "phone", "9876501242")}
with patch.object(api, "_sandbox_token",
                  return_value=("key_live_x", "tok", None)), \
     patch.object(api, "_sandbox_get", side_effect=fake_get):
    r = c.post("/api/v1/provider/digilocker/complete/",
               data=json.dumps(payload2), content_type=J)
    assert r.status_code == 201, r.content
p8 = ProviderProfile.objects.get(phone="9876501242")
assert p8.phone_verified and not p8.email and p8.aadhaar_verified
print("PHONE-ONLY TESTS PASS")
