from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0008_worker_live_location")]
    operations = [
        migrations.AddField(model_name="booking", name="latitude",
                            field=models.FloatField(blank=True, null=True)),
        migrations.AddField(model_name="booking", name="longitude",
                            field=models.FloatField(blank=True, null=True)),
    ]
