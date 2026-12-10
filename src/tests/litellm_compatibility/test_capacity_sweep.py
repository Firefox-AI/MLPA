"""Capacity sweep against the real app_attest Postgres (AIPLAT-1815)."""

import uuid
from unittest.mock import MagicMock

import asyncpg
import pytest

from mlpa.core.config import GUEST_CAPACITY_ID, USER_CAPACITY_ID, env
from mlpa.core.services.app_attest_pg_service import AppAttestPGService

POOLS = (USER_CAPACITY_ID, GUEST_CAPACITY_ID)


@pytest.fixture
async def app_attest(mocker):
    """AppAttestPGService on a throwaway schema with copies of the capacity
    tables, so the sweep never touches real claims."""
    # Short window so the cutoff is exact: 3600s + 1800s touch grace = 5400s.
    mocker.patch.object(env, "MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS", 3600)
    schema = f"sweep_test_{uuid.uuid4().hex[:8]}"
    svc = AppAttestPGService(MagicMock())
    admin = await asyncpg.connect(svc.db_url)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        for table in ("mlpa_user_capacity", "mlpa_user_capacity_identities"):
            await admin.execute(
                f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)"
            )
        svc.pg = await asyncpg.create_pool(
            svc.db_url, server_settings={"search_path": f"{schema}, public"}
        )
        await svc.ensure_capacity_state()
        yield svc
    finally:
        if svc.pg is not None:
            await svc.pg.close()
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.close()


async def _seed(svc, capacity_id: int, name: str, idle_s: int) -> None:
    await svc.pool.execute(
        """
        INSERT INTO mlpa_user_capacity_identities
            (base_identity, capacity_id, created_at, last_seen_at)
        VALUES ($1, $2, NOW() - make_interval(secs => $3::int),
                NOW() - make_interval(secs => $3::int))
        """,
        name,
        capacity_id,
        idle_s,
    )


async def _state(svc, capacity_id: int) -> tuple[set[str], int]:
    names = await svc.pool.fetch(
        "SELECT base_identity FROM mlpa_user_capacity_identities"
        " WHERE capacity_id = $1",
        capacity_id,
    )
    current = await svc.pool.fetchval(
        "SELECT current_identities FROM mlpa_user_capacity WHERE id = $1",
        capacity_id,
    )
    return {r["base_identity"] for r in names}, current


async def _sweep(svc, capacity_id: int) -> int:
    return await svc.pool.fetchval(
        "SELECT mlpa_expire_inactive_claims($1)", capacity_id
    )


async def test_sweep_frees_expired_claims_per_pool(app_attest):
    for capacity_id in POOLS:
        await _seed(app_attest, capacity_id, f"expired-{capacity_id}", 5500)
        await _seed(app_attest, capacity_id, f"grace-{capacity_id}", 5300)
        await _seed(app_attest, capacity_id, f"fresh-{capacity_id}", 60)
    await app_attest.pool.execute(
        """
        UPDATE mlpa_user_capacity c SET last_swept_at = NULL,
            current_identities = (SELECT COUNT(*) FROM mlpa_user_capacity_identities i
                                  WHERE i.capacity_id = c.id)
        """
    )

    for capacity_id in POOLS:
        assert await _sweep(app_attest, capacity_id) == 1
        names, current = await _state(app_attest, capacity_id)
        assert names == {f"grace-{capacity_id}", f"fresh-{capacity_id}"}
        assert current == 2
        assert await app_attest.pool.fetchval(
            "SELECT last_swept_at IS NOT NULL FROM mlpa_user_capacity WHERE id = $1",
            capacity_id,
        )


async def test_sweep_fails_loudly_when_row_not_seeded(app_attest):
    await app_attest.pool.execute(
        "UPDATE mlpa_user_capacity SET sweep_window_seconds = NULL WHERE id = $1",
        USER_CAPACITY_ID,
    )
    with pytest.raises(asyncpg.RaiseError, match="not seeded"):
        await _sweep(app_attest, USER_CAPACITY_ID)
