import os
from unittest.mock import AsyncMock, MagicMock, patch

from mlpa.core.config import Env, env
from mlpa.core.services.app_attest_pg_service import AppAttestPGService
from mlpa.core.services.litellm_pg_service import LiteLLMPGService
from mlpa.core.services.pg_service import PGService


async def test_connect_passes_timeout_server_settings(mocker):
    """The pool is created with server-enforced statement / idle-in-tx timeouts."""
    create_pool = mocker.patch(
        "mlpa.core.services.pg_service.asyncpg.create_pool",
        new=AsyncMock(return_value=MagicMock()),
    )

    service = PGService("some_db")
    await service.connect()

    _, kwargs = create_pool.call_args
    server_settings = kwargs["server_settings"]
    assert server_settings["statement_timeout"] == f"{env.PG_STATEMENT_TIMEOUT_MS}ms"
    assert server_settings["idle_in_transaction_session_timeout"] == (
        f"{env.PG_IDLE_IN_TX_TIMEOUT_MS}ms"
    )
    assert server_settings["application_name"] == "mlpa:some_db"
    assert kwargs["command_timeout"] == env.PG_COMMAND_TIMEOUT_S


async def test_connect_respects_per_pool_statement_timeout_override(mocker):
    """A subclass/per-pool override flows into server_settings."""
    create_pool = mocker.patch(
        "mlpa.core.services.pg_service.asyncpg.create_pool",
        new=AsyncMock(return_value=MagicMock()),
    )

    service = PGService("some_db", statement_timeout_ms=1234)
    await service.connect()

    _, kwargs = create_pool.call_args
    assert kwargs["server_settings"]["statement_timeout"] == "1234ms"


async def test_connect_omits_search_path_by_default(mocker):
    """Without a search_path the pool keeps the Postgres default (public)."""
    create_pool = mocker.patch(
        "mlpa.core.services.pg_service.asyncpg.create_pool",
        new=AsyncMock(return_value=MagicMock()),
    )

    service = PGService("some_db")
    await service.connect()

    _, kwargs = create_pool.call_args
    assert "search_path" not in kwargs["server_settings"]
    assert "init" not in kwargs
    assert "reset" not in kwargs


async def test_connect_sets_search_path_with_set_not_startup_param(mocker):
    """search_path is SET on connect (PgBouncer ignores it as a startup param)."""
    create_pool = mocker.patch(
        "mlpa.core.services.pg_service.asyncpg.create_pool",
        new=AsyncMock(return_value=MagicMock()),
    )

    service = PGService("some_db", search_path="public_e5b8f2c4a913")
    await service.connect()

    _, kwargs = create_pool.call_args
    assert "search_path" not in kwargs["server_settings"]

    conn = MagicMock(execute=AsyncMock())
    await kwargs["init"](conn)
    conn.execute.assert_awaited_once_with('SET search_path TO "public_e5b8f2c4a913";')


async def test_reset_reapplies_search_path_after_reset_all(mocker):
    """The release reset re-SETs search_path after asyncpg's RESET ALL."""
    create_pool = mocker.patch(
        "mlpa.core.services.pg_service.asyncpg.create_pool",
        new=AsyncMock(return_value=MagicMock()),
    )

    service = PGService("some_db", search_path="public_e5b8f2c4a913")
    await service.connect()

    _, kwargs = create_pool.call_args
    conn = MagicMock(
        execute=AsyncMock(),
        get_reset_query=MagicMock(return_value="CLOSE ALL;\nRESET ALL;"),
    )
    await kwargs["reset"](conn)
    conn.execute.assert_awaited_once_with(
        'CLOSE ALL;\nRESET ALL;\nSET search_path TO "public_e5b8f2c4a913";'
    )


def test_app_attest_pool_uses_app_attest_db_schema(mocker):
    """APP_ATTEST_DB_SCHEMA pins only the app_attest pool's search_path."""
    mocker.patch.object(env, "APP_ATTEST_DB_SCHEMA", "public_e5b8f2c4a913")

    assert AppAttestPGService(MagicMock()).search_path == "public_e5b8f2c4a913"
    assert LiteLLMPGService().search_path is None


