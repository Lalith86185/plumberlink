from django.db import migrations, models
import django.db.models.deletion

class Migration(migrations.Migration):
    dependencies = [("core", "0022_booking_quoted_amount")]
    operations = [
        migrations.AddField(model_name="providerprofile", name="emergency_contact_name",
                            field=models.CharField(blank=True, max_length=120)),
        migrations.AddField(model_name="providerprofile", name="emergency_contact_phone",
                            field=models.CharField(blank=True, max_length=15)),
        migrations.CreateModel(name="WorkerLoginPhoto", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("image_base64", models.TextField()),
            ("created_at", models.DateTimeField(auto_now_add=True)),
            ("provider", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                           related_name="login_photos", to="core.providerprofile")),
        ], options={"ordering": ["-created_at"]}),
    ]
