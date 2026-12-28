import os, time
from decimal import Decimal
from unittest import mock
os.environ.setdefault("DJANGO_SETTINGS_MODULE","plumberlink.settings")
os.environ["CASHFREE_APP_ID"]="test"; os.environ["CASHFREE_SECRET_KEY"]="test-secret"; os.environ["CASHFREE_ENV"]="sandbox"
import django; django.setup()
from django.contrib.auth.models import User
from django.test import Client
from core import cashfree
from core.models import ProviderProfile, WalletEntry, AdminRole
from core.payments import wallet_balance
from core.admin_api import admin_worker_action
from django.test import RequestFactory
import json
RUN=str(int(time.time())); ok=[]
def check(n,c): ok.append(c); print("PASS" if c else "FAIL",n)
wu=User.objects.create_user(f"dues_worker_{RUN}",password="x")
w=ProviderProfile.objects.create(user=wu,display_name="Dues Worker",phone="9000000021",is_approved=True)
WalletEntry.objects.create(provider=w,entry_type="commission_due:test",amount=Decimal("-159.60"),note="test dues")
check("balance -159.60", wallet_balance(w)==Decimal("-159.60"))
def fake_api(method,path,payload=None):
    if method=="POST": return 200,{"payment_session_id":"sess_dues"}
    return 200,{"order_status":"PAID","order_amount":159.60}
with mock.patch.object(cashfree,"_api",fake_api):
    txn,sess=cashfree.create_dues_order(w,Decimal("999"))
    check("dues order capped 159.60", txn.amount==Decimal("159.60") and sess=="sess_dues")
    txn2,sess2=cashfree.create_dues_order(w,Decimal("159.60"))
    check("double tap same order", txn2.pk==txn.pk)
    t,dup,state=cashfree.confirm_cashfree_paid(txn.order_id)
    check("paid clears dues to 0", state=="paid" and wallet_balance(w)==Decimal("0"))
    t,dup,state=cashfree.confirm_cashfree_paid(txn.order_id)
    check("repeat duplicate no double", dup and wallet_balance(w)==Decimal("0"))
# waive
WalletEntry.objects.create(provider=w,entry_type="commission_due:test2",amount=Decimal("-159.60"),note="test dues 2")
owner=User.objects.create_superuser(f"owner_{RUN}","o@test.in","x")
rf=RequestFactory()
def act(user):
    r=rf.post(f"/api/v1/admin/workers/{w.pk}/action/",data=json.dumps({"action":"waive_dues","reason":"test booking"}),content_type="application/json")
    # admin auth via token: monkeypatch require_perm? use header token generation
    from core.admin_api import make_admin_token as make_token
    r.headers={"Authorization":"Bearer "+make_token(user)}
    return admin_worker_action(r,w.pk)
try:
    resp=act(owner); check("waive 200 balance 0", resp.status_code==200 and wallet_balance(w)==Decimal("0"))
    resp=act(owner); check("waive again noop 0", resp.status_code==200 and wallet_balance(w)==Decimal("0"))
except Exception as e:
    check(f"waive exception {e}", False)
print(f"{sum(ok)}/{len(ok)} PASS")
