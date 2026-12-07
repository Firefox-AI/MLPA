"""Serves mock error scenarios from `scenarios.py` (AIPLAT-1800).

Send `x-mlpa-mock-error: <scenario>` to a /mock route and get the same status,
body and headers as the real path. Only works with MLPA_MOCK_ERRORS_ENABLED.
"""

import asyncio
from typing import Annotated

import httpx
from fastapi import Header, HTTPException, Response
from fastapi.responses import HTMLResponse, StreamingResponse

from mlpa.core.config import LITELLM_COMPLETIONS_URL, env
from mlpa.core.routers.mock.scenarios import (
    MOCK_ERRORS,
    MOCK_GATEWAY_502_HTML,
    TRANSPORT_SCENARIOS,
    UPSTREAM_PREFIX,
)
from mlpa.core.utils import raise_and_log
from tests.consts import MOCK_STREAMING_CHUNKS


async def raise_mock_error(
    x_mlpa_mock_error: Annotated[str | None, Header()] = None,
) -> str | None:
    """Raises HTTP-only scenarios before auth runs. Returns the scenario, or
    None when mocks are off."""
    if not env.MLPA_MOCK_ERRORS_ENABLED or x_mlpa_mock_error is None:
        return None
    err = MOCK_ERRORS.get(x_mlpa_mock_error)
    if err and not err.upstream:
        raise err.exception()
    return x_mlpa_mock_error


async def _chunks_then(tail: bytes, after_chunks: int):
    for chunk in MOCK_STREAMING_CHUNKS[:-1][:after_chunks]:
        yield chunk
    yield tail


def _upstream_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", LITELLM_COMPLETIONS_URL)
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("mock", request=request, response=response)


async def mock_upstream_error(
    scenario: str, stream: bool, after_chunks: int
) -> Response | None:
    """Upstream and transport scenarios for chat. None means serve the normal mock."""
    match scenario:
        case "html-502":
            return HTMLResponse(MOCK_GATEWAY_502_HTML, status_code=502)
        case "hang":
            await asyncio.sleep(env.MOCK_HANG_SECONDS)
            return None
        case s if s.startswith(UPSTREAM_PREFIX) and s[len(UPSTREAM_PREFIX) :].isdigit():
            e = _upstream_status_error(int(s[len(UPSTREAM_PREFIX) :]))
            if not stream:
                raise_and_log(e)
            tail = raise_and_log(e, True)
        case s if (err := MOCK_ERRORS.get(s)) and err.upstream:
            if not stream:
                raise err.exception()
            tail = f'data: {{"error": {err.error}}}\n\n'.encode()
        case _:
            valid = [*MOCK_ERRORS, *TRANSPORT_SCENARIOS, f"{UPSTREAM_PREFIX}<status>"]
            raise HTTPException(
                400, {"error": f"Unknown mock scenario, use one of: {valid}"}
            )
    return StreamingResponse(
        _chunks_then(tail, after_chunks), media_type="text/event-stream"
    )
