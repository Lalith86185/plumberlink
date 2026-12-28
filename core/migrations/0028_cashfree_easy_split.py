from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0027_cashfree_payment")]
    operations = [
        migrations.AddField("providerprofile", "cashfree_vendor_id",
            models.CharField(blank=True, db_index=True, max_length=80)),
        migrations.AddField("providerprofile", "cashfree_vendor_status",
            models.CharField(choices=[("not_created", "Not created"),
                ("pending", "Pending activation"), ("active", "Active"),
                ("failed", "Failed")], default="not_created", max_length=20)),
        migrations.AddField("providerprofile", "cashfree_vendor_created_at",
            models.DateTimeField(blank=True, null=True)),
        migrations.AddField("providerprofile", "cashfree_vendor_error",
            models.CharField(blank=True, max_length=255)),
        migrations.AddField("paymenttransaction", "split_status",
            models.CharField(choices=[("none", "No split"),
                ("pending", "Split pending settlement"),
                ("settled", "Settled to worker bank"),
                ("failed", "Split failed")], default="none", max_length=12)),
        migrations.AddField("paymenttransaction", "vendor_id",
            models.CharField(blank=True, max_length=80)),
        migrations.AddField("paymenttransaction", "settlement_id",
            models.CharField(blank=True, max_length=120)),
        migrations.AddField("paymenttransaction", "settlement_utr",
            models.CharField(blank=True, max_length=60)),
        migrations.AddField("paymenttransaction", "settled_at",
            models.DateTimeField(blank=True, null=True)),
    ]
