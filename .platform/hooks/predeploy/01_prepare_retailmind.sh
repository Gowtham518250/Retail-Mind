#!/usr/bin/env bash
set -Eeuo pipefail

echo "[PREDEPLOY] Starting Retail Mind database preparation."

# These values are supplied to the Elastic Beanstalk platform from
# Systems Manager Parameter Store. Never print either value to the log.
if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "[PREDEPLOY] ERROR: DATABASE_URL is not available to the predeploy hook." >&2
  exit 1
fi

if [[ -z "${SECRET_KEY:-}" ]]; then
  echo "[PREDEPLOY] ERROR: SECRET_KEY is not available to the predeploy hook." >&2
  exit 1
fi

if [[ ! -f "predeploy_db.py" ]]; then
  echo "[PREDEPLOY] ERROR: predeploy_db.py is missing from the application bundle." >&2
  exit 1
fi

# Elastic Beanstalk's Python platform installs requirements into the staged
# application virtual environment. Do not use the system Python, which may not
# contain SQLAlchemy, Alembic, or psycopg2.
shopt -s nullglob
python_candidates=(/var/app/venv/staging-*/bin/python3 /var/app/venv/staging-*/bin/python)

APP_PYTHON=""
for candidate in "${python_candidates[@]}"; do
  if [[ -x "$candidate" ]] && "$candidate" -c "import alembic, sqlalchemy, psycopg2" >/dev/null 2>&1; then
    APP_PYTHON="$candidate"
    break
  fi
done

if [[ -z "$APP_PYTHON" ]]; then
  echo "[PREDEPLOY] ERROR: Could not find the staged application Python with Alembic, SQLAlchemy, and psycopg2 installed." >&2
  echo "[PREDEPLOY] Check the Elastic Beanstalk Python dependency installation and virtual environment." >&2
  exit 1
fi

echo "[PREDEPLOY] Running Alembic migrations and Retail Mind schema checks."
"$APP_PYTHON" predeploy_db.py

echo "[PREDEPLOY] Database preparation completed successfully."
