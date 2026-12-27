from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0020_upi_payment_utr")]
    operations = [
        migrations.AddField(
            model_name="booking",
            name="start_code",
            field=models.CharField(blank=True, default="", max_length=4),
        ),
        migrations.AlterField(
            model_name="booking",
            name="status",
            field=models.CharField(
                choices=[
                    ("requested", "Requested"),
                    ("accepted", "Accepted"),
                    ("on_the_way", "On the way"),
                    ("reached", "Reached location"),
                    ("in_progress", "Service started"),
                    ("rejected", "Rejected"),
                    ("completed", "Completed"),
                    ("cancelled", "Cancelled"),
                ],
                default="requested",
                max_length=12,
            ),
        ),
    ]
