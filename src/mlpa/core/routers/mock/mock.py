import asyncio
import json
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from fxa.errors import TrustError

from mlpa.core.auth.authorize import authorize_chat_request, authorize_search_request
from mlpa.core.classes import (
    AuthorizedChatRequest,
    AuthorizedSearchRequest,
    ChatRequest,
)
from mlpa.core.config import ERROR_RESPONSES, env
from mlpa.core.metrics import get_or_create_user_for_inference
from mlpa.core.routers.mock.errors import mock_upstream_error, raise_mock_error
from mlpa.core.utils import get_fxa_client, get_or_create_user
from tests.consts import (
    MOCK_CHAT_RESPONSE,
    MOCK_SEARCH_RESPONSE,
    MOCK_STREAMING_CHUNKS,
)

router = APIRouter()
fxa_client = get_fxa_client()


def verify_jwt_token_only(authorization: Annotated[str | None, Header()]):
    """
    Verify JWT token using pyfxa's _verify_jwt_token method without making POST calls.
    This is useful for load testing where we want to verify token validity locally.
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing FxA authorization header")

    try:
        token = authorization.removeprefix("Bearer ").split()[0]
    except Exception:
        raise HTTPException(
            status_code=401, detail="Invalid authorization header format"
        )

    try:
        # Get JWKS keys from FxA server (this is a GET request, not POST)
        keys = fxa_client.apiclient.get("/jwks").get("keys", [])

        # Try to verify the token using each key
        for key in keys:
            try:
                result = fxa_client._verify_jwt_token(json.dumps(key), token)
                return result
            except jwt.exceptions.InvalidSignatureError:
                # Try next key if signature doesn't match
                continue
            except jwt.exceptions.PyJWTError as e:
                # Other JWT errors (expired, malformed, etc.)
                raise HTTPException(
                    status_code=401, detail=f"JWT verification failed: {str(e)}"
                )

        # If we get here, no key matched the signature
        raise HTTPException(status_code=401, detail="Invalid token signature")

    except TrustError as e:
        raise HTTPException(status_code=401, detail=f"Token trust error: {str(e)}")
    except Exception as e:
        raise HTTPException(
            status_code=401, detail=f"Token verification failed: {str(e)}"
        )


async def mock_stream():
    for chunk_index in range(len(MOCK_STREAMING_CHUNKS)):
        yield MOCK_STREAMING_CHUNKS[chunk_index]
        await asyncio.sleep(env.MOCK_STREAMING_CHUNK_LATENCY_MS / 1000)


@router.post(
    "/chat/completions",
    description=(
        "Mock of `POST /v1/chat/completions` with simulated latency. Send "
        "`x-mlpa-mock-error` to get an error, see Mock errors in the Mock section."
    ),
    tags=["Mock"],
    responses=ERROR_RESPONSES,
)
async def chat_completion(
    request: Request,
    # Declared before auth so HTTP-only scenarios skip it.
    mock_error: Annotated[str | None, Depends(raise_mock_error)],
    authorized_chat_request: Annotated[
        AuthorizedChatRequest, Depends(authorize_chat_request)
    ],
    x_mlpa_mock_error_after_chunks: Annotated[int, Header(ge=0)] = 0,
):
    user_id = authorized_chat_request.user
    if not user_id:
        raise HTTPException(
            status_code=400,
            detail={"error": "User not found from authorization response."},
        )

    user, _ = await get_or_create_user_for_inference(
        request, user_id, authorized_chat_request
    )
    if user.get("blocked"):
        raise HTTPException(status_code=403, detail={"error": "User is blocked."})

    await asyncio.sleep(env.MOCK_TTFT_MS / 1000)

    if mock_error:
        response = await mock_upstream_error(
            mock_error,
            bool(authorized_chat_request.stream),
            x_mlpa_mock_error_after_chunks,
        )
        if response is not None:
            return response

    if authorized_chat_request.stream:
        return StreamingResponse(mock_stream(), media_type="text/event-stream")

    return MOCK_CHAT_RESPONSE


@router.post(
    "/search",
    description=(
        "Mock of `POST /v1/search` with simulated latency. Send "
        "`x-mlpa-mock-error` to get an error, see Mock errors in the Mock section."
    ),
    tags=["Mock"],
    responses=ERROR_RESPONSES,
)
async def search(
    request: Request,
    # Declared before auth so HTTP-only scenarios skip it.
    mock_error: Annotated[str | None, Depends(raise_mock_error)],
    authorized_search_request: Annotated[
        AuthorizedSearchRequest, Depends(authorize_search_request)
    ],
):
    user_id = authorized_search_request.user
    if not user_id:
        raise HTTPException(
            status_code=400,
            detail={"error": "User not found from authorization response."},
        )

    user, _ = await get_or_create_user_for_inference(
        request, user_id, authorized_search_request
    )
    if user.get("blocked"):
        raise HTTPException(status_code=403, detail={"error": "User is blocked."})

    await asyncio.sleep(env.MOCK_TTFT_MS / 1000)

    if mock_error:
        response = await mock_upstream_error(mock_error, False, 0)
        if response is not None:
            return response

    return MOCK_SEARCH_RESPONSE


# Fake token so mock guest routes never touch the guest cap or guest metrics.
MOCK_GUEST_TOKEN = {"access_token": "mock-guest-token", "token_type": "Bearer"}
MOCK_GUEST_DESCRIPTION = (
    "Mock of `{}`. Answers a fake token, send `x-mlpa-mock-error` for HTTP "
    "error scenarios, see Mock errors in the Mock section."
)


@router.get(
    "/verify/v1/guest",
    description=MOCK_GUEST_DESCRIPTION.format("GET /verify/v1/guest"),
    tags=["Mock"],
    dependencies=[Depends(raise_mock_error)],
)
async def mock_guest_token():
    return MOCK_GUEST_TOKEN


@router.post(
    "/verify/v1/guest/refresh",
    description=MOCK_GUEST_DESCRIPTION.format("POST /verify/v1/guest/refresh"),
    tags=["Mock"],
    dependencies=[Depends(raise_mock_error)],
)
async def mock_refresh_guest_token():
    return MOCK_GUEST_TOKEN


@router.post(
    "/chat/completions_no_auth",
    description="Mock LiteLLM endpoint with simulated latency and JWT-only token validation (no POST calls).",
    tags=["Mock"],
)
async def chat_completion_no_auth(
    chat_request: ChatRequest,
    fxa_user_data: Annotated[dict, Depends(verify_jwt_token_only)],
):
    user_id = fxa_user_data.get("user")
    if not user_id:
        raise HTTPException(
            status_code=400,
            detail={"error": "User not found from JWT token."},
        )

    user, _ = await get_or_create_user(user_id)
    if user.get("blocked"):
        raise HTTPException(status_code=403, detail={"error": "User is blocked."})

    await asyncio.sleep(env.MOCK_TTFT_MS / 1000)

    if chat_request.stream:
        return StreamingResponse(mock_stream(), media_type="text/event-stream")

    return MOCK_CHAT_RESPONSE
