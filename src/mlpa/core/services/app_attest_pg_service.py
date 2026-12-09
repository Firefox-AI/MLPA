import asyncio
from collections.abc import Collection
from typing import Literal

from fastapi import HTTPException

from mlpa.core.config import (
    GUEST_CAPACITY_ID,
    USER_CAPACITY_ID,
    capacity_settings,
    env,
)
from mlpa.core.logger import logger
from mlpa.core.prometheus_metrics import metrics
from mlpa.core.services.litellm_pg_service import LiteLLMPGService
from mlpa.core.services.pg_service import PGService
from mlpa.core.ttl_cache import AsyncTTLCache

CAPACITY_POOLS = {USER_CAPACITY_ID: "user", GUEST_CAPACITY_ID: "guest"}
# How long /metrics waits for the capacity query. statement_timeout can't fire
# when the DB stops answering, and a hung /metrics drops every MLPA metric
CAPACITY_GAUGE_REFRESH_TIMEOUT_S = 1.0
# A claim's last_seen_at is bumped at most this often per pod (or half the
# active window, if shorter).
CAPACITY_TOUCH_INTERVAL_S = 24 * 3600
CAPACITY_TOUCH_CACHE_MAX_SIZE = 100_000
# How long a request waits for its touch before failing open, and how many
# touches can run at once per pod (more fail open right away).
CAPACITY_TOUCH_TIMEOUT_S = 3.0
CAPACITY_TOUCH_MAX_LOADING = 100
CAPACITY_SWEEP_INTERVAL_S = 600


