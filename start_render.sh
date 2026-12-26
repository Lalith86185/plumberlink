#!/bin/bash
# Render start: migrate + serve. Free Postgres expires after ~30 days; if it is
# unreachable, fall back to SQLite (test stage) so login/register/bookings work
# instead of an endless loading screen. Data resets on redeploy in fallback.
set -e
HOST="${RENDER_EXTERNAL_HOSTNAME:-localhost}"
export PLUMBERLINK_DEBUG=0
export PLUMBERLINK_HOSTS="$HOST,localhost"
export PLUMBERLINK_CSRF_ORIGINS="https://$HOST"
export PLUMBERLINK_PUBLIC_URL="https://$HOST"
if ! timeout 45 python manage.py migrate --noinput; then
  echo "Postgres unreachable (free DB likely expired) - falling back to SQLite"
  unset DATABASE_URL
  python manage.py migrate --noinput
  python manage.py seed_catalog || true
  python manage.py seed_demo || true
fi
python manage.py ensure_admin || true
python manage.py seed_catalog || true
python manage.py regen_qr || true
exec gunicorn plumberlink.wsgi:application --bind "0.0.0.0:${PORT:-8000}" --workers 2
