from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0031_cashfree_payouts")]
    operations = [
        migrations.AddField(model_name="providerprofile",
            name="razorpay_contact_id",
            field=models.CharField(blank=True, max_length=60)),
        migrations.AddField(model_name="providerprofile",
            name="razorpay_fund_account_id",
            field=models.CharField(blank=True, max_length=60)),
        migrations.AddField(model_name="providerprofile",
            name="razorpay_fund_instrument",
            field=models.CharField(blank=True, max_length=120)),
        migrations.AddField(model_name="payoutrequest",
            name="razorpay_payout_id",
            field=models.CharField(blank=True, db_index=True, max_length=60)),
        migrations.AddField(model_name="payoutrequest",
            name="razorpay_status",
            field=models.CharField(blank=True, max_length=40)),
    ]
