import ast
import base64
import json
import re
import string
import time
from functools import lru_cache
from typing import Any, Literal, NoReturn, cast, overload

from fastapi import HTTPException, Request
from fxa.oauth import Client
from jwtoxide import DecodingKey, ValidationOptions, decode, encode

from mlpa.core.classes import AssertionAuth, AttestationAuth
from mlpa.core.config import (
    ERROR_CODE_MAX_GUESTS_REACHED,
    ERROR_CODE_MAX_USERS_REACHED,
    GUEST_CAPACITY_ID,
    LITELLM_MASTER_AUTH_HEADERS,
    capacity_id_for_service_type,
    capacity_settings,
    env,
)
from mlpa.core.consts.country_codes import COUNTRY_CODES
from mlpa.core.http_client import get_http_client
from mlpa.core.logger import logger
from mlpa.core.prometheus_metrics import (
    PrometheusResult,
    metrics,
)
from mlpa.core.services.services import app_attest_pg, litellm_pg

KNOWN_HTTP_METHODS = frozenset(
    {
        "DELETE",
        "GET",
        "HEAD",
        "OPTIONS",
        "PATCH",
        "POST",
        "PUT",
    }
)
FX_USER_AGENT_RE = r".*?Firefox/(\d+\.\d+)"


def clamp_model(model: str) -> str:
    if model in env.valid_model_labels:
        return model
    # Wildcard routes take "<prefix><org>/<model>", e.g. "together/qwen/qwen3.5-9b".
    # is_valid_model_name is checked here too because rejection paths (invalid
    # name, oversized body) record metrics with the raw, unvalidated model.
    if not is_valid_model_name(model):
        return "invalid"
    for prefix in env.WILDCARD_MODEL_PREFIXES:
        if model.startswith(prefix):
            org, _, name = model[len(prefix) :].partition("/")
            if org and name and "/" not in name:
                return model
    return "invalid"


# "/" and "_" are required for real, configured model names like
# "openai/gpt-4o" and "vertex_ai/mistral-small-2503" (see litellm_config.yaml).
# Max length 64: edge chars (2) + up to 62 interior chars.
_VALID_MODEL_NAME_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9./_-]{0,62}[a-z0-9])?$")


def is_valid_model_name(model: str) -> bool:
    return bool(_VALID_MODEL_NAME_PATTERN.match(model))


# Real App Attest key IDs are base64(SHA-256 digest) = 44 chars; this bound is
# generous slack, not a hand-tuned exact length.
_BASE64_STANDARD_CHARS = frozenset(string.ascii_letters + string.digits + "+/=")
MAX_KEY_ID_B64_LEN = 128


def is_plausible_base64_key_id(key_id_b64: str) -> bool:
    if not key_id_b64 or len(key_id_b64) > MAX_KEY_ID_B64_LEN:
        return False
    return set(key_id_b64) <= _BASE64_STANDARD_CHARS


# Play Integrity tokens are compact JWT/JWE strings (base64url segments joined
# by "."); this bound is generous slack for the real token size, not exact.
_JWT_LIKE_CHARS = frozenset(string.ascii_letters + string.digits + "-_.")
MAX_INTEGRITY_TOKEN_LEN = 10000


def is_plausible_integrity_token(integrity_token: str) -> bool:
    if not integrity_token or len(integrity_token) > MAX_INTEGRITY_TOKEN_LEN:
        return False
    return set(integrity_token) <= _JWT_LIKE_CHARS


def clamp_service_type(raw: str) -> str:
    return raw if raw == "" or raw in env.valid_service_types_set else "other"


def clamp_purpose(raw: str) -> str:
    return raw if raw == "" or raw in env.valid_purposes_set else "other"


def clamp_major_fx_version(raw: str) -> str:
    """Bound firefox version to known values, else "unknown"."""
    return raw if raw == "" or raw in env.valid_major_fx_versions_set else "unknown"


def _clamp_to_set(
    raw: str | None, valid: frozenset[str] | set[str], fallback: str
) -> str:
    """Bound a raw label value to a known set, else `fallback`. Caps cardinality."""
    return raw if raw in valid else fallback


