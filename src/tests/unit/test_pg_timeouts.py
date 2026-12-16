import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mlpa.core.config import GUEST_CAPACITY_ID, USER_CAPACITY_ID, Env, env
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


async def test_ensure_capacity_state_guest_seed_failure_is_logged(mocker):
    """Guest row seed failing (e.g. old CHECK id = 1) must not crash startup."""
    conn = _mock_maintenance_conn()

    async def execute(sql, *args):
        if "max_identities" in sql and args[0] == 2:
            raise RuntimeError("violates check constraint")
        return "DELETE 0"

    conn.execute = AsyncMock(side_effect=execute)
    mocker.patch.object(PGService, "pool", new=_mock_pool(conn))
    log_error = mocker.patch("mlpa.core.services.app_attest_pg_service.logger.error")

    await AppAttestPGService(MagicMock()).ensure_capacity_state()

    assert "guest capacity seed failed" in log_error.call_args_list[0].args[0].lower()
