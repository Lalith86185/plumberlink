import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE","plumberlink.settings")
django.setup()
from unittest.mock import patch
from django.test import Client, override_settings
from django.conf import settings
settings.ALLOWED_HOSTS=list(settings.ALLOWED_HOSTS)+['testserver']
from core.models import ProviderProfile, ServiceCategory, Service
from core import api
# extraction unit
k=api._extract_kyc({"data":{"name":"Test Worker","dob":"2000-01-02","aadhaar_number":"1234 5678 9012","pan":"ABCDE1234F"}})
assert k=={"name":"Test Worker","dob":"2000-01-02","aadhaar_last4":"9012","pan_last4":"234F"},k
k2=api._extract_kyc('<Certificate><IssuedTo><Person name="Xml Name" dob="01/02/2000" uid="999988887777"/></IssuedTo></Certificate> ABCDE1234F')
assert k2["aadhaar_last4"]=="7777" and k2["pan_last4"]=="234F",k2
cat,_=ServiceCategory.objects.get_or_create(slug="electrician",defaults={"name":"Electrician"})
Service.objects.get_or_create(slug="test-svc",defaults={"name":"Test","category":cat,"base_price":100})
def fake_get(key,token,path):
    if path.endswith("/status"): return {"data":{"status":"succeeded"}}
    if path.endswith("/documents/aadhaar"): return {"data":{"name":"Test Worker","dob":"2000-01-02","aadhaar_number":"123456789012"}}
    if path.endswith("/documents/pan"): return {"data":{"pan":"ABCDE1234F"}}
    return {"data":{"name":"Test Worker"}}
with patch.object(api,"_sandbox_token",return_value=("key_live_x","tok",None)), patch.object(api,"_sandbox_get",side_effect=fake_get):
    r=Client().post("/api/v1/provider/digilocker/complete/",data='{"session_id":"sess1","phone":"9876543210","email":"sess1@example.com","phone_verification_token":"'+api._make_contact_token("phone","9876543210")+'","email_verification_token":"'+api._make_contact_token("email","sess1@example.com")+'","display_name":"Test Worker","work":["electrician"]}',content_type="application/json")
print(r.status_code,r.content.decode())
assert r.status_code==201
p=ProviderProfile.objects.get(phone="9876543210")
assert not p.is_approved and p.aadhaar_verified and p.aadhaar_last4=="9012" and p.pan_verified and p.pan_last4=="234F" and p.digilocker_reference=="sess1"
print("PASS pending worker",p.id,p.display_name)

# --- Scenario 2: Sandbox status succeeded but every document fetch fails /
# payload shape differs -> still DigiLocker-verified, reference stored.
def fake_get2(key,token,path):
    if path.endswith("/status"): return {"data":{"status":"succeeded"}}
    raise Exception("document fetch failed")
with patch.object(api,"_sandbox_token",return_value=("key_live_x","tok",None)), patch.object(api,"_sandbox_get",side_effect=fake_get2):
    r=Client().post("/api/v1/provider/digilocker/complete/",data='{"session_id":"sess2","phone":"9876543211","email":"sess2@example.com","phone_verification_token":"'+api._make_contact_token("phone","9876543211")+'","email_verification_token":"'+api._make_contact_token("email","sess2@example.com")+'","display_name":"Worker Two","work":["electrician"],"aadhaar_last4":"5999"}',content_type="application/json")
print(r.status_code,r.content.decode())
assert r.status_code==201
p2=ProviderProfile.objects.get(phone="9876543211")
assert p2.aadhaar_verified and p2.aadhaar_verification_method=="digilocker" and p2.aadhaar_verified_at and p2.digilocker_reference=="sess2" and p2.aadhaar_last4=="5999" and not p2.pan_verified

# --- Scenario 3: pending status must NOT verify (never fake)
def fake_get3(key,token,path):
    return {"data":{"status":"pending"}}
with patch.object(api,"_sandbox_token",return_value=("key_live_x","tok",None)), patch.object(api,"_sandbox_get",side_effect=fake_get3):
    r=Client().post("/api/v1/provider/digilocker/complete/",data='{"session_id":"sess3","phone":"9876543212","display_name":"Worker Three","work":["electrician"]}',content_type="application/json")
assert r.status_code==409, r.content
assert not ProviderProfile.objects.filter(phone="9876543212",aadhaar_verified=True).exists()

# --- Scenario 4: legacy row (reference+last4, not verified) repaired in admin JSON;
# rejected row with reference must NOT be re-verified.
from core import admin_api
p2.aadhaar_verified=False; p2.aadhaar_verified_at=None; p2.save()
wj=admin_api._worker_json(p2)
assert wj["digilocker_reference"]=="sess2" and wj["aadhaar_verified"] and wj["aadhaar_verification_method"]=="digilocker" and wj["aadhaar_verified_at"] and wj["kyc"]["aadhaar"]["verified"] and wj["kyc"]["aadhaar"]["reference"]=="sess2" and wj["kyc"]["aadhaar"]["method"]=="digilocker", wj["kyc"]["aadhaar"]
p2.refresh_from_db(); assert p2.aadhaar_verified
p2.aadhaar_verified=False; p2.aadhaar_rejection_reason="admin rejected"; p2.save()
wj=admin_api._worker_json(p2)
assert not wj["aadhaar_verified"], "rejected worker must stay unverified"
print("PASS success-without-docs verified, pending not verified, legacy repair, rejected stays")