def get_client_country(request: Request) -> str:
    """Read the raw, edge-stamped ``X-Geo-Country`` header. Clamp at metric time."""
    return request.headers.get("X-Geo-Country") or ""


def clamp_country(raw: str | None) -> str:
    """Bound an edge-stamped client country to a known country code, else "unknown".

    Country is coarse, edge-derived geo (MLPA never sees the client IP) used only
    for aggregate metrics, never per-user data or logs. The clamp also caps label
    cardinality and blocks injection from a spoofed ``X-Geo-Country`` header.
    """
    return _clamp_to_set(raw, COUNTRY_CODES, "unknown")


def clamp_launch_country(raw: str) -> str:
    """Bound a client country to the small Grafana-filterable launch-market set.

    Distinct from `clamp_country`: this backs the dedicated by-country latency/
    TTFT/availability metrics (AIPLAT-1266), which stay cheap only because this
    set is a handful of values, not the full ISO list.
    """
    return _clamp_to_set(raw, env.MLPA_LAUNCH_COUNTRIES, "other")


# Request-level error tags from https://exa.ai/docs/reference/error-codes,
# mapped to the HTTP status Exa returns with them.
EXA_ERROR_TAG_STATUS: dict[str, str] = {
    "INVALID_REQUEST_BODY": "400",
    "INVALID_REQUEST": "400",
    "INVALID_NUM_RESULTS": "400",
    "NUM_RESULTS_EXCEEDED": "400",
    "INVALID_JSON_SCHEMA": "400",
    "SUBPAGES_LIMIT_EXCEEDED": "400",
    "INVALID_API_KEY": "401",
    "NO_MORE_CREDITS": "402",
    "API_KEY_BUDGET_EXCEEDED": "402",
    "TEAM_BUDGET_EXCEEDED": "402",
    "FEATURE_DISABLED": "403",
    "PROHIBITED_CONTENT": "403",
    "CONTENT_FILTER_ERROR": "403",
    "RATE_LIMIT_EXCEEDED": "429",
    "SERVICE_OVERLOADED": "503",
}
EXA_ERROR_STATUS_CODES = frozenset(
    {"400", "401", "402", "403", "404", "409", "422", "429", "500", "503", "504"}
)
EXA_ERROR_TAG_OTHER = "other"
EXA_ERROR_TAG_UNTAGGED = "untagged"
# Quotes may be JSON-escaped (\"tag\") or Python-repr style ('tag').
_EXA_ERROR_TAG_PATTERN = re.compile(
    r"""\\*["']tag\\*["']\s*:\s*\\*["']([A-Za-z0-9_]{1,64})\\*["']"""
)


def extract_exa_error_tag(error_text: str) -> str | None:
    """Raw Exa error ``tag`` embedded in an upstream error body, if any.

    LiteLLM wraps Exa errors as a string inside its own error JSON (and with
    its own status code, e.g. 500 for an Exa 503), so the tag is matched
    anywhere in the text rather than parsed from the top-level body.
    """
    match = _EXA_ERROR_TAG_PATTERN.search(error_text)
    return match.group(1) if match else None


def clamp_exa_error_labels(raw_tag: str | None, status_code: int) -> tuple[str, str]:
    """Bound an Exa error to ``(status_code, tag)`` labels.

    A documented tag carries Exa's own status. Otherwise the observed status
    is clamped to Exa's documented codes, and the tag to "other" (unknown tag)
    or "untagged" (no Exa body found).
    """
    if raw_tag is not None and raw_tag in EXA_ERROR_TAG_STATUS:
        return EXA_ERROR_TAG_STATUS[raw_tag], raw_tag
    status = _clamp_to_set(str(status_code), EXA_ERROR_STATUS_CODES, "other")
    return status, EXA_ERROR_TAG_OTHER if raw_tag else EXA_ERROR_TAG_UNTAGGED


def clamp_request_method(method: str) -> str:
    normalized = method.upper()
    return normalized if normalized in KNOWN_HTTP_METHODS else "INVALID"


def capacity_full(capacity_id: int) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "error": ERROR_CODE_MAX_GUESTS_REACHED
            if capacity_id == GUEST_CAPACITY_ID
            else ERROR_CODE_MAX_USERS_REACHED
        },
    )


