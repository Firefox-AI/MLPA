"""Active-user capacity (AIPLAT-1815): touch on request, sweep of inactive claims."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from mlpa.core.config import (
    ERROR_CODE_MAX_USERS_REACHED,
    GUEST_CAPACITY_ID,
    USER_CAPACITY_ID,
    env,
)
from mlpa.core.services.app_attest_pg_service import AppAttestPGService
from mlpa.core.services.pg_service import PGService


@pytest.fixture
def service(mocker):
    mocker.patch.object(env, "MLPA_ENFORCE_SIGNIN_CAP", True)
    svc = AppAttestPGService(MagicMock())
    svc.pg = MagicMock()
    svc.pg.execute = AsyncMock(return_value="UPDATE 1")
    svc.admit_managed_base_identity = AsyncMock(return_value=(True, True))
    return svc


async def test_mark_active_touches_once_per_interval(service):
    assert await service.mark_active("u1", USER_CAPACITY_ID) is True
    assert await service.mark_active("u1", USER_CAPACITY_ID) is True

    service.pg.execute.assert_awaited_once()
    assert "last_seen_at = NOW()" in service.pg.execute.call_args.args[0]
    service.admit_managed_base_identity.assert_not_awaited()


async def test_mark_active_rejection_is_not_cached(service):
    service.pg.execute.return_value = "UPDATE 0"
    service.admit_managed_base_identity.return_value = (False, False)

    assert await service.mark_active("u1", USER_CAPACITY_ID) is False
    service.admit_managed_base_identity.return_value = (True, True)
    assert await service.mark_active("u1", USER_CAPACITY_ID) is True

    assert service.admit_managed_base_identity.await_count == 2
    service.admit_managed_base_identity.assert_awaited_with("u1", USER_CAPACITY_ID)


async def test_mark_active_skips_db_when_cap_off(service, mocker):
    mocker.patch.object(env, "MLPA_ENFORCE_SIGNIN_CAP", False)

    assert await service.mark_active("u1", USER_CAPACITY_ID) is True

    service.pg.execute.assert_not_awaited()


def _sweep_conn(mocker, deleted: str) -> list[str]:
    steps: list[str] = []
    conn = MagicMock()
    conn.transaction.return_value.__aenter__ = AsyncMock(return_value=None)
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=None)

    async def execute(sql, *args):
        if "DELETE FROM mlpa_user_capacity_identities" in sql:
            assert args == (args[0], env.MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS)
            steps.append(f"delete:{args[0]}")
            return deleted
        if "UPDATE mlpa_user_capacity\n" in sql:
            steps.append(f"recount:{args[0]}")
        return "OK"

    async def fetchrow(sql, *args):
        steps.append(f"lock:{args[0]}")

    conn.execute = AsyncMock(side_effect=execute)
    conn.fetchrow = AsyncMock(side_effect=fetchrow)
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    mocker.patch.object(PGService, "pool", new=pool)
    return steps


async def test_sweep_deletes_by_window_then_recounts_under_lock(mocker, metrics_spy):
    steps = _sweep_conn(mocker, "DELETE 3")

    await AppAttestPGService(MagicMock()).expire_inactive_claims()

    assert steps == [
        f"delete:{USER_CAPACITY_ID}",
        f"lock:{USER_CAPACITY_ID}",
        f"recount:{USER_CAPACITY_ID}",
        f"delete:{GUEST_CAPACITY_ID}",
        f"lock:{GUEST_CAPACITY_ID}",
        f"recount:{GUEST_CAPACITY_ID}",
    ]
    assert metrics_spy.value("capacity_claims_expired_total", pool="user") == 3
    assert metrics_spy.value("capacity_claims_expired_total", pool="guest") == 3


async def test_sweep_skips_recount_when_nothing_expired(mocker):
    steps = _sweep_conn(mocker, "DELETE 0")
    service = AppAttestPGService(MagicMock())

    await service.expire_inactive_claims()
    assert steps == [f"delete:{USER_CAPACITY_ID}", f"delete:{GUEST_CAPACITY_ID}"]

    steps.clear()
    await service.expire_inactive_claims(recount=True)
    assert f"recount:{USER_CAPACITY_ID}" in steps
    assert f"recount:{GUEST_CAPACITY_ID}" in steps


async def test_existing_user_rejected_when_expired_and_cap_full(mocker):
    from mlpa.core.utils import get_or_create_user

    mocker.patch(
        "mlpa.core.utils.litellm_pg", AsyncMock(get_user=AsyncMock(return_value={}))
    )
    mocker.patch.object(env, "MLPA_ENFORCE_SIGNIN_CAP", True)
    app_attest_pg = mocker.patch("mlpa.core.utils.app_attest_pg", AsyncMock())
    app_attest_pg.mark_active.return_value = False

    with pytest.raises(HTTPException) as exc:
        await get_or_create_user("u1:ai")

    assert exc.value.status_code == 403
    assert exc.value.detail == {"error": ERROR_CODE_MAX_USERS_REACHED}


async def test_existing_user_served_when_touch_fails(mocker):
    from mlpa.core.utils import get_or_create_user

    user = {"user_id": "u1:ai"}
    mocker.patch(
        "mlpa.core.utils.litellm_pg", AsyncMock(get_user=AsyncMock(return_value=user))
    )
    mocker.patch.object(env, "MLPA_ENFORCE_SIGNIN_CAP", True)
    app_attest_pg = mocker.patch("mlpa.core.utils.app_attest_pg", AsyncMock())
    app_attest_pg.mark_active.side_effect = RuntimeError("db down")

    assert await get_or_create_user("u1:ai") == [user, False]
