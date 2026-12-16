#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
INFRA_ENV="$ROOT/.env.oci"
COMPOSE_FILE="$ROOT/infrastructure/oci/compose.yaml"

if [[ ! -f "$INFRA_ENV" ]]; then
  echo "Missing $INFRA_ENV." >&2
  exit 1
fi
# This file is generated from a controlled example and must contain only
# shell-safe KEY=value entries (no spaces or shell expressions in values).
set -a
# shellcheck disable=SC1090
source "$INFRA_ENV"
set +a

: "${RETAILMIND_DB_USER:?Missing RETAILMIND_DB_USER}"
: "${RETAILMIND_DB_PASSWORD:?Missing RETAILMIND_DB_PASSWORD}"
: "${POSTGRES_DB:?Missing POSTGRES_DB}"
: "${OCI_NAMESPACE:?Set OCI_NAMESPACE}"
: "${OCI_BACKUP_BUCKET:?Set OCI_BACKUP_BUCKET}"
: "${BACKUP_AGE_RECIPIENT:?Set BACKUP_AGE_RECIPIENT}"

command -v age >/dev/null 2>&1 || { echo "Install age first." >&2; exit 1; }
command -v oci >/dev/null 2>&1 || { echo "Install OCI CLI first." >&2; exit 1; }

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OBJECT_NAME="postgres/retailmind-${STAMP}.dump.age"
ARCHIVE="$(mktemp "/tmp/retailmind-${STAMP}.XXXXXX.dump.age")"
trap 'rm -f "$ARCHIVE"' EXIT

COMPOSE=(docker compose --project-name retailmind --env-file "$INFRA_ENV" --file "$COMPOSE_FILE")

echo "Creating a PostgreSQL custom-format dump and encrypting it with age."
"${COMPOSE[@]}" exec -T -e "PGPASSWORD=$RETAILMIND_DB_PASSWORD" db \
  pg_dump --username "$RETAILMIND_DB_USER" --dbname "$POSTGRES_DB" --format=custom \
  | age --recipient "$BACKUP_AGE_RECIPIENT" --output "$ARCHIVE"

echo "Uploading encrypted backup to OCI Object Storage using instance-principal authentication."
oci os object put \
  --auth instance_principal \
  --namespace-name "$OCI_NAMESPACE" \
  --bucket-name "$OCI_BACKUP_BUCKET" \
  --name "$OBJECT_NAME" \
  --file "$ARCHIVE"

echo "Backup uploaded: $OBJECT_NAME"
