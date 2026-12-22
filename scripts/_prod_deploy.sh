#!/bin/bash
set -euo pipefail
cd /opt/tt-aufstellung
echo "=== git pull ==="
before="$(git rev-parse HEAD)"
git pull --ff-only origin main
echo "HEAD=$(git rev-parse --short HEAD) $(git log -1 --oneline)"
echo "=== fix CRLF on shell scripts ==="
find scripts -maxdepth 1 -name '*.sh' -exec sed -i 's/\r$//' {} +
chmod +x scripts/weekly-data-refresh-prod.sh scripts/restart-prod.sh 2>/dev/null || true
echo "=== docker build & up ==="
SOURCE_COMMIT="$(git rev-parse --short HEAD)" docker compose -f docker-compose.prod.yml up -d --build
# The Caddyfile is a single mounted file: only a new container sees a changed version.
if ! git diff --quiet "$before" HEAD -- Caddyfile; then
  echo "=== Caddyfile changed: recreate caddy ==="
  docker compose -f docker-compose.prod.yml up -d --force-recreate caddy
fi
echo "=== status ==="
docker compose -f docker-compose.prod.yml ps
echo "=== smoke: rc_import ==="
docker compose -f docker-compose.prod.yml exec -T app python -c "from app.rc_import import parse_player_history; print('rc_import_ok')"
echo "=== smoke: API inside caddy ==="
curl -s -o /dev/null -w "home_http=%{http_code}\n" -H "Host: tt-aufstellung.at" http://127.0.0.1/
echo "=== done ==="
