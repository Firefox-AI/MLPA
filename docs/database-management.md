# Database management

MLPA talks to two PostgreSQL databases. This doc covers what lives where, how the
connection pools are configured, and the query timeout budgets (why we have a few
of them and which query uses which).

## The two databases

| DB | Owner | What MLPA does with it |
|----|-------|------------------------|
| `litellm` (`LITELLM_DB_NAME`) | LiteLLM | Reads/writes a couple of tables directly for things the free-tier LiteLLM API doesn't expose (block/unblock, budget tier change, user listing/counts). |
| `app_attest` (`APP_ATTEST_DB_NAME`) | MLPA (via Alembic) | App Attest challenges + keys, and the signup capacity state. |

Each DB gets its own asyncpg pool, wrapped in a `PGService`
(`src/mlpa/core/services/`):

- `LiteLLMPGService` → `litellm`
- `AppAttestPGService` → `app_attest` (also holds a reference to the litellm
  service, because the capacity gate reads from both)

## Tables

### litellm DB (LiteLLM owns the schema)

**`LiteLLM_EndUserTable`** - one row per end user.

- `user_id` is `{base_identity}:{service_type}`, e.g. `fxa_uid:ai`. The colon is
  load-bearing: queries either `split_part(user_id, ':', ...)` it (full scan) or,
  when the base identity is known, build the exact ids and match on the primary
  key (`has_managed_user_rows`).
- MLPA uses: `user_id`, `budget_id` (which tier the user is on), `blocked`.
- Touched by: `get_user`, `list_users`, `update_user_budget`, `block_user`,
  `count_users_by_service_type`, `has_managed_user_rows`.

**`LiteLLM_BudgetTable`** - the budget tiers (one per service type).

- `budget_id`, `max_budget`, `rpm_limit`, `tpm_limit`, `budget_duration`.
- MLPA upserts all tiers from config on startup (`create_budget()`), so changing
  a limit in `config.py` takes effect on next restart, not live.

### app_attest DB (MLPA owns the schema, managed by Alembic)

The [migration job](../scripts/migrate-app-attest-database.sh) runs Alembic as
`DB_USERNAME`. When `MLPA_RUNTIME_ROLE` is set, the job sets default privileges
before Alembic runs so that role can read and write future tables and use future
sequences created by the migration login in `app_attest.public`. Create the
runtime role and grant it access to existing objects before enabling this option.

**`challenges`** - App Attest challenge nonce.

| Column | Type | Notes |
|--------|------|-------|
| `key_id_b64` | `VARCHAR(255)` PK | the attested key id |
| `challenge` | `VARCHAR(255)` | the nonce we issued |
| `created_at` | `TIMESTAMPTZ` | expires after `CHALLENGE_EXPIRY_SECONDS` (300s) |

**`public_keys`** - the iOS attested key + replay counter.

| Column | Type | Notes |
|--------|------|-------|
| `key_id_b64` | `VARCHAR(255)` PK | |
| `public_key_pem` | `TEXT` | attested public key |
| `counter` | `BIGINT` | assertion counter, only goes up (replay protection) |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | |

**`mlpa_user_capacity`** - the signup cap counter. Single row.

| Column | Type | Notes |
|--------|------|-------|
| `id` | `SMALLINT` PK `CHECK (id = 1)` | singleton, always 1 |
| `max_identities` | `BIGINT` | the cap (`MLPA_MAX_SIGNED_IN_USERS`) |
| `current_identities` | `BIGINT` | how many distinct identities are claimed |
| `last_swept_at` | `TIMESTAMPTZ` | last sweep, NULL = never swept |
| `sweep_window_seconds` | `INTEGER` | sweep cutoff, seeded by MLPA on startup |
| `updated_at` | `TIMESTAMPTZ` | |

**`mlpa_user_capacity_identities`** - one row per claimed identity.

| Column | Type | Notes |
|--------|------|-------|
| `base_identity` | `TEXT` PK | the `{base_identity}` part of `user_id` |
| `created_at` | `TIMESTAMPTZ` | |

