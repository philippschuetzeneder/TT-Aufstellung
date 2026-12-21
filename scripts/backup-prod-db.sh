#!/usr/bin/env bash
# Daily production database backup (run as root on the VPS). Keeps the newest 14 daily dumps.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/tt-aufstellung}"
KEEP="${BACKUP_KEEP:-14}"
COMPOSE=(docker compose -f "${ROOT}/docker-compose.prod.yml")

mkdir -p "$BACKUP_DIR"
TARGET="${BACKUP_DIR}/daily-$(date +%Y%m%d-%H%M%S).dump"
trap 'rm -f "${TARGET}.part"' EXIT

"${COMPOSE[@]}" exec -T postgres pg_dump -U tt -d tt_aufstellung --no-owner --no-acl -Fc > "${TARGET}.part"
# Only a dump pg_restore can read counts, and only then are old ones removed.
"${COMPOSE[@]}" exec -T postgres pg_restore -l < "${TARGET}.part" > /dev/null
mv "${TARGET}.part" "$TARGET"

ls -1t "$BACKUP_DIR"/daily-*.dump | tail -n "+$((KEEP + 1))" | xargs -r rm --
echo "[backup] $(date -Is) ok $(du -h "$TARGET" | cut -f1) $TARGET"
