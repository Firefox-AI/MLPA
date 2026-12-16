#!/usr/bin/env bash
# App Attest database migrations (deploy Job).
#
#   migrate-app-attest-database.sh [migrate]   # default
#   migrate-app-attest-database.sh complete
#
# migrate: if the newest Alembic revision has a pgroll migration
# (pgroll/<head>.json), get or create the pgroll baseline at its parent and
# `pgroll start` it, so the previous and new schema versions are both served.
# Otherwise fall back to `alembic upgrade head`.
#
# complete: `pgroll complete` the in-progress migration, dropping the previous
# version's schema. Run it only once no pods use the previous version.
set -euo pipefail

log() { echo "[mlpa-appattest-migrate] $*"; }
die() { log "ERROR: $*" >&2; exit 1; }

: "${DB_HOST:?DB_HOST is required}"
: "${DB_PORT:?DB_PORT is required}"
: "${DB_USERNAME:?DB_USERNAME is required}"
: "${DB_PASSWORD:?DB_PASSWORD is required}"
: "${APP_ATTEST_DB_NAME:?APP_ATTEST_DB_NAME is required}"
ACTION="${1:-migrate}"
case "${ACTION}" in
  migrate|complete) ;;
  *)
    log "ERROR: Unknown action: ${ACTION} (expected migrate or complete)" >&2
    exit 2
    ;;
esac

if [[ "${ACTION}" == "migrate" ]]; then
  : "${MLPA_MAX_SIGNED_IN_USERS:?MLPA_MAX_SIGNED_IN_USERS is required}"
fi

runtime_role="${MLPA_RUNTIME_ROLE:-}"
manage_runtime_timeouts="${MLPA_MANAGE_RUNTIME_TIMEOUTS:-false}"
if [[ -n "$runtime_role" && "$runtime_role" == "$DB_USERNAME" ]]; then
  die "MLPA_RUNTIME_ROLE must differ from DB_USERNAME"
fi
if [[ "$manage_runtime_timeouts" == true && -z "$runtime_role" ]]; then
  die "MLPA_RUNTIME_ROLE is required to manage runtime timeouts"
fi

export PGHOST="${DB_HOST}"
export PGPORT="${DB_PORT}"
export PGUSER="${DB_USERNAME}"
export PGPASSWORD="${DB_PASSWORD}"
APP_ATTEST_DATABASE_URL="postgresql://${DB_USERNAME}:${DB_PASSWORD}@${DB_HOST}:${DB_PORT}/${APP_ATTEST_DB_NAME}"
# pgroll (lib/pq) needs an explicit sslmode; the Cloud SQL proxy handles TLS.
PGROLL_URL="${APP_ATTEST_DATABASE_URL}?sslmode=${PGROLL_SSLMODE:-disable}"

db_query() { psql -v ON_ERROR_STOP=1 -d "${APP_ATTEST_DB_NAME}" -tAc "$1"; }
alembic_cmd() { alembic -c alembic.ini -x sqlalchemy.url="${APP_ATTEST_DATABASE_URL}" "$@" 2>&1; }
pgroll_cmd() { pgroll "$@" --postgres-url "${PGROLL_URL}"; }

has_pgroll_history() {
  [[ "$(db_query "SELECT to_regclass('pgroll.migrations') IS NOT NULL")" == "t" ]] \
    && [[ -n "$(db_query "SELECT 1 FROM pgroll.migrations WHERE schema = 'public' LIMIT 1")" ]]
}

# "<name>:<done>" of the newest pgroll migration, e.g. "d7a3e91b5c20:t".
latest_pgroll_migration() {
  db_query "SELECT name || ':' || CASE WHEN done THEN 't' ELSE 'f' END
            FROM pgroll.migrations WHERE schema = 'public'
            ORDER BY created_at DESC LIMIT 1"
}

grant_version_schema() {
  local schema="public_$1"
  [[ -n "$runtime_role" ]] || return 0
  [[ "$(db_query "SELECT to_regnamespace('${schema}') IS NOT NULL")" == "t" ]] \
    || die "version schema ${schema} does not exist; cannot grant ${runtime_role} access"
  log "Granting ${runtime_role} access to version schema ${schema}"
  psql -X -v ON_ERROR_STOP=1 --single-transaction -d "$APP_ATTEST_DB_NAME" \
    -v runtime_role="$runtime_role" -v version_schema="$schema" -f - <<'SQL'
GRANT USAGE ON SCHEMA :"version_schema" TO :"runtime_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA :"version_schema" TO :"runtime_role";
SQL
}

log "Starting action=${ACTION} (host=${DB_HOST} port=${DB_PORT} database=${APP_ATTEST_DB_NAME} user=${DB_USERNAME})"

# Complete

if [[ "${ACTION}" == "complete" ]]; then
  if ! has_pgroll_history; then
    log "No pgroll history; nothing to complete."
    exit 0
  fi
  latest="$(latest_pgroll_migration)"
  if [[ "${latest}" != *:f ]]; then
    log "No pgroll migration in progress (latest: ${latest%:*}); nothing to complete."
    exit 0
  fi
  log "Completing pgroll migration ${latest%:*}..."
  pgroll_cmd complete
  [[ "$(latest_pgroll_migration)" == "${latest%:*}:t" ]] || die "pgroll complete did not finish ${latest%:*}"
  # Re-apply in case complete recreated any views in the version schema.
  grant_version_schema "${latest%:*}"
  log "Finished successfully."
  exit 0
