"""Mock error scenarios: `x-mlpa-mock-error` header value -> response (AIPLAT-1800).

Add a scenario here. The logic that serves them lives in `errors.py`.
"""

from dataclasses import dataclass

from fastapi import HTTPException

from mlpa.core.config import (
    ERROR_CODE_BUDGET_LIMIT_EXCEEDED,
    ERROR_CODE_GUEST_DISABLED,
    ERROR_CODE_GUEST_TOKEN_TOO_OLD,
    ERROR_CODE_INVALID_MODEL_NAME,
    ERROR_CODE_INVALID_REQUEST,
    ERROR_CODE_MAX_GUESTS_REACHED,
    ERROR_CODE_MAX_USERS_REACHED,
    ERROR_CODE_REQUEST_TOO_LARGE,
    ERROR_CODE_TOKEN_EXPIRED,
    ERROR_CODE_TRAFFIC_CONTRACT_EXCEEDED,
    ERROR_CODE_WRONG_SERVICE_TYPE_FOR_AUTH,
)
from mlpa.core.errors import RATE_LIMIT_REJECTION, seconds_until_budget_reset

UPSTREAM_PREFIX = "upstream-"
MOCK_GATEWAY_502_HTML = "<html><body><h1>502 Bad Gateway</h1></body></html>"


@dataclass(frozen=True)
class MockError:
    status: int
    error: int | str
    retry_after: str | None = None
    # Upstream errors stream as 200 + SSE error event, like real LiteLLM errors.
    upstream: bool = False

    def exception(self) -> HTTPException:
        retry = (
            seconds_until_budget_reset()
            if self.error == ERROR_CODE_BUDGET_LIMIT_EXCEEDED
            else self.retry_after
        )
        return HTTPException(
            self.status,
            {"error": self.error},
            {"Retry-After": retry} if retry else None,
        )


MOCK_ERRORS: dict[str, MockError] = {
    # 1, 2, 5, 10, 11: status and Retry-After from the real classifier table
    **{
        str(code): MockError(status, code, retry, upstream=True)
        for code, (status, _, retry, _) in RATE_LIMIT_REJECTION.items()
    },
    "3": MockError(413, ERROR_CODE_REQUEST_TOO_LARGE, upstream=True),
    "8": MockError(400, ERROR_CODE_INVALID_MODEL_NAME, upstream=True),
    "9": MockError(400, ERROR_CODE_INVALID_REQUEST, upstream=True),
    "4": MockError(403, ERROR_CODE_MAX_USERS_REACHED),
    "12": MockError(403, ERROR_CODE_MAX_GUESTS_REACHED),
    "13": MockError(429, ERROR_CODE_TRAFFIC_CONTRACT_EXCEEDED, "60"),
    "14": MockError(400, ERROR_CODE_WRONG_SERVICE_TYPE_FOR_AUTH),
    "15": MockError(401, ERROR_CODE_GUEST_DISABLED),
    "15-issue": MockError(404, ERROR_CODE_GUEST_DISABLED),  # GET /v1/guest
    "16": MockError(401, ERROR_CODE_GUEST_TOKEN_TOO_OLD),
    "17": MockError(401, ERROR_CODE_TOKEN_EXPIRED),
    "blocked": MockError(403, "User is blocked."),
}
TRANSPORT_SCENARIOS = ("html-502", "hang")
