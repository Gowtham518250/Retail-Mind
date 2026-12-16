#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OCI_DIR="$ROOT/infrastructure/oci"
INFRA_ENV="$ROOT/.env.oci"
APP_ENV="$ROOT/.env.oci.app"
COMPOSE_FILE="$OCI_DIR/compose.yaml"

for file in "$INFRA_ENV" "$APP_ENV"; do
  if [[ ! -f "$file" ]]; then
    echo "Missing $file. Copy the matching example files from infrastructure/oci/ first." >&2
    exit 1
  fi
done

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  echo "Docker Engine with the Compose v2 plugin is required." >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "curl is required for the local readiness check." >&2
  exit 1
fi

if grep -Eq 'REPLACE_WITH|example\.invalid|<[^>]+>' "$INFRA_ENV" "$APP_ENV"; then
  echo "Environment files still contain template placeholders. Replace them before deploying." >&2
  exit 1
fi

# The application DB URL must target this Compose stack, never the existing
# Render/AWS production DB. The explicit sslmode=disable is confined to the
# private Docker network; external PostgreSQL connections must use TLS.
if ! grep -Eq '^DATABASE_URL=postgresql(\+psycopg2)?://[^@]+@db:5432/retailmind\?sslmode=disable$' "$APP_ENV"; then
  echo "DATABASE_URL must point to db:5432/retailmind?sslmode=disable for this private Compose stack." >&2
  exit 1
fi

chmod 600 "$INFRA_ENV" "$APP_ENV"
cd "$ROOT"

COMPOSE=(docker compose --project-name retailmind --env-file "$INFRA_ENV" --file "$COMPOSE_FILE")

echo "[1/5] Validate Compose configuration."
"${COMPOSE[@]}" config --quiet

echo "[2/5] Start PostgreSQL and Redis."
"${COMPOSE[@]}" up -d db redis

echo "[3/5] Build the API image."
"${COMPOSE[@]}" build api

echo "[4/5] Run the repository's serialized database bootstrap/migrations."
"${COMPOSE[@]}" run --rm api python predeploy_db.py

echo "[5/5] Start the API and wait for readiness."
"${COMPOSE[@]}" up -d api

for attempt in $(seq 1 60); do
  if curl --silent --show-error --fail http://127.0.0.1:10000/health/ready >/dev/null; then
    "${COMPOSE[@]}" ps
    echo "Retail Mind API is ready on localhost:10000. It is not publicly exposed."
    echo "Configure the Cloudflare Tunnel only after the custom hostname and tunnel are ready."
    exit 0
  fi
  sleep 5
done

"${COMPOSE[@]}" logs --tail=150 api db redis
echo "API did not become ready. Do not switch customer traffic." >&2
exit 1
