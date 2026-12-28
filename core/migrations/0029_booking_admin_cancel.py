from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0028_cashfree_easy_split")]
    operations = [
        migrations.AddField("booking", "cancel_reason",
            models.CharField(blank=True, max_length=255)),
        migrations.AddField("booking", "cancelled_at",
            models.DateTimeField(blank=True, null=True)),
        migrations.AddField("booking", "cancelled_by",
            models.CharField(blank=True, max_length=120)),
        migrations.AlterField("booking", "payment_status",
            models.CharField(choices=[("unpaid", "Unpaid"), ("pending", "Pending"),
                ("paid", "Paid"), ("refund_due", "Refund due")],
                default="unpaid", max_length=12)),
    ]
