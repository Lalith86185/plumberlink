from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0021_booking_start_code")]
    operations = [
        migrations.AddField(
            model_name="booking",
            name="quoted_amount",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
    ]
