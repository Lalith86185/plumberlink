"""Create/update the NammaWork admin login from server environment variables.

Set these in Render (never in code or chat):
  NAMMAWORK_ADMIN_USERNAME
  NAMMAWORK_ADMIN_PASSWORD  (12+ characters)
  NAMMAWORK_ADMIN_EMAIL     (optional)

Runs on every deploy so the admin login survives free-database resets.
If the variables are not set, it does nothing.
"""
import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Create/update admin superuser from NAMMAWORK_ADMIN_* env vars"

    def handle(self, *args, **options):
        username = os.environ.get("NAMMAWORK_ADMIN_USERNAME", "").strip()
        password = os.environ.get("NAMMAWORK_ADMIN_PASSWORD", "")
        email = os.environ.get("NAMMAWORK_ADMIN_EMAIL", "").strip()

        if not username or not password:
            self.stdout.write(
                "ensure_admin: NAMMAWORK_ADMIN_USERNAME/PASSWORD not set, skipping"
            )
            return
        if len(password) < 12:
            raise CommandError(
                "NAMMAWORK_ADMIN_PASSWORD must be at least 12 characters"
            )

        User = get_user_model()
        user, created = User.objects.get_or_create(
            username=username, defaults={"email": email}
        )
        if email:
            user.email = email
        user.is_staff = True
        user.is_superuser = True
        user.is_active = True
        user.set_password(password)
        user.save()
        self.stdout.write(
            f"ensure_admin: admin '{username}' "
            f"{'created' if created else 'updated'}"
        )
