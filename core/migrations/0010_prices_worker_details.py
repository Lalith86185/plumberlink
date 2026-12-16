from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0009_booking_location")]
    operations = [
        migrations.AddField(model_name="service", name="base_price",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=8, null=True)),
        migrations.AddField(model_name="providerprofile", name="profile_photo",
            field=models.ImageField(blank=True, null=True, upload_to="workers/")),
        migrations.AddField(model_name="providerprofile", name="work_photo_1",
            field=models.ImageField(blank=True, null=True, upload_to="work/",
                help_text="Past work photo e.g. switch board, CCTV, plumbing work")),
        migrations.AddField(model_name="providerprofile", name="work_photo_2",
            field=models.ImageField(blank=True, null=True, upload_to="work/")),
        migrations.AddField(model_name="providerprofile", name="work_photo_3",
            field=models.ImageField(blank=True, null=True, upload_to="work/")),
        migrations.AddField(model_name="providerprofile", name="pan_last4",
            field=models.CharField(blank=True, max_length=4)),
        migrations.AddField(model_name="providerprofile", name="upi_id",
            field=models.CharField(blank=True, help_text="For payouts", max_length=80)),
        migrations.AddField(model_name="providerprofile", name="bank_account_last4",
            field=models.CharField(blank=True, max_length=4)),
        migrations.AddField(model_name="providerprofile", name="address",
            field=models.CharField(blank=True, max_length=255)),
        migrations.AddField(model_name="providerprofile", name="date_of_birth",
            field=models.DateField(blank=True, null=True)),
    ]
