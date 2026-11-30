import enum
from dataclasses import dataclass
from typing import Optional

from pydantic import BaseModel, Field, JsonValue

from mlpa.core.config import AuthType, env
from mlpa.core.consts import TrafficContractMode


class ChatRequest(BaseModel):
    # NOTE: this are sanitized parames we are willing to expose to the user
    # full list is https://docs.litellm.ai/docs/completion/input#input-params-1
    model: str
    stream: Optional[bool] = False
    messages: list[dict] = []
    temperature: Optional[float] = env.TEMPERATURE
    max_completion_tokens: Optional[int] = env.MAX_COMPLETION_TOKENS
    top_p: Optional[float] = env.TOP_P
    mock_response: Optional[str] = None
    tools: Optional[list] = None
    tool_choice: Optional[str | dict] = None
    # Optional OpenAI params
    n: Optional[int] = None
    stream_options: Optional[dict] = None
    stop: Optional[str | list[str]] = None
    max_tokens: Optional[int] = None
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    logit_bias: Optional[dict] = None
    # openai v1.0+ new params
    response_format: Optional[dict] = None
    seed: Optional[int] = None
    parallel_tool_calls: Optional[bool] = None
    logprobs: Optional[bool] = None
    top_logprobs: Optional[int] = None
    reasoning_effort: JsonValue = None
    # exa search params
    text: Optional[bool] = None
    # Forwarded to LiteLLM as-is only when overrides are enabled for -dev service types.
    extra_body: JsonValue = None


class UserUpdatePayload(BaseModel):
    user_id: str
    alias: str | None = None
    budget_id: str | None = None
    blocked: bool | None = None


class BudgetUpdatePayload(BaseModel):
    """Payload for updating a user's budget tier."""

    service_type: str


# iOS App Attest
class ChallengeResponse(BaseModel):
    challenge: str


class AttestSuccessResponse(BaseModel):
    status: str


class AttestationAuth(BaseModel):
    key_id_b64: str
    challenge_b64: str
    attestation_obj_b64: str
    bundle_id: str


class AssertionAuth(BaseModel):
    key_id_b64: str
    challenge_b64: str
    assertion_obj_b64: str
    bundle_id: str


# Google Play Integrity
class PlayIntegrityRequest(BaseModel):
    integrity_token: str
    user_id: str
    package_name: str = env.PLAY_INTEGRITY_PACKAGE_NAME


class PlayIntegrityTokenResponse(BaseModel):
    """Short-lived MLPA access token issued after Play Integrity verification."""

    access_token: str
    token_type: str
    expires_in: int


class AuthorizedRequestLogMixin(BaseModel):
    """Shared structured log fields for authorized requests.

    Bound into the loguru contextvar via ``logger.contextualize(**log_fields)``
    in the proxy handlers so every log line emitted while serving the request
    (including mid-stream errors) carries them as queryable ``record.extra.*``
    fields, rather than concatenated into the message string.

    A ``BaseModel`` itself (not a plain mixin) so ``ty`` resolves these fields
    on ``AuthorizedChatRequest``/``AuthorizedSearchRequest`` through multiple
    inheritance instead of flagging their constructor calls as unknown kwargs.
    """

    user: str
    service_type: str
    auth_type: AuthType | None = Field(default=None, exclude=True)
    purpose: str = (
        ""  # From header; empty for service types without defined purposes (e.g. s2s)
    )
    # Raw X-Geo-Country, edge-stamped; clamp at metric time. Read by
    # requests_by_country_total for both chat and search, and additionally by
    # the latency/TTFT/availability by-country metrics (AIPLAT-1266) for chat.
    client_country: str = ""
    # Caller-supplied LiteLLM virtual key from the `litellm-virtual-key` header,
    # to allow custom mock_responses and max_budget configurations for load tests.
    # Can only be passed upstream when ALLOW_CUSTOM_VIRTUAL_KEY set to true
    litellm_virtual_key: str | None = None

    @property
    def log_fields(self) -> dict[str, str]:
        # `model` only exists on chat requests, not search requests.
        fields = {
            "user": self.user,
            "service_type": self.service_type,
            "purpose": self.purpose or "-",
        }
        if self.auth_type is not None:
            fields["auth_type"] = self.auth_type.value
        model = getattr(self, "model", None)
        if model:
            fields["model"] = model
        return fields


class AuthorizedChatRequest(ChatRequest, AuthorizedRequestLogMixin):
    # From the optional `chat-id` header (Smart Window conversation id). Mostly absent.
    chat_id: str | None = None


class SearchRequest(BaseModel):
    query: str
    max_results: int = Field(ge=1, le=10)
    includeDomains: list[str] | None = None
    excludeDomains: list[str] | None = None
    startPublishedDate: str | None = None
    category: str | None = None


class AuthorizedSearchRequest(SearchRequest, AuthorizedRequestLogMixin):
    pass


class PrivacyFilterRequest(BaseModel):
    items: list[str] = Field(..., min_length=1, max_length=1)


class AuthorizedFilterRequest(PrivacyFilterRequest):
    user: str


# Dynamically create ServiceType enum from config
ServiceType = enum.Enum("ServiceType", [(st, st) for st in env.client_service_types])


@dataclass(frozen=True)
class LitellmRoutingSnapshot:
    """Parsed LiteLLM proxy response headers for routing / fallback metrics."""

    backend: str
    attempted_fallbacks: int
    attempted_retries: int
    response_duration_ms: float | None
    response_cost_usd: float | None


@dataclass(frozen=True)
class TrafficContractDecision:
    allowed: bool
    feature_count: int
    basket_count: int
    retry_after_seconds: int
    limited_by: str | None = None

    # borrowed = feature is over limit, basket has room
    # degraded = basket is over limit
    mode: TrafficContractMode = TrafficContractMode.NORMAL
    ratio_over: float | None = None  # ratio of count / limit if mode != "normal"


@dataclass(frozen=True)
class TrafficContractCounters:
    feature_count: int
    basket_count: int