def test_app_attest_pool_sets_public_without_pgroll_migration(mocker):
    """With no pgroll version schema, app_attest still sets public explicitly."""
    mocker.patch.object(env, "APP_ATTEST_DB_SCHEMA", None)
    mocker.patch(
        "mlpa.core.services.app_attest_pg_service.app_attest_schema",
        return_value=None,
    )

    assert AppAttestPGService(MagicMock()).search_path == "public"


def _mock_maintenance_conn():
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.executemany = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchrow = AsyncMock(return_value={"?column?": 1})
    conn.fetchval = AsyncMock(return_value=0)
    conn.transaction.return_value.__aenter__ = AsyncMock(return_value=None)
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=None)
    return conn


def _mock_pool(conn):
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    return pool


def _set_local_calls(conn, guc):
    return [
        call.args[0]
        for call in conn.execute.call_args_list
        if call.args and f"SET LOCAL {guc}" in call.args[0]
    ]


async def test_admission_transaction_sets_lock_and_statement_timeout(mocker):
    """admission_transaction lifts lock_timeout and a statement_timeout above it."""
    conn = _mock_maintenance_conn()
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))

    service = PGService("some_db")
    async with service.admission_transaction() as yielded:
        assert yielded is conn

    assert _set_local_calls(conn, "lock_timeout")
    stmt_calls = _set_local_calls(conn, "statement_timeout")
    assert stmt_calls
    # statement_timeout must exceed lock_timeout, so the lock wait is governed
    # by lock_timeout and not capped by the tight pool default.
    expected = env.MLPA_ADMISSION_LOCK_TIMEOUT_MS + env.PG_STATEMENT_TIMEOUT_MS
    assert f"{expected}ms" in stmt_calls[0]
    # idle-in-tx is lifted to match so the reaper can't abort the transaction.
    idle_calls = _set_local_calls(conn, "idle_in_transaction_session_timeout")
    assert idle_calls
    assert f"{expected}ms" in idle_calls[0]


async def test_statement_timeout_lifts_statement_and_idle_in_tx(mocker):
    """statement_timeout() lifts statement_timeout and idle-in-tx to the same
    budget, so the pool reaper can't abort a transaction we gave a longer budget."""
    conn = _mock_maintenance_conn()
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))

    service = PGService("some_db")
    async with service.statement_timeout(15000) as yielded:
        assert yielded is conn

    stmt_calls = _set_local_calls(conn, "statement_timeout")
    assert stmt_calls
    assert "15000ms" in stmt_calls[0]
    idle_calls = _set_local_calls(conn, "idle_in_transaction_session_timeout")
    assert idle_calls
    assert "15000ms" in idle_calls[0]


async def test_count_users_by_service_type_uses_admin_read_timeout(mocker):
    """The unindexable full-table GROUP BY runs under the admin-read timeout, not 3s."""
    from mlpa.core.services.litellm_pg_service import LiteLLMPGService

    conn = _mock_maintenance_conn()
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))

    service = LiteLLMPGService()
    await service.count_users_by_service_type()

    timeout_calls = _set_local_calls(conn, "statement_timeout")
    assert timeout_calls
    assert str(env.PG_ADMIN_READ_TIMEOUT_MS) in timeout_calls[0]
    conn.fetch.assert_awaited_once()


async def test_list_users_uses_admin_read_timeout(mocker):
    """The full-table COUNT(*) + deep OFFSET page run under the admin-read timeout."""
    from mlpa.core.services.litellm_pg_service import LiteLLMPGService

    conn = _mock_maintenance_conn()
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))

    service = LiteLLMPGService()
    await service.list_users()

    timeout_calls = _set_local_calls(conn, "statement_timeout")
    assert timeout_calls
    assert str(env.PG_ADMIN_READ_TIMEOUT_MS) in timeout_calls[0]


async def test_list_managed_base_identities_uses_maintenance_timeout(mocker):
    """The heavy reconciliation read runs under the maintenance timeout, not the 3s default."""
    from mlpa.core.services.litellm_pg_service import LiteLLMPGService

    conn = _mock_maintenance_conn()
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))

    service = LiteLLMPGService()
    await service.list_managed_base_identities(["ai"])

    timeout_calls = _set_local_calls(conn, "statement_timeout")
    assert timeout_calls
    assert str(env.PG_MAINTENANCE_STATEMENT_TIMEOUT_MS) in timeout_calls[0]
    conn.fetch.assert_awaited_once()