async def get_or_create_user(user_id: str):
    """Returns user info from LiteLLM, creating the user if they don't exist.
    Args:
        user_id (str): The user ID to look up or create. Format: "user_id:service_type" (e.g., "user123:ai")
    Returns:
        [user_info: dict, was_created: bool]
    """
    base_identity, _sep, service_type = user_id.partition(":")
    if not service_type:
        raise HTTPException(status_code=400, detail={"error": "Invalid user_id format"})

    # Get the appropriate budget_id from config based on service_type
    user_feature_budgets = env.service_type_config
    budget_id = user_feature_budgets[service_type]["budget_id"]

    client = get_http_client()
    capacity_id = capacity_id_for_service_type(service_type)
    # Capacity row we claimed a new slot in, released if user creation fails.
    claimed_capacity_id: int | None = None
    try:
        db_user = await litellm_pg.get_user(user_id)

        if db_user is None:
            # Enforce user or guest capacity with DB-backed admission control.
            if capacity_id is not None:
                try:
                    (
                        admitted,
                        newly_claimed,
                    ) = await app_attest_pg.admit_managed_base_identity(
                        base_identity=base_identity, capacity_id=capacity_id
                    )
                except Exception as e:
                    # Fail open while the cap is off: claims are only kept so
                    # the count is right once it's on. The next request's
                    # mark_active claims the slot.
                    enforced, _max, _types = capacity_settings(capacity_id)
                    if enforced:
                        raise
                    logger.warning(f"Capacity admit failed for {base_identity}: {e!r}")
                    admitted, newly_claimed = True, False
                if not admitted:
                    raise capacity_full(capacity_id)
                if newly_claimed:
                    claimed_capacity_id = capacity_id

            create_response = await client.post(
                f"{env.LITELLM_API_BASE}/customer/new",
                json={"user_id": user_id, "budget_id": budget_id},
                headers=LITELLM_MASTER_AUTH_HEADERS,
            )

            # fresh: don't join a lookup that started before the user existed.
            created_user = await litellm_pg.get_user(user_id, fresh=True)
            if created_user is None:
                # Admission may have succeeded but LiteLLM user creation did not.
                # Release the reserved slot to avoid claim/cap drift.
                if claimed_capacity_id is not None:
                    await app_attest_pg.maybe_release_managed_base_identity_if_no_managed_users(
                        base_identity=base_identity, capacity_id=claimed_capacity_id
                    )
                raise HTTPException(
                    status_code=500,
                    detail={"error": "User creation failed after admission"},
                )

            # A concurrent request that lost the create race gets a 400 here
            if create_response.is_success:
                metrics.users_created_total.labels(service_type=service_type).inc()
            return [created_user, True]

        if capacity_id is not None and not await app_attest_pg.mark_active(
            base_identity, capacity_id
        ):
            raise capacity_full(capacity_id)
        return [db_user, False]
    except HTTPException:
        raise
    except Exception as e:
        if claimed_capacity_id is not None:
            try:
                await app_attest_pg.maybe_release_managed_base_identity_if_no_managed_users(
                    base_identity=base_identity, capacity_id=claimed_capacity_id
                )
            except Exception as release_e:
                logger.error(
                    f"Failed releasing managed capacity claim for base_identity={base_identity}: {release_e}"
                )
        logger.error(f"Error fetching or creating user {user_id}: {e}")
        raise HTTPException(
            status_code=500, detail={"error": f"Error fetching user info"}
        )


def b64decode_safe(data_b64: str, obj_name: str = "object") -> bytes:
    try:
        return base64.urlsafe_b64decode(data_b64)
    except Exception as e:
        logger.error(f"Error decoding base64 for {obj_name}: {e}")
        raise HTTPException(status_code=400, detail={obj_name: f"Invalid Base64"})


@lru_cache(maxsize=1)
def get_fxa_client():
    fxa_url = (
        "https://api-accounts.stage.mozaws.net/v1"
        if (env.FXA_ENV or "").strip().lower() == "stage"
        else "https://oauth.accounts.firefox.com/v1"
    )
    return Client(env.CLIENT_ID, env.CLIENT_SECRET, fxa_url)


