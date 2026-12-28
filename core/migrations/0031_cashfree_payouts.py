from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0030_wallet_entry_type_widen")]
    operations = [
        migrations.AlterField(model_name="payoutrequest", name="status",
            field=models.CharField(choices=[("requested", "Requested"),
                ("processing", "Processing"), ("paid", "Paid"),
                ("rejected", "Rejected")], default="requested", max_length=12)),
        migrations.AddField(model_name="payoutrequest", name="method",
            field=models.CharField(blank=True, default="manual", max_length=10)),
        migrations.AddField(model_name="payoutrequest", name="beneficiary_id",
            field=models.CharField(blank=True, max_length=50)),
        migrations.AddField(model_name="payoutrequest", name="transfer_id",
            field=models.CharField(blank=True, max_length=40)),
        migrations.AddField(model_name="payoutrequest", name="cf_transfer_id",
            field=models.CharField(blank=True, max_length=60)),
        migrations.AddField(model_name="payoutrequest", name="cf_status",
            field=models.CharField(blank=True, max_length=40)),
    ]
