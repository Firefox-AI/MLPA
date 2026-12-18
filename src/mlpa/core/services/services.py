from mlpa.core.config import env
from mlpa.core.services.app_attest_pg_service import AppAttestPGService
from mlpa.core.services.litellm_pg_service import LiteLLMPGService
from mlpa.core.services.pg_service import PGService
from mlpa.core.services.redis_service import RedisService

litellm_pg = LiteLLMPGService()
# Read-only prod App Attest DB, for copying missing auth rows into shadow.
prod_app_attest_pg = (
    PGService(
        env.SHADOW_PROD_APP_ATTEST_DB_NAME,
        base_url=env.SHADOW_PROD_PG_DB_URL,
        dependency="db_prod_app_attest",
    )
    if env.SHADOW_PROD_AUTH
    else None
)
app_attest_pg = AppAttestPGService(litellm_pg, prod_app_attest_pg)
redis_service = RedisService()
