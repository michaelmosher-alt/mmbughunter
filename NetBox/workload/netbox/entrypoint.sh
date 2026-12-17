#!/bin/sh
# Roles: migrate (oneshot schema + superuser), web (gunicorn), worker (rq worker).
set -e
cd /opt/netbox/netbox
wait_db() {
  until python - <<'PY' 2>/dev/null
import psycopg, os, sys
psycopg.connect(host=os.environ.get('DB_HOST','postgres'), dbname='netbox', user='netbox', password='netbox', connect_timeout=2).close()
PY
  do echo "waiting for postgres"; sleep 1; done
}
case "$1" in
  migrate)
    wait_db
    python manage.py migrate --no-input
    python manage.py shell -c "
from users.models import User
if not User.objects.filter(username='admin').exists():
    User.objects.create_superuser('admin', 'admin@example.com', 'antithesis-admin-pw')
print('superuser ready')
"
    ;;
  web)
    exec python -m antithesis -m gunicorn --bind 0.0.0.0:8080 --workers "${GUNICORN_WORKERS:-2}" --threads "${GUNICORN_THREADS:-4}" \
      --timeout 60 --graceful-timeout 5 --access-logfile - netbox.wsgi
    ;;
  worker)
    # NetBox's shipped netbox-rq.service restarts the worker on failure
    # (Restart=on-failure, RestartSec=30); the rqworker command exits when it
    # loses the database, so mirror that supervisor here.
    while true; do
      python -m antithesis manage.py rqworker high default low && exit 0
      echo "rqworker exited with $?; restarting in 5s (as systemd Restart=on-failure would)"
      sleep 5
    done
    ;;
  *)
    exec "$@"
    ;;
esac
