#!/bin/bash
# entrypoint.sh — chatbot backend
set -e

echo "=== Starting Chatbot Backend ==="
echo "Environment: ${ENVIRONMENT:-development}"
echo "Role:        ${SERVICE_ROLE:-web}"

# Diagnostic — immediately visible on every container start.
# If redis is still 5.x here, the image is stale and the user must rebuild.
_REDIS_VER=$(pip show redis 2>/dev/null | awk '/^Version:/ {print $2}')
echo "redis-py:    ${_REDIS_VER:-not installed}"
if [[ "$_REDIS_VER" == 5.* ]]; then
    echo ""
    echo "⚠⚠⚠  WARNING: redis-py is on the 5.x line — celery will crash."
    echo "    This image was built from an old requirements.txt."
    echo "    Rebuild with:"
    echo "        docker compose -f docker-compose.dev.yml down --rmi all"
    echo "        docker builder prune -af"
    echo "        docker compose -f docker-compose.dev.yml build web"
    echo "        docker compose -f docker-compose.dev.yml up"
    echo ""
fi

# ----------------------------------------------------------------------
# Wait for Postgres
# ----------------------------------------------------------------------
if [ "$DB_HOST" ]; then
    echo "Waiting for PostgreSQL at $DB_HOST:${DB_PORT:-5432}..."
    while ! nc -z "$DB_HOST" "${DB_PORT:-5432}"; do
      sleep 0.5
    done
    echo "✓ PostgreSQL is ready"
fi

# ----------------------------------------------------------------------
# Wait for Redis
# ----------------------------------------------------------------------
if [ "$REDIS_URL" ]; then
    echo "Waiting for Redis..."
    REDIS_HOST=$(echo "$REDIS_URL" | sed -e 's|redis://||' -e 's|:[0-9]*.*||')
    REDIS_PORT=$(echo "$REDIS_URL" | sed -e 's|.*:||' -e 's|/.*||')
    while ! nc -z "${REDIS_HOST:-redis}" "${REDIS_PORT:-6379}"; do
      sleep 0.5
    done
    echo "✓ Redis is ready"
fi

# ----------------------------------------------------------------------
# One-time setup (web container only — avoids races between celery
# workers all trying to migrate at the same time).
# Celery containers set SKIP_SETUP=1 and just wait for the db.
# ----------------------------------------------------------------------
if [ "${SKIP_SETUP:-0}" != "1" ]; then
    echo "Ensuring pgvector extension is installed..."
    python - <<'PYEOF' || echo "⚠ Could not enable pgvector (may already exist)"
import os, psycopg2
conn = psycopg2.connect(
    dbname=os.environ.get("DB_NAME"),
    user=os.environ.get("DB_USER"),
    password=os.environ.get("DB_PASSWORD"),
    host=os.environ.get("DB_HOST"),
    port=os.environ.get("DB_PORT", "5432"),
)
conn.autocommit = True
with conn.cursor() as cur:
    cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
conn.close()
print("✓ pgvector extension ready")
PYEOF

    # Initial migrations for local apps — required for AUTH_USER_MODEL
    # dependencies to resolve. No-op after the first boot.
    echo "Generating migrations for local apps..."
    python manage.py makemigrations accounts authentication llm_models datasources \
        conversations documents agents audit --noinput || true

    echo "Running database migrations..."
    python manage.py migrate --noinput

    if [ "$ENVIRONMENT" != "development" ]; then
        echo "Collecting static files..."
        python manage.py collectstatic --noinput --clear || echo "⚠ Static collection failed"
    fi
else
    # Celery containers: just wait until the migration table says all
    # required local-app migrations have been applied by web.
    echo "SKIP_SETUP=1 — waiting for web container to finish migrations..."
    for i in $(seq 1 60); do
        if python - <<'PYEOF' 2>/dev/null
import os, psycopg2
conn = psycopg2.connect(
    dbname=os.environ.get("DB_NAME"),
    user=os.environ.get("DB_USER"),
    password=os.environ.get("DB_PASSWORD"),
    host=os.environ.get("DB_HOST"),
    port=os.environ.get("DB_PORT", "5432"),
)
with conn.cursor() as cur:
    cur.execute(
        "SELECT COUNT(*) FROM django_migrations WHERE app IN "
        "('accounts','llm_models','datasources','conversations','agents')"
    )
    (n,) = cur.fetchone()
conn.close()
raise SystemExit(0 if n >= 5 else 1)
PYEOF
        then
            echo "✓ Migrations present — starting"
            break
        fi
        sleep 2
    done
fi

echo "=== Setup Complete ==="
echo "Starting: $@"
exec "$@"
