import json,os,time
from decimal import Decimal
os.environ.setdefault("DJANGO_SETTINGS_MODULE","plumberlink.settings")
import django; django.setup()
from django.contrib.auth.models import User
from django.test import Client
from core.models import Booking,ProviderProfile,Service,ServiceCategory,WalletEntry
passed=failed=0
def check(n,c,x=""):
 global passed,failed; print(("PASS " if c else "FAIL ")+n,"" if c else x); passed+=bool(c); failed+=not c
RUN=str(int(time.time()))
cat,_=ServiceCategory.objects.get_or_create(slug="cashtest",defaults={"name":"CashTest"})
svc,_=Service.objects.get_or_create(category=cat,name="Cash job",defaults={"base_price":Decimal("479")})
wu=User.objects.create_user(f"cash_worker_{RUN}",password="x12345678")
worker=ProviderProfile.objects.create(user=wu,display_name="Cash Worker",phone="9000000031",is_approved=True)
c=Client(HTTP_HOST="localhost"); c.force_login(wu)
b=Booking.objects.create(provider=worker,customer_name="Cust",customer_phone="9000000032",service=svc,status="in_progress",quoted_amount=Decimal("479"))
r=c.post(f"/api/v1/provider/bookings/{b.ref_code}/status/",data=json.dumps({"status":"completed"}),content_type="application/json")
check("unpaid no method 403",r.status_code==403,str(r.status_code))
r=c.post(f"/api/v1/provider/bookings/{b.ref_code}/status/",data=json.dumps({"status":"completed","payment_method":"cash"}),content_type="application/json")
b.refresh_from_db()
check("cash complete 200",r.status_code==200 and b.status=="completed" and b.payment_method=="cash" and b.payment_status=="paid",f"{r.status_code} {b.status} {b.payment_method}")
check("dues -95.80",WalletEntry.objects.filter(booking=b,entry_type="cash_commission",amount=Decimal("-95.80")).exists(),str(list(WalletEntry.objects.filter(booking=b).values())))
print(f"{passed}/{passed+failed} PASS"); raise SystemExit(1 if failed else 0)