fi

# Migrate

log "Checking if database exists..."
if psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='${APP_ATTEST_DB_NAME}'" | grep -qx 1; then
  log "Database '${APP_ATTEST_DB_NAME}' already exists."
else
  log "Creating database '${APP_ATTEST_DB_NAME}'..."
  psql -d postgres -c "CREATE DATABASE \"${APP_ATTEST_DB_NAME}\";"
  log "Database created."
fi

if [[ -n "$runtime_role" ]]; then
  # Covers the base tables in public that Alembic and pgroll create; the
  # pgroll version schema views are granted by grant_version_schema.
  log "Setting default App Attest privileges for ${runtime_role}"
  psql -X -v ON_ERROR_STOP=1 --single-transaction -d "$APP_ATTEST_DB_NAME" -v runtime_role="$runtime_role" -f - <<'SQL'
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"runtime_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"runtime_role";
SQL
fi

HEAD="$(alembic -c alembic.ini heads | awk '{print $1}')"
[[ "$(wc -w <<< "${HEAD}")" -eq 1 ]] || die "expected one Alembic head, got: ${HEAD}"
PGROLL_FILE="pgroll/${HEAD}.json"

if [[ ! -f "${PGROLL_FILE}" ]]; then
  # Once pgroll owns the schema, every revision must go through pgroll.
  if has_pgroll_history; then
    die "pgroll manages this database, but ${HEAD} has no ${PGROLL_FILE}; generate it with scripts/pgroll_generate_migrations.py"
  fi
  log "No ${PGROLL_FILE}; running Alembic upgrade head (Alembic messages follow)..."
  PGOPTIONS="${PGOPTIONS:-} -c statement_timeout=5min" alembic_cmd upgrade head
else
  PARENT="$(alembic -c alembic.ini show "${HEAD}" | awk '/^Parent:/ {print $2}')"
  [[ -n "${PARENT}" && "${PARENT}" != *,* ]] || die "${HEAD} must have exactly one parent revision"
  log "Applying ${PGROLL_FILE} with pgroll (parent revision ${PARENT})"

  if ! has_pgroll_history; then
    # Get or create the baseline: bring the schema to the parent with Alembic,
    # then initialise pgroll and record that schema as its starting point.
    # Initialising only after Alembic keeps pgroll from recording Alembic's
    # DDL as 'inferred' migrations.
    log "No pgroll history; running Alembic upgrade ${PARENT}"
    PGOPTIONS="${PGOPTIONS:-} -c statement_timeout=5min" alembic_cmd upgrade "${PARENT}"
    current="$(db_query 'SELECT version_num FROM alembic_version')"
    [[ "${current}" == "${PARENT}" ]] || die "Alembic is at ${current}, expected ${PARENT} before baselining"
    if [[ "$(db_query "SELECT to_regclass('pgroll.migrations') IS NOT NULL")" != "t" ]]; then
      log "Initialising pgroll..."
      pgroll_cmd init
    fi
    log "Creating pgroll baseline ${PARENT}..."
    baseline_dir="$(mktemp -d)"
    pgroll_cmd baseline -y -j "${PARENT}" "${baseline_dir}"
    rm -rf "${baseline_dir}"
  fi

  latest="$(latest_pgroll_migration)"
  case "${latest}" in
    "${HEAD}:t")
      log "pgroll migration ${HEAD} already complete."
      grant_version_schema "${HEAD}"
      ;;
    "${HEAD}:f")
      log "pgroll migration ${HEAD} already started; run '$0 complete' once old pods are gone."
      grant_version_schema "${HEAD}"
      ;;
    "${PARENT}:t")
      log "Starting pgroll migration ${HEAD}..."
      pgroll_cmd start "${PGROLL_FILE}"
      # pgroll start can exit 0 without applying anything, so check its result.
      [[ "$(db_query "SELECT to_regnamespace('public_${HEAD}') IS NOT NULL")" == "t" ]] \
        || die "pgroll start did not create schema public_${HEAD}"
      # Grant before bumping alembic_version: new pods start once it reaches HEAD.
      grant_version_schema "${HEAD}"
      db_query "UPDATE alembic_version SET version_num = '${HEAD}'" > /dev/null
      log "Schema version public_${HEAD} is live; alembic_version = ${HEAD}."
      ;;
    *:f)
      die "pgroll migration ${latest%:*} is still in progress; complete or roll it back first"
      ;;
    *)
      # Also hit when schema changes were made outside pgroll (recorded as 'inferred').
      die "database is at pgroll migration ${latest%:*}, expected ${PARENT}; apply the missing migrations first"
      ;;
  esac
fi

log "Seeding mlpa_user_capacity max_identities=${MLPA_MAX_SIGNED_IN_USERS}"
psql -d "${APP_ATTEST_DB_NAME}" -c "
  INSERT INTO mlpa_user_capacity (id, max_identities, current_identities)
  VALUES (1, ${MLPA_MAX_SIGNED_IN_USERS}, 0)
  ON CONFLICT (id) DO UPDATE SET
    max_identities = EXCLUDED.max_identities,
    updated_at = NOW();
"

set_role_timeouts() {
  local role="$1"
  log "Setting role-level PG timeouts for ${role}"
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

log "Finished successfully."
