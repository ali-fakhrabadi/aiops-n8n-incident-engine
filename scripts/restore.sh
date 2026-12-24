#!/usr/bin/env bash
# Restore a backup made by scripts/backup.sh.
#
#   scripts/restore.sh --check latest    restore into throwaway databases, count, drop them
#   scripts/restore.sh backups/<time>    REPLACE the stack's databases (asks first)
#
# A backup nobody restored is a hope, not a backup: run the check on a schedule.
set -euo pipefail

cd "$(dirname "$0")/.."
read -r -a compose <<<"${COMPOSE:-docker compose}"

check=false
if [[ "${1:-}" == "--check" ]]; then
    check=true
    shift
fi
source_dir="${1:-latest}"
if [[ "$source_dir" == "latest" ]]; then
    source_dir="$(find backups -mindepth 1 -maxdepth 1 -type d -name '????????T??????Z' \
        2>/dev/null | sort | tail -n 1)"
fi
if [[ -z "$source_dir" || ! -f "$source_dir/SHA256SUMS" ]]; then
    echo "no backup found (${source_dir:-backups/ is empty}): run 'make backup'" >&2
    exit 1
fi
(cd "$source_dir" && sha256sum --check --quiet SHA256SUMS)

postgres() { "${compose[@]}" exec -T postgres "$@"; }
sql() { postgres psql --username=postgres --no-psqlrc --quiet --tuples-only --no-align \
    -v ON_ERROR_STOP=1 "$@"; }
# In one transaction: either all of a database is back or nothing changed.
load() { postgres pg_restore --username=postgres --exit-on-error --single-transaction \
    --dbname="$1" "${@:3}" <"$2"; }

if $check; then
    drop_all() {
        for database in aiops n8n; do
            sql --command "SET client_min_messages = warning"                 --command "DROP DATABASE IF EXISTS restore_check_$database"
        done
    }
    trap drop_all EXIT
    drop_all
    for database in aiops n8n; do
        sql --command "CREATE DATABASE restore_check_$database"
        load "restore_check_$database" "$source_dir/$database.dump"
    done
    incidents="$(sql --dbname=restore_check_aiops --command 'SELECT count(*) FROM incidents')"
    revision="$(sql --dbname=restore_check_aiops --command 'SELECT version_num FROM alembic_version')"
    workflows="$(sql --dbname=restore_check_n8n --command 'SELECT count(*) FROM workflow_entity')"
    echo "$source_dir restores: $incidents incidents (schema $revision), $workflows n8n workflow(s)"
    exit 0
fi

echo "This REPLACES the incidents and n8n's database with $source_dir."
read -r -p "Type 'restore' to continue: " answer
if [[ "$answer" != "restore" ]]; then
    echo "Aborted." >&2
    exit 1
fi
"${compose[@]}" stop api worker n8n
for database in aiops n8n; do
    load "$database" "$source_dir/$database.dump" --clean --if-exists
done
# The backup may be older than the code: migrations bring it up to date, then all starts.
"${compose[@]}" run --rm migrate
"${compose[@]}" start api worker n8n
echo "restored $source_dir"
