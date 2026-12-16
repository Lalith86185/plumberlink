from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0005_ai_call_notes")]
    operations = [
        migrations.AddField(model_name="providerprofile", name="phone_verified",
                            field=models.BooleanField(default=False,
                                help_text="True only after OTP (or admin call) verification")),
        migrations.AddField(model_name="providerprofile", name="phone_verified_at",
                            field=models.DateTimeField(blank=True, null=True)),
    ]
