from django.db import migrations


def set_commission(apps, schema_editor):
    PlatformSettings = apps.get_model("core", "PlatformSettings")
    PlatformSettings.objects.update_or_create(
        pk=1, defaults={"commission_percent": "20.00"})


class Migration(migrations.Migration):
    dependencies = [("core", "0014_worker_payment_system")]
    operations = [migrations.RunPython(set_commission, migrations.RunPython.noop)]
