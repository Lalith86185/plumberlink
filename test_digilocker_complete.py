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
    r=Client().post("/api/v1/provider/digilocker/complete/",data='{"session_id":"sess1","phone":"9876543210","display_name":"Test Worker","work":["electrician"]}',content_type="application/json")
print(r.status_code,r.content.decode())
assert r.status_code==201
p=ProviderProfile.objects.get(phone="9876543210")
assert not p.is_approved and p.aadhaar_verified and p.aadhaar_last4=="9012" and p.pan_verified and p.pan_last4=="234F" and p.digilocker_reference=="sess1"
print("PASS pending worker",p.id,p.display_name)
