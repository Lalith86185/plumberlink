from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("core", "0029_booking_admin_cancel")]
    operations = [migrations.AlterField(model_name="walletentry", name="entry_type",
        field=models.CharField(max_length=64))]
