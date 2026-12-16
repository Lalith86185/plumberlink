from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0007_aadhaar_photo")]
    operations = [
        migrations.AddField(model_name="providerprofile", name="latitude",
                            field=models.FloatField(blank=True, null=True)),
        migrations.AddField(model_name="providerprofile", name="longitude",
                            field=models.FloatField(blank=True, null=True)),
        migrations.AddField(model_name="providerprofile", name="location_updated_at",
                            field=models.DateTimeField(blank=True, null=True)),
    ]
