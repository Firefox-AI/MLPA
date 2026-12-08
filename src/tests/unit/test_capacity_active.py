"""Active-user capacity (AIPLAT-1815): touch on request, sweep of inactive claims."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from mlpa.core.config import (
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


@pytest.mark.parametrize("enforced", [True, False])
async def test_mark_active_touches_once_per_interval(service, mocker, enforced):
    # Claims stay current with the cap off, so the count is right once it's on.
    mocker.patch.object(env, "MLPA_ENFORCE_SIGNIN_CAP", enforced)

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


async def test_mark_active_fails_open_when_touch_raises(service):
    service.pg.execute.side_effect = ConnectionError("db down")

    assert await service.mark_active("u1", USER_CAPACITY_ID) is True
    service.pg.execute.side_effect = None
    assert await service.mark_active("u1", USER_CAPACITY_ID) is True
    assert service.pg.execute.await_count == 2


async def test_mark_active_fails_open_and_bounds_stalled_touches(mocker):
    mod = "mlpa.core.services.app_attest_pg_service"
    mocker.patch(f"{mod}.CAPACITY_TOUCH_TIMEOUT_S", 0.01)
    mocker.patch(f"{mod}.CAPACITY_TOUCH_MAX_LOADING", 4)
    service = AppAttestPGService(MagicMock())
    db_back = asyncio.Event()
    started = finished = 0
    all_finished = asyncio.Event()

    async def stalled(*_args):
        nonlocal started, finished
        started += 1
        await db_back.wait()
        finished += 1
        if finished == started:
            all_finished.set()
        return True

    service._touch_or_admit = stalled

    results = await asyncio.gather(
        *(service.mark_active(f"u{i}", USER_CAPACITY_ID) for i in range(32))
    )

    assert results == [True] * 32
    assert started == 4

    db_back.set()
    await asyncio.wait_for(all_finished.wait(), 1)
    service._touch_or_admit = AsyncMock(return_value=None)
    assert await service.mark_active("u-new", USER_CAPACITY_ID) is False


async def test_mark_active_touches_with_unlimited_statement_timeout(service, mocker):
    # 0 means unlimited for PG; the touch deadline must not inherit it.
    mocker.patch.object(env, "PG_STATEMENT_TIMEOUT_MS", 0)

    assert await service.mark_active("u1", USER_CAPACITY_ID) is True
    service.pg.execute.assert_awaited_once()


async def test_signup_cap_status_reads_both_capacity_rows(mocker):
    mocker.patch.object(env, "MLPA_ENFORCE_SIGNIN_CAP", True)
    mocker.patch.object(env, "MLPA_ENFORCE_GUEST_CAP", False)
    mocker.patch.object(env, "MLPA_CAPPED_SERVICE_TYPES", {"memories", "ai"})
    mocker.patch.object(env, "MLPA_GUEST_SERVICE_TYPES", {"s2s"})
    updated_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    pool = MagicMock()
    pool.fetch = AsyncMock(
        return_value=[
            {
                "id": USER_CAPACITY_ID,
                "max_identities": 100,
                "current_identities": 40,
                "updated_at": updated_at,
            },
            {
                "id": GUEST_CAPACITY_ID,
                "max_identities": 50,
                "current_identities": 7,
                "updated_at": updated_at,
            },
        ]
    )
    mocker.patch.object(PGService, "pool", new=pool)

    status = await AppAttestPGService(MagicMock()).get_signup_cap_status()

    assert status == {
        "enforce_signin_cap": True,
        "capped_service_types": ["ai", "memories"],
        "max_signed_in_users": 100,
        "current_managed_identities": 40,
        "slots_remaining": 60,
        "capacity_updated_at": updated_at.isoformat(),
        "capacity_row_missing": False,
        "enforce_guest_cap": False,
        "guest_service_types": ["s2s"],
        "max_guests": 50,
        "current_guests": 7,
    }
