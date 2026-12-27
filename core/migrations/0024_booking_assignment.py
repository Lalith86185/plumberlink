from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies=[("core","0023_worker_login_photo")]
    operations=[
        migrations.AddField(model_name="booking",name="offered_at",field=models.DateTimeField(blank=True,null=True)),
        migrations.AddField(model_name="booking",name="tried_provider_ids",field=models.JSONField(blank=True,default=list)),
    ]
