from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from mlpa.core.auth.authorize import authorize_filter_request
from mlpa.core.classes import AuthorizedFilterRequest
from mlpa.core.config import (
    ERROR_RESPONSES,
    PRIVACY_FILTER_MASTER_AUTH_HEADERS,
    PRIVACY_FILTER_URL,
)
from mlpa.core.http_client import get_http_client
from mlpa.core.middleware.privacy_filter_rate_limiter import (
    enforce_privacy_filter_rate_limits,
    record_privacy_filter_usage,
)
from mlpa.core.request_preprocessing import TimingRoute
from mlpa.core.request_timings import measure
from mlpa.core.sanitization import sanitize_response_body
from mlpa.core.utils import raise_and_log

router = APIRouter(route_class=TimingRoute)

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
        raise HTTPException(
            status_code=400,
            detail={"error": "User not found from authorization response."},
        )
    await enforce_privacy_filter_rate_limits(request, user_id)

    tokens = 0
    try:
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

        return {
            "results": results,
            "model_id": data.get("model_id"),
            "num_items": data.get("num_items", 0),
        }
    except httpx.HTTPStatusError as e:
        raise_and_log(e, False, e.response.status_code, "Error filtering data")
    except Exception as e:
        raise_and_log(e, False, 502, "Failed to proxy request to Privacy Filter")
    finally:
        await record_privacy_filter_usage(tokens, user_id)
