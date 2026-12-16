from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0006_phone_verified")]
    operations = [
        migrations.AddField(model_name="providerprofile", name="aadhaar_photo",
            field=models.ImageField(blank=True, null=True, upload_to="aadhaar/",
                help_text="Aadhaar card photo for admin verification ONLY - never shown publicly")),
    ]
