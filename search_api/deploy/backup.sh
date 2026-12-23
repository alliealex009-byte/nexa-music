#!/usr/bin/env bash
# Daily backup of the service data (catalogue, key counters, Redis dump). Run from cron:
#   0 3 * * *  /path/to/search_api/deploy/backup.sh /path/to/backups 14
set -euo pipefail
DEST="${1:-./backups}"; KEEP="${2:-14}"
mkdir -p "$DEST"; STAMP=$(date +%Y%m%d-%H%M)
docker compose exec -T redis redis-cli SAVE >/dev/null
docker run --rm -v "$(docker volume ls -q | grep search-data | head -1)":/data -v "$(docker volume ls -q | grep search-redis | head -1)":/redis \
  -v "$(cd "$DEST" && pwd)":/out alpine tar czf "/out/search-$STAMP.tgz" /data /redis
ls -1t "$DEST"/search-*.tgz | tail -n +$((KEEP+1)) | xargs -r rm -f
echo "backup written: $DEST/search-$STAMP.tgz"
