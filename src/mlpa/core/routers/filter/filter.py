from asyncio import CancelledError
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.requests import ClientDisconnect

from mlpa.core.auth.authorize import authorize_filter_request
from mlpa.core.classes import AuthorizedFilterRequest
from mlpa.core.config import (
    ERROR_RESPONSES,
    PRIVACY_FILTER_MASTER_AUTH_HEADERS,
    PRIVACY_FILTER_URL,
)
from mlpa.core.http_client import get_http_client
from mlpa.core.metrics import record_privacy_filter_availability
from mlpa.core.middleware.privacy_filter_rate_limiter import (
    enforce_privacy_filter_rate_limits,
    record_privacy_filter_usage,
)
from mlpa.core.prometheus_metrics import AvailabilityReason
from mlpa.core.request_preprocessing import TimingRoute
from mlpa.core.request_timings import measure
from mlpa.core.sanitization import sanitize_response_body

router = APIRouter(route_class=TimingRoute)

_UPSTREAM_REJECTION_REASONS = {
    400: AvailabilityReason.INVALID_REQUEST,
    413: AvailabilityReason.PAYLOAD_TOO_LARGE,
    422: AvailabilityReason.INVALID_REQUEST,
    429: AvailabilityReason.RATE_LIMITED_UPSTREAM,
}

FILTER_SUCCESS_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "results": [
            {
                "masked_text": "string",
                "tokens": 0,
                "spans": [
                    {
                        "category": "string",
                        "text": "string",
                        "start": 0,
                        "end": 0,
                        "score": 0,
                    }
                ],
            }
        ],
        "model_id": "string",
        "num_items": 0,
    }
}


@router.post(
    "/privacy-filter",
    tags=["Privacy Filter"],
    description="Filter sensitive information from user data",
    # response_model=PrivacyFilterResponse,
    responses={**FILTER_SUCCESS_RESPONSE, **ERROR_RESPONSES},
)
async def privacy_filter(
    request: Request,
    authorized_filter_request: Annotated[
        AuthorizedFilterRequest, Depends(authorize_filter_request)
    ],
):
    user_id = authorized_filter_request.user
    if not user_id:
        record_privacy_filter_availability(
            request, AvailabilityReason.INVALID_AUTH_REQUEST
        )
        raise HTTPException(
            status_code=400,
            detail={"error": "User not found from authorization response."},
        )

    tokens = 0
    availability_reason = AvailabilityReason.UPSTREAM_ERROR
    try:
        try:
            await enforce_privacy_filter_rate_limits(request, user_id)
        except HTTPException as exc:
            availability_reason = (
                AvailabilityReason.RATE_LIMITED_PLATFORM
                if exc.status_code == 429
                else AvailabilityReason.TRAFFIC_CONTRACT_UNAVAILABLE
            )
            raise

        with measure("request_preparation", request):
            body = authorized_filter_request.model_dump(
                exclude={"user"}, exclude_none=True
            )
        client = get_http_client()
        with measure("upstream", request):
            response = await client.post(
                PRIVACY_FILTER_URL,
                headers=PRIVACY_FILTER_MASTER_AUTH_HEADERS,
                json=body,
            )
        response.raise_for_status()
        data = sanitize_response_body(response.json())
        results = data.get("results", [])
        if results and isinstance(results[0], dict):
            reported_tokens = results[0].get("tokens")
            if type(reported_tokens) is int:
                tokens = reported_tokens

        availability_reason = AvailabilityReason.VALID_RESPONSE
        return {
            "results": results,
            "model_id": data.get("model_id"),
            "num_items": data.get("num_items", 0),
        }
    except httpx.HTTPStatusError as e:
        availability_reason = _UPSTREAM_REJECTION_REASONS.get(
            e.response.status_code, AvailabilityReason.UPSTREAM_ERROR
        )
        raise HTTPException(
            status_code=e.response.status_code,
            detail={"error": "Error filtering data"},
        ) from None
    except (CancelledError, ClientDisconnect):
        availability_reason = AvailabilityReason.CLIENT_DISCONNECT
        raise
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=502,
            detail={"error": "Failed to proxy request to Privacy Filter"},
        ) from None
    finally:
        record_privacy_filter_availability(request, availability_reason)
        await record_privacy_filter_usage(tokens, user_id)
