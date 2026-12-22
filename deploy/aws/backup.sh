#!/bin/bash
# Nightly database backup; keeps the last 14 on this server.
set -euo pipefail
umask 077; cd /opt/nidahai; mkdir -p backups
f="backups/nidahai-$(date -u +%F-%H%M).dump"
docker compose exec -T db pg_dump -U postgres -Fc nidahai > "$f.part" && mv "$f.part" "$f"
ls -1t backups/*.dump | tail -n +15 | xargs -r rm --
