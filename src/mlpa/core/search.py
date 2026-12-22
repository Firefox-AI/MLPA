import asyncio
import copy
import time
from asyncio import CancelledError

import httpx
from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect

from mlpa.core.classes import AuthorizedSearchRequest
from mlpa.core.config import (
    LITELLM_SEARCH_URL,
    VirtualKeyConfigurationError,
    env,
    resolve_litellm_virtual_auth_headers,
)
from mlpa.core.errors import classify_upstream_error
from mlpa.core.http_client import get_http_client
from mlpa.core.logger import logger
from mlpa.core.metrics import (
    SEARCH_ENDPOINT,
    SEARCH_MODEL,
    record_exa_error,
    record_search_availability,
    record_search_latency,
    record_search_request_rejection,
)
from mlpa.core.prometheus_metrics import AvailabilityReason, PrometheusResult
from mlpa.core.request_timings import measure
from mlpa.core.sanitization import sanitize_request_body, sanitize_response_body
from mlpa.core.services.services import redis_service
from mlpa.core.utils import raise_and_log
from tests.consts import MOCK_SEARCH_RESPONSE


async def get_search(
    request: Request, authorized_search_request: AuthorizedSearchRequest
):
    """Bind request log fields onto the loguru contextvar, then proxy."""
    with logger.contextualize(**authorized_search_request.log_fields):
        return await _get_search(request, authorized_search_request)


async def _get_search(
    request: Request, authorized_search_request: AuthorizedSearchRequest
):
    start_time = time.perf_counter()
    with measure("request_preparation", request):
        body = sanitize_request_body(
            authorized_search_request.model_dump(
                exclude={
                    "client_country",
                    "service_type",
                    "purpose",
                    "litellm_virtual_key",
                },
                exclude_none=True,
            )
        )
    result = PrometheusResult.ERROR
    availability_reason = AvailabilityReason.UPSTREAM_ERROR
    usage = None
    logger.debug(
        f"Starting a search request using for user {authorized_search_request.user}",
    )
    try:
        if env.SHADOW_MOCK:
            # LiteLLM does not support `mock_response` on search
            # short-circuit here to prevent spend
            with measure("upstream", request):
                await asyncio.sleep(env.MOCK_TTFT_MS / 1000)
            result = PrometheusResult.SUCCESS
            availability_reason = AvailabilityReason.VALID_RESPONSE
            return copy.deepcopy(MOCK_SEARCH_RESPONSE)
        client = get_http_client()
        with measure("upstream", request):
            response = await client.post(
                f"{LITELLM_SEARCH_URL}/exa-search",
                headers=resolve_litellm_virtual_auth_headers(
                    authorized_search_request.service_type,
                    authorized_search_request.litellm_virtual_key,
                ),
                json=body,
            )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            match = classify_upstream_error(
                error_text=e.response.text,
                status_code=e.response.status_code,
                user=authorized_search_request.user,
            )
            record_exa_error(
                endpoint=SEARCH_ENDPOINT,
                model=SEARCH_MODEL,
                status_code=e.response.status_code,
                error_text=e.response.text,
                rejected=match is not None,
            )
            if match is not None:
                if match.log_message:
                    logger.warning(match.log_message)
                record_search_request_rejection(authorized_search_request, match.reason)
                availability_reason = match.availability_reason()
                headers = (
                    {"Retry-After": match.retry_after} if match.retry_after else None
                )
                raise HTTPException(
                    status_code=match.http_status,
                    detail={"error": match.error_code},
                    headers=headers,
                )
            raise_and_log(e)

        data = sanitize_response_body(response.json())
        # Empty results are valid. Missing/non-list results, non-object entries,
        # and error envelopes are not valid successful search responses.
        if (
            not isinstance(data, dict)
            or "error" in data
            or not isinstance(data.get("results"), list)
            or any(not isinstance(item, dict) for item in data["results"])
        ):
            availability_reason = AvailabilityReason.INVALID_RESPONSE
            raise HTTPException(
                status_code=502, detail="Invalid upstream search response"
            )
        usage = data.get("usage")

        result = PrometheusResult.SUCCESS
        availability_reason = AvailabilityReason.VALID_RESPONSE
        return data
    except (CancelledError, ClientDisconnect):
        result = PrometheusResult.ABORT
        availability_reason = AvailabilityReason.CLIENT_DISCONNECT
        raise
    except VirtualKeyConfigurationError as exc:
        availability_reason = AvailabilityReason.VIRTUAL_KEY_CONFIG_ERROR
        raise HTTPException(status_code=503, detail={"error": str(exc)}) from exc
    except HTTPException:
        raise
    except Exception as e:
        raise_and_log(e, False, 502, "Failed to proxy request")
    finally:
        record_search_latency(result, time.perf_counter() - start_time)
        record_search_availability(authorized_search_request, availability_reason)
        asyncio.create_task(
            redis_service.update_contracts(
                service_type=authorized_search_request.service_type,
                usage=usage,
            )
        )
