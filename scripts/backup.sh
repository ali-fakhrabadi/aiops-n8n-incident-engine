#!/usr/bin/env bash
# Dump the engine's and n8n's databases into backups/<UTC time>/, one file each.
#
# n8n's credentials are encrypted in its dump; they are useless without
# secrets/n8n_encryption_key. The secrets are therefore NOT copied here: keep them, apart
# from the backups, in a password manager. Redis is not dumped: it holds messages on their
# way, and the incidents they are about can be queued again (`make requeue`).
set -euo pipefail

cd "$(dirname "$0")/.."
read -r -a compose <<<"${COMPOSE:-docker compose}"
keep="${BACKUP_KEEP:-14}"

umask 077 # incidents quote log lines
target="backups/$(date -u +%Y%m%dT%H%M%SZ)"
partial="$target.partial"
mkdir -p "$partial"
trap 'rm -rf "$partial"' EXIT

for database in aiops n8n; do
    "${compose[@]}" exec -T postgres \
        pg_dump --username=postgres --format=custom "$database" >"$partial/$database.dump"
done
(cd "$partial" && sha256sum -- *.dump >SHA256SUMS)
mv "$partial" "$target" # only a complete backup gets its final name
echo "wrote $target ($(du -sh "$target" | cut -f1))"

# The oldest ones beyond BACKUP_KEEP go; names sort by time.
find backups -mindepth 1 -maxdepth 1 -type d -name '????????T??????Z' | sort -r |
    tail -n "+$((keep + 1))" | while read -r old; do
    rm -rf -- "$old"
    echo "removed $old"
done
