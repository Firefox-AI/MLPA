import time

from fastapi import HTTPException, Request

from mlpa.core.config import ERROR_CODE_RATE_LIMIT_EXCEEDED, env
from mlpa.core.consts import TrafficContractKeyType
from mlpa.core.logger import logger
from mlpa.core.request_timings import measure
from mlpa.core.services.services import redis_service
from mlpa.core.utils import rate_limited


async def enforce_privacy_filter_rate_limits(request: Request, user_id: str) -> None:
    rpm_limit = env.PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT
    tpm_limit = env.PRIVACY_FILTER_RATE_LIMIT_TPM_LIMIT
    if rpm_limit <= 0 and tpm_limit <= 0:
        return

    now = int(time.time())
    key_prefix = f"{env.PRIVACY_FILTER_RATE_LIMIT_REDIS_KEY_PREFIX}:{user_id}"
    rpm_window = env.PRIVACY_FILTER_RATE_LIMIT_RPM_WINDOW_SECONDS
    with measure("privacy_filter_rate_limiter", request):
        rpm_counters = None
        try:
            (
                rpm_decision,
                tpm_decision,
            ) = await redis_service.check_feature_traffic_contracts(
                key_prefix=key_prefix,
                feature="privacy_filter",
                rpm_limit=rpm_limit,
                tpm_limit=tpm_limit,
                rpm_basket_limit=0,
                tpm_basket_limit=0,
                rpm_increment_amount=1,
                tpm_increment_amount=0,  # Token usage is incremented after the response.
                rpm_window_seconds=rpm_window,
                tpm_window_seconds=env.PRIVACY_FILTER_RATE_LIMIT_TPM_WINDOW_SECONDS,
                now=now,
            )
            if rpm_limit > 0 and rpm_decision.allowed and tpm_decision.allowed:
                rpm_counters = await redis_service.increment_feature_traffic_contract(
                    key_prefix=key_prefix,
                    key_type=TrafficContractKeyType.RPM,
                    feature="privacy_filter",
                    increment_amount=1,
                    window_seconds=rpm_window,
                    now=now,
                )
        except Exception as exc:
            logger.error(f"Privacy Filter rate limiting failed: {exc}")
            if env.TRAFFIC_CONTRACT_FAIL_OPEN_ON_REDIS_ERROR:
                return
            raise HTTPException(
                status_code=503,
                detail={"error": "Traffic contract rate limiting unavailable."},
            ) from exc

        # Concurrent checks can see the same count. The atomic increment gives
        # each contender its actual position in the request window.
        if rpm_counters is not None and rpm_counters.feature_count > rpm_limit:
            raise rate_limited(
                ERROR_CODE_RATE_LIMIT_EXCEEDED, rpm_decision.retry_after_seconds
            )

        for dimension, decision in (("RPM", rpm_decision), ("TPM", tpm_decision)):
            if decision.allowed:
                continue
            logger.warning(
                f"{dimension} Privacy Filter rate limit exceeded for "
                f"limited_by={decision.limited_by}, "
                f"mode={decision.mode}, ratio_over={decision.ratio_over}, "
                f"feature_count={decision.feature_count}, "
                f"basket_count={decision.basket_count}"
            )
            raise rate_limited(
                ERROR_CODE_RATE_LIMIT_EXCEEDED, decision.retry_after_seconds
            )


async def record_privacy_filter_usage(tokens: int, user_id: str) -> None:
    if env.PRIVACY_FILTER_RATE_LIMIT_TPM_LIMIT <= 0 or tokens <= 0:
        return
    window = env.PRIVACY_FILTER_RATE_LIMIT_TPM_WINDOW_SECONDS
    try:
        await redis_service.increment_feature_traffic_contract(
            key_prefix=f"{env.PRIVACY_FILTER_RATE_LIMIT_REDIS_KEY_PREFIX}:{user_id}",
            key_type=TrafficContractKeyType.TPM,
            feature="privacy_filter",
            increment_amount=tokens,
            window_seconds=window,
        )
    except Exception as exc:
        logger.error(f"Privacy Filter token accounting failed: {exc}")
