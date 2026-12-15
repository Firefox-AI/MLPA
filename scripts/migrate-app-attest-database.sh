#!/usr/bin/env bash
set -euo pipefail

: "${DB_HOST:?DB_HOST is required}"
: "${DB_PORT:?DB_PORT is required}"
: "${DB_USERNAME:?DB_USERNAME is required}"
: "${DB_PASSWORD:?DB_PASSWORD is required}"
: "${APP_ATTEST_DB_NAME:?APP_ATTEST_DB_NAME is required}"
: "${MLPA_MAX_SIGNED_IN_USERS:?MLPA_MAX_SIGNED_IN_USERS is required}"

runtime_role="${MLPA_RUNTIME_ROLE:-}"
manage_runtime_timeouts="${MLPA_MANAGE_RUNTIME_TIMEOUTS:-false}"
if [[ -n "$runtime_role" && "$runtime_role" == "$DB_USERNAME" ]]; then
  echo "[mlpa-appattest-migrate] MLPA_RUNTIME_ROLE must differ from DB_USERNAME" >&2
  exit 1
fi
if [[ "$manage_runtime_timeouts" == true && -z "$runtime_role" ]]; then
  echo "[mlpa-appattest-migrate] MLPA_RUNTIME_ROLE is required to manage runtime timeouts" >&2
  exit 1
fi

export PGHOST="${DB_HOST}"
export PGPORT="${DB_PORT}"
export PGUSER="${DB_USERNAME}"
export PGPASSWORD="${DB_PASSWORD}"
APP_ATTEST_DATABASE_URL="postgresql://${DB_USERNAME}:${DB_PASSWORD}@${DB_HOST}:${DB_PORT}/${APP_ATTEST_DB_NAME}"

echo "[mlpa-appattest-migrate] Starting (host=${DB_HOST} port=${DB_PORT} database=${APP_ATTEST_DB_NAME} user=${DB_USERNAME})"
echo "[mlpa-appattest-migrate] Alembic config: alembic.ini"

echo "[mlpa-appattest-migrate] Checking if database exists..."
if psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='${APP_ATTEST_DB_NAME}'" | grep -qx 1; then
  echo "[mlpa-appattest-migrate] Database '${APP_ATTEST_DB_NAME}' already exists."
else
  echo "[mlpa-appattest-migrate] Creating database '${APP_ATTEST_DB_NAME}'..."
  psql -d postgres -c "CREATE DATABASE \"${APP_ATTEST_DB_NAME}\";"
  echo "[mlpa-appattest-migrate] Database created."
fi

if [[ -n "$runtime_role" ]]; then
  echo "[mlpa-appattest-migrate] Setting default App Attest privileges for ${runtime_role}"
  psql -X -v ON_ERROR_STOP=1 --single-transaction -d "$APP_ATTEST_DB_NAME" -v runtime_role="$runtime_role" -f - <<'SQL'
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"runtime_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"runtime_role";
SQL
fi

echo "[mlpa-appattest-migrate] Running Alembic upgrade head (Alembic messages follow)..."
PGOPTIONS="${PGOPTIONS:-} -c statement_timeout=5min" \
  alembic --raiseerr -c alembic.ini -x sqlalchemy.url="${APP_ATTEST_DATABASE_URL}" upgrade head 2>&1

echo "[mlpa-appattest-migrate] Seeding mlpa_user_capacity max_identities=${MLPA_MAX_SIGNED_IN_USERS}"
psql -d "${APP_ATTEST_DB_NAME}" -c "
  INSERT INTO mlpa_user_capacity (id, max_identities, current_identities)
  VALUES (1, ${MLPA_MAX_SIGNED_IN_USERS}, 0)
  ON CONFLICT (id) DO UPDATE SET
    max_identities = EXCLUDED.max_identities,
    updated_at = NOW();
"

set_role_timeouts() {
  local role="$1"
  echo "[mlpa-appattest-migrate] Setting role-level PG timeouts for ${role}"
  if [[ "${PG_STATEMENT_TIMEOUT_MS:-0}" != "0" ]]; then
    psql -X -v ON_ERROR_STOP=1 --single-transaction -d postgres -v timeout_role="$role" \
      -v statement_timeout="${PG_STATEMENT_TIMEOUT_MS}ms" \
      -v idle_timeout="${PG_IDLE_IN_TX_TIMEOUT_MS}ms" -f - <<'SQL'
ALTER ROLE :"timeout_role" SET statement_timeout = :'statement_timeout';
ALTER ROLE :"timeout_role" SET idle_in_transaction_session_timeout = :'idle_timeout';
SQL
  else
    psql -X -v ON_ERROR_STOP=1 --single-transaction -d postgres -v timeout_role="$role" -f - <<'SQL'
ALTER ROLE :"timeout_role" RESET statement_timeout;
ALTER ROLE :"timeout_role" RESET idle_in_transaction_session_timeout;
SQL
  fi
}

set_role_timeouts "$DB_USERNAME"
# Managing another role's defaults requires PostgreSQL role administration privileges.
if [[ "$manage_runtime_timeouts" == true ]]; then
  set_role_timeouts "$runtime_role"
fi

echo "[mlpa-appattest-migrate] Finished successfully."
