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


async def test_mark_active_touches_when_cap_off(service, mocker):
    # Claims stay current with the cap off, so the count is right once it's on.
    mocker.patch.object(env, "MLPA_ENFORCE_SIGNIN_CAP", False)

    assert await service.mark_active("u1", USER_CAPACITY_ID) is True

    service.pg.execute.assert_awaited_once()


def test_touch_ttl_capped_at_half_window(mocker):
    mocker.patch.object(env, "MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS", 3600)
    assert AppAttestPGService(MagicMock())._active_claims._ttl_s == 1800


def _sweep_conn(mocker, won: dict[int, bool], expired: int = 3) -> list[str]:
    steps: list[str] = []
    conn = MagicMock()
    conn.transaction.return_value.__aenter__ = AsyncMock(return_value=None)
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=None)

    async def lease(sql, capacity_id, interval_s):
        assert "last_swept_at" in sql
        steps.append(f"lease:{capacity_id}")
        return 1 if won[capacity_id] else None

    async def delete_decrement(sql, capacity_id, window_s):
        if "DELETE FROM mlpa_user_capacity_identities" not in sql:
            return None
        assert "current_identities - (SELECT count(*) FROM expired)" in sql
        assert window_s == env.MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS
        steps.append(f"sweep:{capacity_id}")
        return expired

    async def execute(sql, *args):
        if "COUNT(*)" in sql:
            steps.append(f"recount:{args[0]}")
        return "OK"

    conn.fetchval = AsyncMock(side_effect=delete_decrement)
    conn.execute = AsyncMock(side_effect=execute)
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    pool.fetchval = AsyncMock(side_effect=lease)
    mocker.patch.object(PGService, "pool", new=pool)
    return steps


async def test_sweep_only_on_lease_win_and_decrements(mocker, metrics_spy):
    steps = _sweep_conn(mocker, {USER_CAPACITY_ID: True, GUEST_CAPACITY_ID: False})

    await AppAttestPGService(MagicMock()).expire_inactive_claims()

    assert steps == [
        f"lease:{USER_CAPACITY_ID}",
        f"sweep:{USER_CAPACITY_ID}",
        f"lease:{GUEST_CAPACITY_ID}",
    ]
    assert metrics_spy.value("capacity_claims_expired_total", pool="user") == 3
    assert metrics_spy.value("capacity_claims_expired_total", pool="guest") == 0


async def test_sweep_recounts_only_when_asked(mocker):
    steps = _sweep_conn(mocker, {USER_CAPACITY_ID: True, GUEST_CAPACITY_ID: True})
    service = AppAttestPGService(MagicMock())

    await service.expire_inactive_claims()
    assert not [s for s in steps if s.startswith("recount")]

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