async def test_ensure_capacity_state_reads_identities_before_reconcile_transaction(
    mocker,
):
    """The cross-pool litellm read must land after the self-contained seed
    transaction and before the claim rebuild (DELETE), so no session ever sits
    idle-in-transaction across the cross-pool await."""
    order: list[str] = []

    litellm_pg = MagicMock()

    async def _list(*_args, **_kwargs):
        order.append("read")
        return []

    litellm_pg.list_managed_base_identities = _list

    conn = _mock_maintenance_conn()

    async def _execute(sql, *_args, **_kwargs):
        order.append(f"exec:{sql.strip()}")

    conn.execute = AsyncMock(side_effect=_execute)
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))

    service = AppAttestPGService(litellm_pg)
    await service.ensure_capacity_state()

    assert order.count("read") == 1
    read_idx = order.index("read")

    # The claim rebuild (DELETE) must come strictly after the cross-pool read.
    delete_idx = next(
        i for i, step in enumerate(order) if step.startswith("exec:DELETE")
    )
    assert read_idx < delete_idx

    # The seed commits in its own transaction before the read.
    assert any(
        step.startswith("exec:INSERT INTO mlpa_user_capacity ") for step in order
    )


async def test_ensure_capacity_state_raises_maintenance_timeout(mocker):
    """Reconciliation lifts the tight pool timeout via SET LOCAL for its transaction."""
    litellm_pg = MagicMock()
    litellm_pg.list_managed_base_identities = AsyncMock(return_value=[])

    service = AppAttestPGService(litellm_pg)

    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.executemany = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"?column?": 1})
    conn.fetchval = AsyncMock(return_value=0)

    # async context managers for pool.acquire() and conn.transaction()
    conn.transaction.return_value.__aenter__ = AsyncMock(return_value=None)
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=None)

    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)

    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    mocker.patch.object(PGService, "pool", new=pool)

    await service.ensure_capacity_state()

    set_local_calls = [
        call.args[0]
        for call in conn.execute.call_args_list
        if call.args and "SET LOCAL statement_timeout" in call.args[0]
    ]
    assert set_local_calls, "expected a SET LOCAL statement_timeout in reconciliation"
    assert str(env.PG_MAINTENANCE_STATEMENT_TIMEOUT_MS) in set_local_calls[0]


async def test_ensure_capacity_state_reconcile_failure_is_best_effort(mocker):
    """A reconciliation failure is logged and swallowed, not raised: the seed is
    fatal, but reconciliation is best-effort, so ensure_capacity_state must
    return normally rather than crash startup."""
    litellm_pg = MagicMock()
    # The cross-pool read inside _reconcile_capacity_claims blows up.
    litellm_pg.list_managed_base_identities = AsyncMock(
        side_effect=RuntimeError("litellm pool unavailable")
    )

    service = AppAttestPGService(litellm_pg)

    conn = _mock_maintenance_conn()
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))
    log_error = mocker.patch("mlpa.core.services.app_attest_pg_service.logger.error")

    # Must not raise despite reconciliation failing.
    await service.ensure_capacity_state()

    # The seed transaction still ran (singleton row upserted)...
    seed_calls = [
        call.args[0]
        for call in conn.execute.call_args_list
        if call.args and "INSERT INTO mlpa_user_capacity " in call.args[0]
    ]
    assert seed_calls, "seed must run before best-effort reconciliation"

    # ...and the failure was logged rather than propagated.
    log_error.assert_called_once()
    assert "reconciliation failed" in log_error.call_args.args[0].lower()


async def test_ensure_capacity_state_guest_seed_failure_is_logged(mocker):
    """Guest row seed failing (e.g. old CHECK id = 1) must not crash startup."""
    litellm_pg = MagicMock()
    litellm_pg.list_managed_base_identities = AsyncMock(return_value=[])
    service = AppAttestPGService(litellm_pg)

    conn = _mock_maintenance_conn()

    async def execute(sql, *args):
        if "INSERT INTO mlpa_user_capacity " in sql and args[0] == 2:
            raise RuntimeError("violates check constraint")

    conn.execute = AsyncMock(side_effect=execute)
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))
    log_error = mocker.patch("mlpa.core.services.app_attest_pg_service.logger.error")

    await service.ensure_capacity_state()

    assert "guest capacity seed failed" in log_error.call_args_list[0].args[0].lower()
