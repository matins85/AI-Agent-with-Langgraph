#!/usr/bin/env bash
# =============================================================================
# Nuclear rebuild — one shared image for every python service.
#
# Run this when:
#   - requirements.txt or Dockerfile changed
#   - entrypoint.sh changed
#   - celery / flower / web keep crashing with import or version errors
#
# This preserves postgres_data and redis_data volumes, so your DB survives.
# =============================================================================
set -euo pipefail

cd "$(dirname "$0")"
COMPOSE="docker compose -f docker-compose.dev.yml"

echo "==> Stopping all containers..."
$COMPOSE down --remove-orphans

echo "==> Removing stale per-service backend images (if any from older compose)..."
for name in chatbot-web chatbot-celery_worker chatbot-celery_ingest chatbot-celery_beat chatbot-flower; do
    docker image rm "$name" 2>/dev/null || true
done
docker image rm chatbot-backend:latest 2>/dev/null || true

echo "==> Pruning Docker builder cache (so no stale pip layer)..."
docker builder prune -af

echo "==> Building the shared backend image from scratch..."
$COMPOSE build --no-cache web

echo ""
echo "==> Starting everything (celery/flower all reuse the fresh image)..."
$COMPOSE up -d

echo ""
echo "==> Waiting 8s for web to boot..."
sleep 8

echo ""
echo "==> Verifying redis version in the image:"
$COMPOSE exec web pip show redis | grep -E "Name|Version"

echo ""
echo "==> Service status:"
$COMPOSE ps

echo ""
echo "==> Celery worker should now be ready (look for 'celery@worker ready'):"
$COMPOSE logs celery_worker --tail=15

echo ""
echo "==> Tailing web + worker logs (Ctrl-C to detach)..."
$COMPOSE logs -f web celery_worker
