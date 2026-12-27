#!/bin/bash
# Render start: migrate + serve on Neon Postgres (permanent). NO SQLite fallback:
# fallback silently wiped registrations on redeploy. Fail loudly instead.
set -e
HOST="${RENDER_EXTERNAL_HOSTNAME:-localhost}"
export PLUMBERLINK_DEBUG=0
export PLUMBERLINK_HOSTS="$HOST,localhost"
export PLUMBERLINK_CSRF_ORIGINS="https://$HOST"
export PLUMBERLINK_PUBLIC_URL="https://$HOST"
timeout 120 python manage.py migrate --noinput
python manage.py ensure_admin || true
python manage.py seed_catalog || true
python manage.py regen_qr || true
exec gunicorn plumberlink.wsgi:application --bind "0.0.0.0:${PORT:-8000}" --workers 2