class AppAttestPGService(PGService):
    def __init__(self, litellm_pg: LiteLLMPGService):
        super().__init__(env.APP_ATTEST_DB_NAME)
        self.litellm_pg = litellm_pg
        self._capacity_refresh: asyncio.Task | None = None
        self._touch_ttl_s = min(
            CAPACITY_TOUCH_INTERVAL_S, env.MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS // 2
        )
        self._active_claims: AsyncTTLCache[str, bool] = AsyncTTLCache(
            "capacity_active_claim",
            ttl_s=self._touch_ttl_s,
            maxsize=CAPACITY_TOUCH_CACHE_MAX_SIZE,
        )
        self._touch_slots = asyncio.Semaphore(CAPACITY_TOUCH_MAX_LOADING)

    # Challenges #
    async def store_challenge(self, key_id_b64: str, challenge: str):
        try:
            await self.pool.fetchval(
                """
                INSERT INTO challenges (key_id_b64, challenge)
                VALUES ($1, $2)
                ON CONFLICT (key_id_b64) DO UPDATE SET
                challenge = EXCLUDED.challenge,
                created_at = NOW()
                RETURNING 1
                """,
                key_id_b64,
                challenge,
            )
        except Exception as e:
            logger.error(f"Error storing challenge: {e}")

    async def get_challenge(self, key_id_b64: str) -> dict | None:
        try:
            return await self.pool.fetchrow(
                "SELECT challenge, created_at FROM challenges WHERE key_id_b64 = $1",
                key_id_b64,
            )
        except Exception as e:
            logger.error(f"Error retrieving challenge: {e}")

    async def delete_challenge(self, key_id_b64: str):
        try:
            await self.pool.fetchval(
                "DELETE FROM challenges WHERE key_id_b64 = $1 RETURNING 1",
                key_id_b64,
            )
        except Exception as e:
            logger.error(f"Error deleting challenge: {e}")

    # Keys #
    async def store_key(self, key_id_b64: str, public_key_pem: str, counter: int):
        try:
            await self.pool.execute(
                """
                INSERT INTO public_keys (key_id_b64, public_key_pem, counter, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (key_id_b64) DO UPDATE SET
                public_key_pem = EXCLUDED.public_key_pem,
                counter = EXCLUDED.counter,
                updated_at = NOW()
                """,
                key_id_b64,
                public_key_pem,
                counter,
            )
        except Exception as e:
            logger.error(f"Error storing key: {e}")

    async def get_key(self, key_id_b64: str) -> dict | None:
        try:
            return await self.pool.fetchrow(
                "SELECT public_key_pem, counter FROM public_keys WHERE key_id_b64 = $1",
                key_id_b64,
            )
        except Exception as e:
            logger.error(f"Error retrieving key: {e}")
            return None

    async def update_key_counter(self, key_id_b64: str, counter: int):
        try:
            await self.pool.fetchval(
                """
                UPDATE public_keys
                SET counter = $2,
                    updated_at = NOW()
                WHERE key_id_b64 = $1 AND counter < $2
                RETURNING 1
                """,
                key_id_b64,
                counter,
            )
        except Exception as e:
            logger.error(f"Error updating key counter: {e}")

    async def delete_key(self, key_id_b64: str):
        try:
            await self.pool.execute(
                "DELETE FROM public_keys WHERE key_id_b64 = $1", key_id_b64
            )
        except Exception as e:
            logger.error(f"Error deleting key: {e}")

    async def ensure_capacity_state(self) -> None:
        """
        Seed the user and guest capacity rows. run_capacity_sweeps does the rest.

        The user seed is fatal on failure: without the row every admission 500s,
        so we let it crash startup. The guest seed only logs, so a missed
        c41d7e2a9f10 migration (CHECK id = 1) breaks guests, not every pod.
        """
        await self._seed_capacity_row(USER_CAPACITY_ID)
        try:
            await self._seed_capacity_row(GUEST_CAPACITY_ID)
        except Exception as e:
            logger.error(f"Guest capacity seed failed, is alembic at head? {e}")

    async def _seed_capacity_row(self, capacity_id: int) -> None:
        _enforced, max_identities, _types = capacity_settings(capacity_id)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO mlpa_user_capacity (id, max_identities, current_identities)
                VALUES ($1, $2, 0)
                ON CONFLICT (id) DO UPDATE SET
                    max_identities = EXCLUDED.max_identities,
                    updated_at = NOW()
                """,
                capacity_id,
                max_identities,
            )

    async def expire_inactive_claims(self, recount: Collection[int] = ()) -> set[int]:
        """
        Free claims not seen for MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS and take
        them off current_identities, for both capacity rows.

        Every pod calls this, but only the pod that takes the row's lease
        (last_swept_at older than CAPACITY_SWEEP_INTERVAL_S) sweeps it, so it's
        one sweep per interval for the whole cluster. The lease is taken in the
        sweep's transaction: it locks the capacity row before any claim row
        (same order as admission, so no deadlock), and a failed sweep rolls the
        lease back so another pod can retry. The DELETE and the decrement are
        one statement, so the counter can't drift. Capacity ids in recount
        also get the counter repaired with a full COUNT.

        Returns the capacity ids this pod swept (and recounted, if asked).
        """
        swept: set[int] = set()
        for capacity_id, pool in CAPACITY_POOLS.items():
            try:
                async with self.statement_timeout(
                    env.PG_MAINTENANCE_STATEMENT_TIMEOUT_MS
                ) as conn:
                    won = await conn.fetchval(
                        """
                        UPDATE mlpa_user_capacity SET last_swept_at = NOW()
                        WHERE id = $1
                          AND (last_swept_at IS NULL
                               OR last_swept_at < NOW() - make_interval(secs => $2::int))
                        RETURNING 1
                        """,
                        capacity_id,
                        CAPACITY_SWEEP_INTERVAL_S,
                    )
                    if not won:
                        continue
                    # A claim touched meanwhile no longer matches the DELETE, and
                    # one released meanwhile isn't counted twice: RETURNING only
                    # has the rows this DELETE removed.
                    expired = await conn.fetchval(
                        """
                        WITH expired AS (
                            DELETE FROM mlpa_user_capacity_identities
                            WHERE capacity_id = $1
                              AND COALESCE(last_seen_at, created_at)
                                  < NOW() - make_interval(secs => $2::int)
                            RETURNING 1
                        )
                        UPDATE mlpa_user_capacity
                        SET current_identities = GREATEST(
                                current_identities - (SELECT count(*) FROM expired), 0
                            ),
                            updated_at = NOW()
                        WHERE id = $1
                        RETURNING (SELECT count(*) FROM expired)
                        """,
                        capacity_id,
                        # last_seen_at lags the last request by up to one touch
                        # interval (cached touches), so give that much grace.
                        env.MLPA_CAPACITY_ACTIVE_WINDOW_SECONDS + self._touch_ttl_s,
                    )
                    if capacity_id in recount:
                        await conn.execute(
                            """
                            UPDATE mlpa_user_capacity
                            SET current_identities = (
                                    SELECT COUNT(*) FROM mlpa_user_capacity_identities
                                    WHERE capacity_id = $1
                                ),
                                updated_at = NOW()
                            WHERE id = $1
                            """,
                            capacity_id,
                        )
            except Exception as e:
                logger.error(f"Capacity sweep failed for pool={pool}: {e!r}")
                continue
            swept.add(capacity_id)
            metrics.capacity_claims_expired_total.labels(pool=pool).inc(expired or 0)
        return swept

    async def run_capacity_sweeps(self) -> None:
        """Background loop for expire_inactive_claims, cancelled on shutdown.

        Each pool is recounted once per pod, on the first sweep this pod wins
        and finishes, to repair drift (e.g. from an older image's reconcile).
        """
        pending_recount = set(CAPACITY_POOLS)
        while True:
            try:
                pending_recount -= await self.expire_inactive_claims(
                    recount=pending_recount
                )
            except Exception as e:
                logger.error(f"Capacity sweep failed: {e!r}")
            await asyncio.sleep(CAPACITY_SWEEP_INTERVAL_S)

    async def admit_managed_base_identity(
        self, base_identity: str, capacity_id: int = USER_CAPACITY_ID
    ) -> tuple[bool, bool]:
        """
        Admit a cap-managed base identity into the given capacity row. Claims
        are kept even when the cap is off, so the count is right once it's on.

        Returns:
          (admitted, newly_claimed)
        """
        enforced, _max, _types = capacity_settings(capacity_id)

        async with self.admission_transaction() as conn:
            capacity_row = await conn.fetchrow(
                """
                SELECT max_identities, current_identities
                FROM mlpa_user_capacity
                WHERE id = $1
                FOR UPDATE
                """,
                capacity_id,
            )
            if capacity_row is None:
                raise HTTPException(
                    status_code=500,
                    detail="Capacity state not initialized",
                )

            # Bump last_seen_at so the sweep doesn't free a claim we admit on.
            already_claimed = await conn.execute(
                """
                UPDATE mlpa_user_capacity_identities
                SET last_seen_at = NOW()
                WHERE base_identity = $1 AND capacity_id = $2
                """,
                base_identity,
                capacity_id,
            )
            if already_claimed != "UPDATE 0":
                return True, False

            max_identities = int(capacity_row["max_identities"])
            current_identities = int(capacity_row["current_identities"])
            if enforced and current_identities >= max_identities:
                return False, False

            await conn.execute(
                """
                INSERT INTO mlpa_user_capacity_identities (base_identity, capacity_id)
                VALUES ($1, $2)
                """,
                base_identity,
                capacity_id,
            )
            await conn.execute(
                """
                UPDATE mlpa_user_capacity
                SET current_identities = current_identities + 1,
                    updated_at = NOW()
                WHERE id = $1
                """,
                capacity_id,
            )
            return True, True

    async def maybe_release_managed_base_identity_if_no_managed_users(
        self, base_identity: str, capacity_id: int = USER_CAPACITY_ID
    ) -> None:
        """
        Release a claim if the base identity has no cap-managed LiteLLM end-user
        rows (blocked rows still count — delete/unblock+delete in LiteLLM to release).
        """
        _enforced, _max, service_types = capacity_settings(capacity_id)
        managed_service_types = list(service_types)

        # Read the litellm state before opening the app_attest transaction (same
        # cross-pool idle-in-transaction risk as ensure_capacity_state); reaping
        # the session here would abort the release and leak the claim.
        has_managed_user_rows = await self.litellm_pg.has_managed_user_rows(
            base_identity,
            managed_service_types,
        )
        if has_managed_user_rows:
            return

        async with self.admission_transaction() as conn:
            capacity_row = await conn.fetchrow(
                """
                SELECT max_identities, current_identities
                FROM mlpa_user_capacity
                WHERE id = $1
                FOR UPDATE
                """,
                capacity_id,
            )
            if capacity_row is None:
                return

            claimed = await conn.fetchval(
                """
                SELECT 1
                FROM mlpa_user_capacity_identities
                WHERE base_identity = $1 AND capacity_id = $2
                """,
                base_identity,
                capacity_id,
            )
            if not claimed:
                return

            await conn.execute(
                """
                DELETE FROM mlpa_user_capacity_identities
                WHERE base_identity = $1 AND capacity_id = $2
                """,
                base_identity,
                capacity_id,
            )
            await conn.execute(
                """
                UPDATE mlpa_user_capacity
                SET current_identities = GREATEST(current_identities - 1, 0),
                    updated_at = NOW()
                WHERE id = $1
                """,
                capacity_id,
            )

    async def mark_active(self, base_identity: str, capacity_id: int) -> bool:
        """
        Keep an existing identity counted as active: bump its claim's
        last_seen_at, or claim a slot again when the sweep freed it.

        Returns False when the claim is gone and the cap is full. Bumps at most
        once per touch interval per pod. Fails open (True) on any DB error,
        timeout or too many touches running: a DB hiccup shouldn't lock out
        users who already have a slot. Errors aren't cached, so the next
        request retries.
        """
        # A rejection loads None, which is not cached either, so the next
        # request retries in case a slot freed up. wait_for bounds the pool
        # acquire too (statement_timeout only starts once PG has the query),
        # and the shared load keeps running if this caller times out.
        try:
            return bool(
                await asyncio.wait_for(
                    self._active_claims.get(
                        f"{capacity_id}:{base_identity}",
                        lambda: self._bounded_touch(base_identity, capacity_id),
                    ),
                    timeout=CAPACITY_TOUCH_TIMEOUT_S,
                )
            )
        except Exception as e:
            logger.warning(f"Capacity touch failed for {base_identity}: {e!r}")
            return True

    async def _bounded_touch(
        self, base_identity: str, capacity_id: int
    ) -> Literal[True] | None:
        # Checked before acquiring, so a stalled DB can't queue up more than
        # CAPACITY_TOUCH_MAX_LOADING touches per pod.
        if self._touch_slots.locked():
            raise RuntimeError("too many capacity touches running")
        async with self._touch_slots:
            return await self._touch_or_admit(base_identity, capacity_id)

    async def _touch_or_admit(
        self, base_identity: str, capacity_id: int
    ) -> Literal[True] | None:
        status = await self.pool.execute(
            """
            UPDATE mlpa_user_capacity_identities
            SET last_seen_at = NOW()
            WHERE base_identity = $1 AND capacity_id = $2
            """,
            base_identity,
            capacity_id,
        )
        if status != "UPDATE 0":
            return True
        admitted, _ = await self.admit_managed_base_identity(base_identity, capacity_id)
        return True if admitted else None

    async def refresh_capacity_gauges(self) -> None:
        """Set capacity gauges from mlpa_user_capacity; called on each /metrics scrape.

        Waits at most CAPACITY_GAUGE_REFRESH_TIMEOUT_S and never cancels the query:
        asyncpg sends the cancel over a new connection, which hangs on a dead DB too.
        A slow query keeps running in the background (one at a time) and later
        scrapes pick up its values, until then the last values stay.
        """
        metrics.guest_enabled.set(int(env.MLPA_GUEST_ENABLED))
        if self._capacity_refresh is None or self._capacity_refresh.done():
            self._capacity_refresh = asyncio.create_task(self._refresh_capacity_rows())
        await asyncio.wait(
            {self._capacity_refresh}, timeout=CAPACITY_GAUGE_REFRESH_TIMEOUT_S
        )

    async def _refresh_capacity_rows(self) -> None:
        try:
            rows = await self.pool.fetch(
                "SELECT id, max_identities, current_identities FROM mlpa_user_capacity"
            )
        except Exception as e:
            logger.error(f"Capacity gauge refresh failed: {e!r}")
            return
        for row in rows:
            pool = CAPACITY_POOLS.get(row["id"])
            if pool is None:
                continue
            enforced, _max, _types = capacity_settings(row["id"])
            metrics.capacity_enforced.labels(pool=pool).set(int(enforced))
            metrics.capacity_max_identities.labels(pool=pool).set(row["max_identities"])
            metrics.capacity_current_identities.labels(pool=pool).set(
                row["current_identities"]
            )

    async def get_signup_cap_status(self) -> dict:
        """
        Managed signup capacity: distinct base identities with any capped service type row,
        plus the guest counter (row 2).
        Mirrors mlpa_user_capacity / mlpa_user_capacity_identities (updated on admit/release and by the sweep).
        """
        try:
            rows = await self.pool.fetch(
                """
                    SELECT id, max_identities, current_identities, updated_at
                    FROM mlpa_user_capacity
                    """
            )
        except Exception as e:
            logger.error(f"Error reading signup cap state: {e}")
            raise HTTPException(
                status_code=500,
                detail={"error": "Error reading signup cap state"},
            )

        by_id = {r["id"]: r for r in rows}
        row = by_id.get(USER_CAPACITY_ID)
        guest_row = by_id.get(GUEST_CAPACITY_ID)
        guests = {
            "enforce_guest_cap": env.MLPA_ENFORCE_GUEST_CAP,
            "guest_service_types": list(env.MLPA_GUEST_SERVICE_TYPES),
            "max_guests": int(guest_row["max_identities"])
            if guest_row
            else env.MLPA_MAX_GUESTS,
            "current_guests": int(guest_row["current_identities"]) if guest_row else 0,
        }

        if row is None:
            return {
                "enforce_signin_cap": env.MLPA_ENFORCE_SIGNIN_CAP,
                "capped_service_types": sorted(env.MLPA_CAPPED_SERVICE_TYPES),
                "max_signed_in_users": env.MLPA_MAX_SIGNED_IN_USERS,
                "current_managed_identities": None,
                "slots_remaining": None,
                "capacity_updated_at": None,
                "capacity_row_missing": True,
                **guests,
            }

        max_i = int(row["max_identities"])
        cur = int(row["current_identities"])
        updated_at = row["updated_at"]
        return {
            "enforce_signin_cap": env.MLPA_ENFORCE_SIGNIN_CAP,
            "capped_service_types": sorted(env.MLPA_CAPPED_SERVICE_TYPES),
            "max_signed_in_users": max_i,
            "current_managed_identities": cur,
            "slots_remaining": max(0, max_i - cur),
            "capacity_updated_at": updated_at.isoformat() if updated_at else None,
            "capacity_row_missing": False,
            **guests,
        }
