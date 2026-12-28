import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE","plumberlink.settings")
import django; django.setup()
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client
from decimal import Decimal
from core.models import *
settings.ALLOWED_HOSTS.append("testserver")
passed=[]
def check(n,c,d=""):
    passed.append(bool(c)); print(("PASS " if c else "FAIL ")+n, d if not c else "")
User.objects.filter(username__startswith="canceltest_").delete()
admin=User.objects.create_user("canceltest_admin",password="x12345678",is_staff=True,is_superuser=True)
support=User.objects.create_user("canceltest_support",password="x12345678",is_staff=True)
AdminRole.objects.create(user=support,role="support")
fin=User.objects.create_user("canceltest_fin",password="x12345678",is_staff=True)
AdminRole.objects.create(user=fin,role="finance")
wu=User.objects.create_user("canceltest_worker",password="x12345678")
worker=ProviderProfile.objects.create(user=wu,display_name="Cancel Worker",phone="9000033333",is_approved=True,is_available=True)
from core.admin_api import make_admin_token
def H(u): return {"HTTP_AUTHORIZATION":f"Bearer {make_admin_token(u)}"}
c=Client()
def mk(status="accepted",paid=False):
    b=Booking.objects.create(provider=worker,customer_name="Cust",customer_phone="9000044444",status=status,quoted_amount=Decimal("479"),final_amount=Decimal("479") if paid else None,payment_method="online" if paid else "",payment_status="paid" if paid else "unpaid",start_code="1234")
    if paid:
        PaymentTransaction.objects.create(purpose="online_job",booking=b,provider=worker,amount=Decimal("479"),status="paid",order_id=f"CF-{b.ref_code}",gateway="cashfree",is_test=True)
        WalletEntry.objects.create(provider=worker,booking=b,entry_type="earning",amount=Decimal("383.20"))
    return b
def cancel(u,b,reason="Customer wants to cancel"):
    return c.post(f"/api/v1/admin/bookings/{b.ref_code}/action/",data=json.dumps({"action":"cancel","reason":reason}),content_type="application/json",**H(u))
b1=mk(); WalletEntry.objects.create(provider=worker,booking=b1,entry_type="commission",amount=Decimal("-95.80"))
r=cancel(support,b1); b1.refresh_from_db()
check("support cancel ok",r.status_code==200 and b1.status=="cancelled",r.content.decode()[:200])
check("reason/by/at saved",b1.cancel_reason=="Customer wants to cancel" and b1.cancelled_by=="canceltest_support" and b1.cancelled_at)
check("start code cleared",b1.start_code=="")
check("no dues net zero",sum(e.amount for e in WalletEntry.objects.filter(booking=b1))==0)
check("customer+worker notified",Notification.objects.filter(booking_ref=b1.ref_code).count()==2)
check("audit",AdminAuditLog.objects.filter(action="booking_cancel",target_id=b1.ref_code).exists())
r=cancel(admin,b1); check("double cancel idempotent",r.status_code==200 and WalletEntry.objects.filter(booking=b1,entry_type="cancel_reversal").count()==1)
b2=mk(paid=True); r=cancel(admin,b2); b2.refresh_from_db()
check("paid cancel refund_due",r.json().get("refund_due") is True and b2.payment_status=="refund_due")
check("refund txn created",PaymentTransaction.objects.filter(booking=b2,purpose="refund",amount=Decimal("479")).count()==1)
check("earning reversed",sum(e.amount for e in WalletEntry.objects.filter(booking=b2))==0)
b3=mk(status="completed"); r=cancel(admin,b3); check("completed cannot cancel",r.status_code==400)
b4=mk(); r=cancel(fin,b4); check("finance cannot cancel",r.status_code==403)
r=c.post(f"/api/v1/admin/bookings/{b4.ref_code}/action/",data=json.dumps({"action":"status","status":"cancelled"}),content_type="application/json",**H(admin))
check("status dropdown bypass blocked",r.status_code==400)
print(f"{sum(passed)}/{len(passed)} PASS")