def is_rate_limit_error(error_response: dict, keywords: list[str]) -> bool:
    """Check if the error response indicates a budget or rate limit exceeded error."""
    error = error_response.get("error", {})
    error_text = f"{error.get('type', '')} {error.get('message', '')}".lower()
    return any(indicator.lower() in error_text for indicator in keywords)


def is_litellm_upstream_rate_limit(error_text: str) -> bool:
    """Detect upstream LiteLLM throttling errors for retry."""
    if not error_text:
        return False
    try:
        error_json = json.loads(error_text)
        if (
            error_json.get("status") == "RESOURCE_EXHAUSTED"
            or error_json.get("type") == "throttling_error"
        ):
            return True
    except Exception:
        pass
    normalized = error_text.replace(" ", "").lower()
    return (
        "litellm.ratelimiterror" in normalized
        or '"status":"resource_exhausted"' in normalized
        or '"type":"throttling_error"' in normalized
    )


def is_context_window_error(error_text: str) -> bool:
    """Check if the error indicates context window exceeded (LiteLLM/providers)."""
    if not error_text:
        return False
    text = error_text.lower()
    indicators = [
        "contextwindowexceeded",
        "maximum context length",
        "context window exceeded",
        "context length",
    ]
    return any(ind in text for ind in indicators)


_INVALID_ARGUMENT_STATUS_RE = re.compile(r'"status"\s*:\s*"invalid_argument"')

_INVALID_MODEL_NAME_INDICATORS = (
    # LiteLLM "Invalid model name passed in model=..." and
    # litellm-gateway "Invalid model name: <model>"
    "invalid model name",
    # LiteLLM router, model not in its list
    "there are no healthy deployments for this model",
)


def is_invalid_model_name_error(error_text: str) -> bool:
    if not error_text:
        return False
    text = error_text.lower()
    return any(ind in text for ind in _INVALID_MODEL_NAME_INDICATORS)


def is_invalid_request_error(error_text: str) -> bool:
    if not error_text:
        return False
    text = error_text.lower()
    if "expected a valid json object" in text:
        return True
    return _INVALID_ARGUMENT_STATUS_RE.search(text) is not None


def parse_app_attest_jwt(authorization: str, type: str):
    # Parse App Attest/Assert authorization JWT
    try:
        # Remove "Bearer " prefix if present
        token = authorization.removeprefix("Bearer ").strip()
        value = decode(
            token,
            cast(Any, DecodingKey.from_secret(b"")),
            ValidationOptions(
                required_spec_claims={"iat"},
                aud=None,
                iss=None,
                # Validation is not necessary here since we only need to parse the payload
                # Authorization is done later in the attestation/assertion verification process
                validate_aud=False,
                validate_exp=False,
                validate_nbf=False,
                verify_signature=False,
            ),
        )
        if type == "attest":
            appAuth = AttestationAuth.model_validate(value)
        elif type == "assert":
            appAuth = AssertionAuth.model_validate(value)
        else:
            raise HTTPException(status_code=400, detail="Invalid App Attest type")
    except Exception as e:
        logger.error(f"App {type} JWT decode error: {e}")
        raise HTTPException(status_code=401, detail=f"Invalid App {type}")
    return appAuth


GENERIC_UPSTREAM_ERROR = "Upstream service returned an error"


@overload
def raise_and_log(
    e: Exception,
    stream: Literal[True],
    response_code: int | None = None,
    response_text_prefix: str | None = None,
    *,
    log=logger,
) -> bytes: ...


@overload
def raise_and_log(
    e: Exception,
    stream: Literal[False] = False,
    response_code: int | None = None,
    response_text_prefix: str | None = None,
    *,
    log=logger,
) -> NoReturn: ...


