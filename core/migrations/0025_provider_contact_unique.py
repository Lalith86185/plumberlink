# Worker contact verification: unique phone + unique email so one
# mobile / one email can never register twice (DB-enforced).

from django.conf import settings
from django.db import migrations, models


def backfill_email(apps, schema_editor):
    ProviderProfile = apps.get_model('core', 'ProviderProfile')
    seen = set()
    for profile in ProviderProfile.objects.select_related('user').order_by('id'):
        email = (profile.user.email or '').strip().lower()
        if email and email not in seen:
            seen.add(email)
            profile.email = email
            profile.save(update_fields=['email'])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0024_booking_assignment'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='providerprofile',
            name='email',
            field=models.EmailField(blank=True, max_length=254, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='providerprofile',
            name='email_verified',
            field=models.BooleanField(default=False, help_text='True only after email OTP verification'),
        ),
        migrations.AddField(
            model_name='providerprofile',
            name='email_verified_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(backfill_email, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='providerprofile',
            constraint=models.UniqueConstraint(fields=('phone',), name='provider_phone_unique'),
        ),
    ]
