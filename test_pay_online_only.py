"""Pay Online only: pro Cashfree QR checkout, paid completes job, cash blocked.
Run: DATABASE_URL=sqlite:////tmp/x.db python test_pay_online_only.py"""
import json, os, time
from decimal import Decimal
from unittest import mock
os.environ.setdefault("DJANGO_SETTINGS_MODULE","plumberlink.settings")
os.environ["CASHFREE_APP_ID"]="test-app"; os.environ["CASHFREE_SECRET_KEY"]="test-secret"; os.environ["CASHFREE_ENV"]="sandbox"
import django; django.setup()
from django.contrib.auth.models import User
from django.test import Client
from core import cashfree
from core.models import Booking, PaymentTransaction, ProviderProfile, Service, ServiceCategory, WalletEntry
passed=failed=0
def check(n,c,x=""):
    global passed,failed
    print(("PASS " if c else "FAIL ")+n, "" if c else x); passed+=bool(c); failed+=not c
RUN=str(int(time.time()))
cat,_=ServiceCategory.objects.get_or_create(slug="potest",defaults={"name":"POTest"})
svc,_=Service.objects.get_or_create(category=cat,name="PO job",defaults={"base_price":Decimal("479")})
wu=User.objects.create_user(f"po_worker_{RUN}",password="x")
worker=ProviderProfile.objects.create(user=wu,display_name="PO Worker",phone="9000000021",is_approved=True)
b=Booking.objects.create(provider=worker,customer_name="Cust",customer_phone="9000000022",service=svc,status="in_progress",quoted_amount=Decimal("479"))
c=Client(HTTP_HOST="localhost"); c.force_login(wu)
# cash completion blocked
r=c.post(f"/api/v1/provider/bookings/{b.ref_code}/status/",data=json.dumps({"status":"completed","payment_method":"cash"}),content_type="application/json")
b.refresh_from_db(); check("cash complete blocked 403",r.status_code==403 and b.status=="in_progress",str(r.status_code))
created={}
def fake_api(method,path,payload=None):
    if method=="POST" and path=="/orders":
        created.update(payload); return 200,{"payment_session_id":"sess_po","order_id":payload["order_id"]}
    return 200,{"order_status":"PAID","order_amount":479.0}
with mock.patch.object(cashfree,"_api",fake_api):
    r=c.post(f"/api/v1/provider/bookings/{b.ref_code}/cashfree/order/",data="{}",content_type="application/json")
    check("pro order 200 session",r.status_code==200 and r.json().get("payment_session_id")=="sess_po",r.content[:200])
    oid=r.json()["order_id"]
    r2=c.post(f"/api/v1/provider/bookings/{b.ref_code}/cashfree/order/",data="{}",content_type="application/json")
    check("double tap same order",r2.json()["order_id"]==oid)
    check("amount 479",created.get("order_amount")==479.0,str(created))
    r=c.post(f"/api/v1/provider/bookings/{b.ref_code}/cashfree/verify/",data=json.dumps({"order_id":oid}),content_type="application/json")
    b.refresh_from_db()
    check("verify paid",r.json().get("status")=="paid",r.content[:200])
    check("paid completes job",b.status=="completed" and b.payment_status=="paid" and b.payment_method=="online",f"{b.status} {b.payment_status}")
    check("earning wallet 80%",WalletEntry.objects.filter(booking=b,entry_type="online_earning",amount=Decimal("383.20")).exists())
    r=c.post(f"/api/v1/provider/bookings/{b.ref_code}/cashfree/verify/",data=json.dumps({"order_id":oid}),content_type="application/json")
    check("repeat verify duplicate no double",r.json().get("duplicate") is True and WalletEntry.objects.filter(booking=b,entry_type="online_earning").count()==1)
# other worker cannot
ou=User.objects.create_user(f"po_other_{RUN}",password="x"); ProviderProfile.objects.create(user=ou,display_name="Other",phone="9000000023",is_approved=True)
oc=Client(HTTP_HOST="localhost"); oc.force_login(ou)
r=oc.post(f"/api/v1/provider/bookings/{b.ref_code}/cashfree/order/",data="{}",content_type="application/json")
check("other worker 404",r.status_code==404,str(r.status_code))
print(f"{passed}/{passed+failed} PASS"); raise SystemExit(1 if failed else 0)