def raise_and_log(
    e: Exception,
    stream: bool = False,
    response_code: int | None = None,
    response_text_prefix: str | None = None,
    *,
    log=logger,
) -> bytes | NoReturn:
    """
    Log an upstream exception and return or raise a standardized FastAPI response.

    When streaming, returns an SSE payload as bytes. Otherwise, raises an
    HTTPException with the chosen status code and a sanitized error message.
    If the upstream error body contains a nested error message, it is extracted
    so clients receive the actual upstream detail in debug mode. (dev environment only)

    Pass ``log`` to log via a pre-bound child logger (the streaming proxy does
    this); it defaults to the module logger, which carries contextvar-bound
    request fields for the non-streaming proxy.
    """
    response = getattr(e, "response", None)
    error_text = response.text if response is not None else ""
    detail_text = error_text or str(e)
    if error_text:
        try:
            error_payload = json.loads(error_text)
            message = error_payload.get("error", {}).get("message")
            if isinstance(message, str) and message.startswith("{'error':"):
                try:
                    message_obj = ast.literal_eval(message)
                    message = message_obj.get("error", message)
                except (ValueError, SyntaxError):
                    pass
            if isinstance(message, str) and message:
                detail_text = message
        except (json.JSONDecodeError, AttributeError, TypeError):
            pass
    status_code = response_code or getattr(response, "status_code", None) or 500
    # Transport errors (httpx ConnectError / RemoteProtocolError / ReadError /
    # timeouts) carry no `.response` and frequently stringify to "", which is
    # why these logs used to read "Failed to proxy request: " with no detail.
    # Fall back to the exception class name + repr, and attach the traceback
    # (logger.opt(exception=...)) so jsonPayload.record.exception is populated.
    exc_type = type(e).__name__
    logged_detail = detail_text or repr(e)
    log.opt(exception=e).error(
        f"{response_text_prefix or GENERIC_UPSTREAM_ERROR}: {exc_type}: {logged_detail}"
    )
    if stream:
        error_msg = detail_text if env.MLPA_DEBUG else GENERIC_UPSTREAM_ERROR
        payload = {"code": status_code, "error": error_msg}
        return f"data: {json.dumps(payload)}\n\n".encode()
    else:
        raise HTTPException(
            status_code=status_code,
            detail={
                "error": detail_text
                if env.MLPA_DEBUG
                else response_text_prefix or GENERIC_UPSTREAM_ERROR
            },
        )


def extract_user_from_play_integrity_jwt(authorization: str):
    start_time = time.perf_counter()
    token = authorization.removeprefix("Bearer ").split()[0]
    try:
        result = PrometheusResult.ERROR
        payload = decode(
            token,
            env.MLPA_ACCESS_TOKEN_SECRET,
            ValidationOptions(
                required_spec_claims={"exp", "iat", "sub"},
                iss={"mlpa"},
                aud=None,
                validate_aud=False,
                validate_exp=True,
                validate_nbf=False,
                verify_signature=True,
                algorithms=["HS256"],
            ),
        )
        result = PrometheusResult.SUCCESS
        metrics.access_token_verifications_total.inc()
        return payload["sub"]
    except Exception as e:
        logger.error(f"Play Integrity JWT decode error: {e}")
        raise HTTPException(status_code=401, detail="Invalid MLPA access token")
    finally:
        metrics.validate_access_token_latency.labels(result=result).observe(
            time.perf_counter() - start_time
        )


def issue_mlpa_access_token(user_id: str) -> str:
    now = int(time.time())
    payload = {
        "sub": user_id,
        "iat": now,
        "exp": now + env.MLPA_ACCESS_TOKEN_TTL_SECONDS,
        "iss": "mlpa",
        "typ": "mlpa_access",
    }
    return encode(
        cast(Any, payload),
        env.MLPA_ACCESS_TOKEN_SECRET,
        algorithm="HS256",
    )


def parse_firefox_major_version_from_user_agent(user_agent: str) -> str:
    major_version = ""
    try:
        match = re.match(FX_USER_AGENT_RE, user_agent)
        if match:
            major_version = match.group(1).split(".")[0]
    except Exception as e:
        logger.error(f"Failed to parse user agent: {user_agent} {e}")
        major_version = "unknown"
    return major_version


def rate_limited(error_code: int, retry_after_seconds: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail={"error": error_code},
        headers={"Retry-After": str(retry_after_seconds)},
    )