The caps count active identities (AIPLAT-1815). Each request for an existing
user bumps the claim's `last_seen_at` (at most once a day per pod, `mark_active`).
Claims are kept even when the cap is off, so the count is right once it's on.
The sweep (`mlpa_expire_inactive_claims`) deletes claims with `COALESCE(last_seen_at, created_at)`
older than `MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS` (30d) and takes them off
`current_identities`, see [Capacity sweep](#capacity-sweep). An expired user
who comes back takes a slot again, or gets 403 if the cap is full.

## Connection pool

Set up in `PGService.connect()`, configured from `config.py`:

| Setting | Default | What |
|---------|---------|------|
| `PG_POOL_MIN_SIZE` | 1 | min connections |
| `PG_POOL_MAX_SIZE` | 10 | max connections |
| `PG_PREPARED_STMT_CACHE_MAX_SIZE` | 100 | prepared statement cache |

On connect we set these server-side (per session, so they apply to every query
on the pool):

- `statement_timeout` = `PG_STATEMENT_TIMEOUT_MS`
- `idle_in_transaction_session_timeout` = `PG_IDLE_IN_TX_TIMEOUT_MS`
- `application_name` = `mlpa:{db_name}` (handy for `pg_stat_activity`)

## Timeout budgets

The idea: keep a tight default so a runaway query gets killed by Postgres even if
the client or event loop hangs (no connection pile-up). Then raise the budget
only for the few queries that legitimately need longer.

| Budget | Default | Used for |
|--------|---------|----------|
| `PG_STATEMENT_TIMEOUT_MS` | 3000 (3s) | pool default, every query unless raised |
| `PG_IDLE_IN_TX_TIMEOUT_MS` | 10000 (10s) | reaps sessions left idle mid-transaction |
| `PG_ADMIN_READ_TIMEOUT_MS` | 15000 (15s) | admin reads that full-scan the user table |
| `MLPA_ADMISSION_LOCK_TIMEOUT_MS` | 5000 (5s) | `lock_timeout` for the capacity row `FOR UPDATE` |
| `PG_COMMAND_TIMEOUT_S` | None | optional asyncpg client-side backstop, off by default |

All values are ms (except `PG_COMMAND_TIMEOUT_S`, which is seconds). 0 = unlimited.

### How a budget gets applied

Two ways:

1. **Pool-wide** via `server_settings` (the 3s `statement_timeout` and 10s
   idle-in-tx). This is the baseline for everything.
2. **Per-transaction** via `SET LOCAL`, using two context managers in
   `PGService`. `SET LOCAL` only lasts for the transaction, so the connection
   goes back to the pool defaults on release.

   - `statement_timeout(ms)` - raises `statement_timeout` AND idle-in-tx to the
     same `ms`. idle-in-tx has to match, otherwise the 10s reaper could kill a
     transaction we deliberately gave a longer budget.
   - `admission_transaction()` - the capacity gate path. Sets `lock_timeout` =
     `MLPA_ADMISSION_LOCK_TIMEOUT_MS`, and `statement_timeout` = `lock_timeout +
     PG_STATEMENT_TIMEOUT_MS` (so 5s + 3s = 8s). The statement budget has to sit
     above the lock budget, because Postgres counts lock-wait time toward
     `statement_timeout`. If it didn't, the 3s default would cap the lock wait
     before `lock_timeout` ever fired.

### Which query uses which budget

| Budget | Queries |
|--------|---------|
| default 3s | challenge + key CRUD, `get_user`, `update_user_budget`, `block_user`, `create_budget` upsert, `has_managed_user_rows` (PK lookup) |
| admin-read 15s | `list_users` (COUNT(*) + deep OFFSET), `count_users_by_service_type` (GROUP BY `split_part`) |
| admission 8s | `admit_managed_base_identity`, `maybe_release_managed_base_identity_if_no_managed_users` |

The admin-read ones all hit the same problem: the `user_id` is
`base:service_type`, so any filter or group on the service-type part uses
`split_part`/`position`, which is unindexable. That means a full-table scan that
grows with the user base and can blow past 3s. So they get a bigger budget
instead.

## In-process caches

Two per-pod caches (`src/mlpa/core/ttl_cache.py`). Set a TTL to 0 to turn one off.

| Cache | Setting | Default | What |
|-------|---------|---------|------|
| `get_user` | `GET_USER_CACHE_TTL_S`, `GET_USER_CACHE_MAX_SIZE` | 30s, 10,000 users | the user row read on every inference request |
| `user_counts_by_service_type` | `USER_COUNTS_CACHE_TTL_S` | 60s | the admin dashboard's full-scan counts |

- Only existing users are cached, so a new user is always found straight away.
- A block, unblock or budget change clears the cache on the pod that handled
  it. Other pods can take up to `GET_USER_CACHE_TTL_S` to see it.
- `mlpa_cache_lookups_total{cache, result}` counts hits and misses. Misses are
  the queries that reached the DB.

### Cross-pool read ordering

The capacity release path reads from the litellm pool and then opens
a transaction on the app_attest pool. That read always happens BEFORE the
app_attest transaction opens. If you did it inside, the app_attest session would
sit idle-in-transaction across the cross-pool `await`, and the idle-in-tx reaper
could kill it (aborting the work and leaking a capacity claim). See
`maybe_release_managed_base_identity_if_no_managed_users`.

### Client-side backstop

`PG_COMMAND_TIMEOUT_S` is asyncpg's own client-side cancel and it's off by
default. Careful: it is NOT relaxed by the per-transaction `SET LOCAL` budgets. If
you turn it on, set it above `PG_ADMIN_READ_TIMEOUT_MS` (15s) or it
will cancel the admin reads.

### Where each timeout actually applies

The per-session `server_settings` above are what this doc used to describe:
set on MLPA's own connection pools at connect time, MLPA-only, per-session.

That mechanism breaks under PgBouncer's transaction pooling.
`statement_timeout` and `idle_in_transaction_session_timeout` aren't
`GUC_REPORT` parameters, so PgBouncer can't replay them onto a pooled backend
connection. `track_extra_parameters` in pgbouncer.ini doesn't help here even
with both listed - per [PgBouncer's own config docs](https://www.pgbouncer.org/config.html),
it only tracks parameters Postgres reports back to the client, and these two
aren't in that set ([AIPLAT-1026](https://mozilla-hub.atlassian.net/browse/AIPLAT-1026)).

`scripts/migrate-app-attest-database.sh` sets both timeout defaults on the
migration login at the end of the job when `PG_STATEMENT_TIMEOUT_MS` is
nonzero. It resets both role settings when the value is unset or zero. With
separate roles, set the runtime defaults during role provisioning, or enable
`MLPA_MANAGE_RUNTIME_TIMEOUTS=true` alongside `MLPA_RUNTIME_ROLE` to have the
job apply the same settings to the runtime role. This option requires the
migration login to have permission to alter the runtime role.

PostgreSQL applies role defaults to new sessions for that role, including
PgBouncer's backend connections. Direct sessions can override the defaults
with session settings.

Most llm-proxy jobs on the shared role already set their own
`PGOPTIONS -c statement_timeout=...`, which wins over the role default.
Prisma-based jobs (LiteLLM's migrations) can't do that - Prisma has no
`statement_timeout` connection param and doesn't honor `PGOPTIONS` - so they
inherit the role default with no per-job override available.

## Capacity sweep

The sweep frees claims not seen within `MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS`
(plus grace, see below) and keeps `current_identities` in step. It lives in
the DB as `mlpa_expire_inactive_claims(capacity_id)` (migration
`a7d4e2c91b38`), MLPA doesn't run it. Something outside MLPA calls it every
10 min, once per pool (1 = user, 2 = guest).

What one call does, in one transaction:

1. `UPDATE mlpa_user_capacity SET last_swept_at = NOW()` for the pool. This
   locks the capacity row before any claim row, the same order as admission,
   so they can't deadlock.
2. DELETE the expired claims and decrement `current_identities` by exactly
   the rows deleted. A claim touched meanwhile no longer matches the DELETE,
   and a claim released meanwhile isn't counted twice.
3. Returns how many claims it freed. Raises if the row is missing or
   `sweep_window_seconds` is NULL (MLPA never started), so the cron fails
   loudly instead of doing nothing.

The cutoff is `sweep_window_seconds`, which MLPA writes on startup:
`MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS` plus one touch interval (24h, or half
the window if shorter). `last_seen_at` is bumped at most once per touch
interval per pod, so it can lag the last request by that much. Keeping it in
the row means the cron doesn't need MLPA config.

Two calls run back to back don't double count: the second waits for the row
lock, then finds nothing to delete. So overlapping runs are safe.

### Who calls it

A k8s CronJob in `dataservices-infra`, every 10 min. The MLPA image already
has `psql`, and the Job uses the same DB env vars as the migration Job. Each
`-c` is its own transaction, so a guest sweep failure doesn't roll back the
user one. With `ON_ERROR_STOP`, a user sweep failure skips the guest one:

```bash
PGOPTIONS="-c statement_timeout=30s" psql -v ON_ERROR_STOP=1 \
  -c "SELECT mlpa_expire_inactive_claims(1)" \
  -c "SELECT mlpa_expire_inactive_claims(2)"
```

CronJob settings: `schedule: "*/10 * * * *"`, `concurrencyPolicy: Forbid`,
`activeDeadlineSeconds: 120`, `backoffLimit: 1`, `startingDeadlineSeconds`
unset or >= 10 (the controller checks every 10s).

k8s runs a CronJob "approximately once" per schedule, so a run can be skipped
or doubled ([docs](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/#job-creation)).
Both are fine here: a doubled run frees nothing the second time, and a skipped
one only frees slots 10 min later on a 30d window.

### Monitoring

`mlpa_capacity_last_swept_timestamp_seconds{pool}` is read from
`last_swept_at` on each `/metrics` scrape. Alert when it's older than 30 min,
or missing (NULL `last_swept_at` = never swept, so the gauge isn't set):

```promql
time() - max by (pool) (mlpa_capacity_last_swept_timestamp_seconds) > 1800
or absent(mlpa_capacity_last_swept_timestamp_seconds{pool="user"})
or absent(mlpa_capacity_last_swept_timestamp_seconds{pool="guest"})
```

If the sweep stops, nothing breaks right away: admissions keep the stored
count, and inactive users just don't free their slot until it runs again.

### Fixing a drifted counter

The decrement keeps the counter exact, so there's no recount on a schedule.
If it ever drifts (e.g. a manual DELETE), recount by hand:

```sql
UPDATE mlpa_user_capacity c SET current_identities =
  (SELECT COUNT(*) FROM mlpa_user_capacity_identities i WHERE i.capacity_id = c.id);
```

## Migrations

Alembic manages the `app_attest` DB only. LiteLLM manages its own schema.

```bash
uv run alembic upgrade head      # apply
uv run alembic downgrade -1      # roll back one
uv run alembic revision -m "..." # new migration
```

The `mlpa_user_capacity*` tables are created by migration. `ensure_capacity_state()`
seeds their rows on startup and a cron sweeps them, see [Capacity sweep](#capacity-sweep). Deploy runs
`scripts/migrate-app-attest-database.sh` with `-x sqlalchemy.url=...`.

### Schema check on pod startup

Argo CD skips the migration Job on a partial sync, so new code can roll out
against an old schema. `scripts/check_app_attest_migrations.py` runs as an init
container and holds each new pod until the schema has been migrated. Old pods
keep serving in the meantime. A schema newer than the image passes, so
rollbacks aren't blocked.

Pods stuck in `Init` logging `is behind` mean the Job didn't run: do a full
sync, not a partial one.

### Rollback procedure

[AIPLAT-1189](https://mozilla-hub.atlassian.net/browse/AIPLAT-1189) covers the
full context. `migrate-app-attest-database.sh` is forward-only, it runs
`upgrade head` and aborts on any error, there's no downgrade path in that
script. If a deploy needs to be rolled back and it included an app_attest
migration:

1. Revert the code on `main` (git revert + Argo sync), same as any other
   rollback.
2. Check whether the migration applied before the deploy failed:
   `alembic -c alembic.ini -x sqlalchemy.url=... current`. If it's still on
   the old revision, there's nothing to undo, stop here. The rollback script
   also prints the current revision again before it asks you to confirm.
3. If it did apply, step 4 runs `kubectl apply` directly against the
   cluster, bypassing ArgoCD. If you get a permissions error, run
   `mzcld jit elevate "AIPLAT-1189 rollback"` for temporary access
   (`mzcld jit state` / `mzcld jit revoke` to check/drop it).
4. Render and apply the `mlpa-rollback` job (`dataservices-infra`) directly
   against the cluster. `TARGET` defaults to `-1`, one revision back, set it
   to a specific revision if you need to go further:

   ```
   helm template k8s/llm-proxy -f k8s/llm-proxy/values-<env>.yaml \
     --set mozcloud.tasks.jobs.mlpa-rollback.enabled=true \
     --set-string mozcloud.tasks.jobs.mlpa-rollback.containers.mlpa-appattest-rollback.envVars.TARGET=-1 \
     | kubectl apply -f -
   ```

   The job runs `scripts/rollback-app-attest-database.sh` under whatever
   image tag is currently configured, that's fine: Alembic migration files
   are append-only, nobody edits a merged migration's `downgrade()` after the
   fact, so any image build that shipped the migration you're rolling back
   contains the identical downgrade code. What matters is `TARGET` (the
   revision), not which image tag runs it.
5. Confirm the app comes up healthy against the downgraded schema before
   considering the rollback done.

This only covers `app_attest` (the DB MLPA's Alembic manages). `litellm` runs
its own Prisma-based migration job, owned by LiteLLM, not this repo. Don't
assume this script touches it, check with the LiteLLM side separately.

Every migration in `alembic/versions/` should stay additive (expand/contract:
add a nullable column, backfill, only drop/rename in a later migration once
nothing reads the old shape). That's what makes step 3 above safe to run. See
`5b4ed32c7b2b_add_counter_to_public_keys.py` for an example, and
CONTRIBUTING.md for the full checklist.

## Startup work

The `lifespan` in `run.py` does two DB things on boot:

1. `litellm_pg.create_budget()` - upsert all budget tiers from config.
2. `app_attest_pg.ensure_capacity_state()` - seed the singleton capacity row
   (fatal if it fails, without the row every admission 500s), including
   `sweep_window_seconds` for the sweep, see [Capacity sweep](#capacity-sweep).
