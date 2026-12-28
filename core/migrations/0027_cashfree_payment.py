from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0025_provider_contact_unique")]

    operations = [
        migrations.AddField(
            model_name="paymenttransaction", name="gateway",
            field=models.CharField(default="upi", max_length=20)),
        migrations.AddField(
            model_name="paymenttransaction", name="payment_session_id",
            field=models.CharField(blank=True, max_length=200)),
        migrations.AddField(
            model_name="paymenttransaction", name="worker_amount",
            field=models.DecimalField(blank=True, decimal_places=2,
                                      max_digits=10, null=True)),
        migrations.AddField(
            model_name="paymenttransaction", name="commission_amount",
            field=models.DecimalField(blank=True, decimal_places=2,
                                      max_digits=10, null=True)),
    ]
