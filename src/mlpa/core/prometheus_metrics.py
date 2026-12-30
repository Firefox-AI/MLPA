from dataclasses import dataclass
from enum import StrEnum

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Gauge, Histogram


class PrometheusResult(StrEnum):
    SUCCESS = "success"
    ERROR = "error"
    ABORT = "abort"


class PrometheusRejectionReason(StrEnum):
    BUDGET_EXCEEDED = "budget_exceeded"
    GLOBAL_BUDGET_EXCEEDED = "global_budget_exceeded"
    GUEST_BUDGET_EXCEEDED = "guest_budget_exceeded"
    RATE_LIMITED = "rate_limited"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    SIGNUP_CAP_EXCEEDED = "signup_cap_exceeded"
    GUEST_CAP_EXCEEDED = "guest_cap_exceeded"
    INVALID_MODEL_NAME = "invalid_model_name"
    INVALID_REQUEST = "invalid_request"


class AvailabilityOutcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    EXCLUDED = "excluded"
    ABORT = "abort"


class AvailabilityReason(StrEnum):
    # Strings shared with PrometheusRejectionReason are kept identical so the
    # two counters reconcile. Keep them in sync when a rejection reason is added.

    # --- pre-completion reasons (recorded in the auth dependency and route body) ---
    AUTH_REJECTED = "auth_rejected"  # excluded
    GUEST_AUTH_REJECTED = "guest_auth_rejected"  # excluded
    INVALID_AUTH_REQUEST = "invalid_auth_request"  # excluded
    INVALID_SERVICE_TYPE_FOR_MODEL = "invalid_service_type_for_model"  # excluded
    SIGNUP_CAP_EXCEEDED = "signup_cap_exceeded"  # excluded
    GUEST_CAP_EXCEEDED = "guest_cap_exceeded"  # excluded
    BLOCKED = "blocked"  # excluded
    FEATURE_DISABLED = "feature_disabled"  # excluded
    PROVISIONING_FAILURE = "provisioning_failure"  # failure
    TRAFFIC_CONTRACT_VIOLATION = "traffic_contract_violation"  # excluded
    TRAFFIC_CONTRACT_UNAVAILABLE = "traffic_contract_unavailable"  # failure
    VIRTUAL_KEY_CONFIG_ERROR = "virtual_key_config_error"  # failure

    # --- completion-stage reasons (recorded inside stream_completion / get_completion) ---
    # INVALID_MODEL_NAME is the exception: also recorded pre-completion, in
    # authorize_chat_request, when the model fails the charset/length check.
    VALID_RESPONSE = "valid_response"  # success
    UPSTREAM_ERROR = "upstream_error"  # failure
    EMPTY_RESPONSE = "empty_response"  # failure
    INVALID_RESPONSE = "invalid_response"  # failure
    BUDGET_EXCEEDED = "budget_exceeded"  # excluded
    GLOBAL_BUDGET_EXCEEDED = "global_budget_exceeded"  # failure
    GUEST_BUDGET_EXCEEDED = "guest_budget_exceeded"  # excluded
    RATE_LIMITED_PLATFORM = "rate_limited_platform"  # excluded
    RATE_LIMITED_UPSTREAM = "rate_limited_upstream"  # excluded
    PAYLOAD_TOO_LARGE = "payload_too_large"  # excluded
    INVALID_MODEL_NAME = "invalid_model_name"  # excluded
    INVALID_REQUEST = "invalid_request"  # excluded
    CLIENT_DISCONNECT = "client_disconnect"  # abort


_AVAILABILITY_OUTCOME_BY_REASON: dict[AvailabilityReason, AvailabilityOutcome] = {
    AvailabilityReason.AUTH_REJECTED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.GUEST_AUTH_REJECTED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.INVALID_AUTH_REQUEST: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.INVALID_SERVICE_TYPE_FOR_MODEL: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.SIGNUP_CAP_EXCEEDED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.GUEST_CAP_EXCEEDED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.BLOCKED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.FEATURE_DISABLED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.PROVISIONING_FAILURE: AvailabilityOutcome.FAILURE,
    AvailabilityReason.VALID_RESPONSE: AvailabilityOutcome.SUCCESS,
    AvailabilityReason.UPSTREAM_ERROR: AvailabilityOutcome.FAILURE,
    AvailabilityReason.EMPTY_RESPONSE: AvailabilityOutcome.FAILURE,
    AvailabilityReason.INVALID_RESPONSE: AvailabilityOutcome.FAILURE,
    AvailabilityReason.BUDGET_EXCEEDED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.GLOBAL_BUDGET_EXCEEDED: AvailabilityOutcome.FAILURE,
    AvailabilityReason.TRAFFIC_CONTRACT_VIOLATION: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.TRAFFIC_CONTRACT_UNAVAILABLE: AvailabilityOutcome.FAILURE,
    AvailabilityReason.VIRTUAL_KEY_CONFIG_ERROR: AvailabilityOutcome.FAILURE,
    # Guest spend cap or kill switch working as intended, like a personal budget.
    AvailabilityReason.GUEST_BUDGET_EXCEEDED: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.RATE_LIMITED_PLATFORM: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.RATE_LIMITED_UPSTREAM: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.PAYLOAD_TOO_LARGE: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.INVALID_MODEL_NAME: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.INVALID_REQUEST: AvailabilityOutcome.EXCLUDED,
    AvailabilityReason.CLIENT_DISCONNECT: AvailabilityOutcome.ABORT,
}


def availability_outcome_for(reason: AvailabilityReason) -> AvailabilityOutcome:
    """Pure classifier: the availability outcome is fully determined by the reason."""
    return _AVAILABILITY_OUTCOME_BY_REASON[reason]


class CacheResult(StrEnum):
    HIT = "hit"
    MISS = "miss"


class TokenType(StrEnum):
    PROMPT = "prompt"
    COMPLETION = "completion"


BUCKETS_FAST_AUTH = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, float("inf"))
BUCKETS_AUTH = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, float("inf"))
BUCKETS_FXA = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, float("inf"))
BUCKETS_REQUEST = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    float("inf"),
)
BUCKETS_COMPLETION = (
    0.5,
    1.0,
    2.5,
    4.0,
    5.0,
    10.0,
    20.0,
    30.0,
    60.0,
    120.0,
    180.0,
    float("inf"),
)
BUCKETS_SEARCH = (
    0.1,
    0.2,
    0.5,
    1.0,
    2.5,
    4.0,
    5.0,
    10.0,
    20.0,
    float("inf"),
)
BUCKETS_TTFT = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 2.5, 5.0, 10.0, float("inf"))
BUCKETS_TIME_BETWEEN_EVENTS = (
    *(ms / 1000 for ms in range(1, 21)),  # 1 ms steps up to 20 ms
    *(0.03, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, float("inf")),
)
BUCKETS_TOOL_CALLS = (0, 1, 2, 3, 5, 10, 20, 50, float("inf"))
BUCKETS_TOKENS = (
    0,
    10,
    50,
    100,
    250,
    500,
    1000,
    2500,
    5000,
    10000,
    25000,
    float("inf"),
)
BUCKETS_LITELLM_ATTEMPTS = (0, 1, 2, 3, 5, float("inf"))


@dataclass
class PrometheusMetrics:
    # global request metrics
    in_progress_requests: Gauge
    requests_total: Counter
    requests_by_country_total: Counter
    response_status_codes: Counter
    request_latency: Histogram

    # auth
    validate_challenge_latency: Histogram
    validate_app_attest_latency: Histogram
    validate_app_assert_latency: Histogram
    validate_fxa_latency: Histogram
    validate_play_latency: Histogram
    validate_access_token_latency: Histogram
    fxa_verifications_total: Counter
    play_verifications_total: Counter
    access_token_verifications_total: Counter

    # capacity gates and guests
    capacity_current_identities: Gauge
    capacity_max_identities: Gauge
    capacity_enforced: Gauge
    capacity_last_swept_timestamp: Gauge
    guest_enabled: Gauge
    guest_tokens_issued_total: Counter
    guest_refresh_too_old_total: Counter
    users_created_total: Counter

    # chat completions
    chat_completion_latency: Histogram
    chat_completion_ttft: Histogram
    chat_completion_time_between_events: Histogram
    chat_tokens: Counter
    chat_tokens_per_request: Histogram
    chat_tool_calls: Counter
    chat_completions_with_tools: Counter
    chat_tool_calls_per_completion: Histogram
    chat_requests_with_tools: Counter
    chat_request_rejections: Counter
    chat_availability: Counter
    chat_completion_latency_by_country: Histogram
    chat_completion_ttft_by_country: Histogram
    chat_availability_by_country: Counter

    # search
    search_latency: Histogram
    search_request_rejections: Counter
    search_availability: Counter
    search_availability_by_country: Counter

    # privacy filter
    privacy_filter_availability: Counter
    privacy_filter_availability_by_country: Counter

    # exa
    exa_errors: Counter

    # litellm
    litellm_routed_completions: Counter
    litellm_attempted_fallbacks: Histogram
    litellm_attempted_retries: Histogram
    litellm_reported_duration_seconds: Histogram
    litellm_reported_cost_usd_total: Counter
    litellm_routed_tokens: Counter

    # in-process caches
    cache_lookups_total: Counter

    # Redis & DB
    dep_connections_total: Counter
    dep_operations_total: Counter
    dep_timeouts_total: Counter
    dep_pool_exhaustions_total: Counter


def build_metrics(registry: CollectorRegistry = REGISTRY) -> PrometheusMetrics:
    """Construct a fresh `PrometheusMetrics` bound to `registry`.

    Production uses the default global registry; tests pass a per-test
    `CollectorRegistry` so they can assert on samples in isolation.
    """
    return PrometheusMetrics(
        in_progress_requests=Gauge(
            "mlpa_in_progress_requests",
            "Number of requests currently in progress.",
            registry=registry,
        ),
        requests_total=Counter(
            "mlpa_requests_total",
            "Total number of requests handled by the proxy. ",
            [
                "method",
                "endpoint",
                "service_type",
                "auth_type",
                "purpose",
                "major_fx_version",
                "traffic_contract_rpm_mode",
                "traffic_contract_tpm_mode",
            ],
            registry=registry,
        ),
        requests_by_country_total=Counter(
            "mlpa_requests_by_country_total",
            "Chat and search requests by client country (edge-derived), service_type, and model. "
            "Plain counter by design; country is kept off histograms to bound cardinality.",
            ["service_type", "model", "client_country"],
            registry=registry,
        ),
        response_status_codes=Counter(
            "mlpa_response_status_codes_total",
            "Total number of response status codes.",
            ["status_code"],
            registry=registry,
        ),
        request_latency=Histogram(
            "mlpa_request_latency_seconds",
            "Request latency in seconds.",
            ["method", "endpoint"],
            buckets=BUCKETS_REQUEST,
            registry=registry,
        ),
        validate_challenge_latency=Histogram(
            "mlpa_validate_challenge_latency_seconds",
            "Challenge validation latency in seconds.",
            ["result"],
            buckets=BUCKETS_FAST_AUTH,
            registry=registry,
        ),
        validate_app_attest_latency=Histogram(
            "mlpa_validate_app_attest_latency_seconds",
            "App Attest authentication latency in seconds.",
            ["result"],
            buckets=BUCKETS_AUTH,
            registry=registry,
        ),
        validate_app_assert_latency=Histogram(
            "mlpa_validate_app_assert_latency_seconds",
            "App Assert authentication latency in seconds.",
            ["result"],
            buckets=BUCKETS_AUTH,
            registry=registry,
        ),
        validate_fxa_latency=Histogram(
            "mlpa_validate_fxa_latency_seconds",
            "FxA authentication latency in seconds.",
            ["result", "verification_source"],
            buckets=BUCKETS_FXA,
            registry=registry,
        ),
        validate_play_latency=Histogram(
            "mlpa_validate_play_latency_seconds",
            "Play Integrity authentication latency in seconds.",
            ["result"],
            buckets=BUCKETS_AUTH,
            registry=registry,
        ),
        validate_access_token_latency=Histogram(
            "mlpa_validate_access_token_latency_seconds",
            "Access token authentication latency in seconds.",
            ["result"],
            buckets=BUCKETS_AUTH,
            registry=registry,
        ),
        fxa_verifications_total=Counter(
            "mlpa_fxa_verifications_total",
            "Total number of FxA token verifications.",
            ["verification_source"],
            registry=registry,
        ),
        play_verifications_total=Counter(
            "mlpa_play_verifications_total",
            "Total number of Play Integrity token verifications.",
            registry=registry,
        ),
        access_token_verifications_total=Counter(
            "mlpa_access_token_verifications_total",
            "Total number of Access token verifications.",
            registry=registry,
        ),
        # Every pod mirrors the same DB counter, aggregate with max() not sum()
        capacity_current_identities=Gauge(
            "mlpa_capacity_current_identities",
            "Identities holding a slot in a capacity gate (pool=user|guest), read from mlpa_user_capacity on each scrape; use max(). user = MLPA_CAPPED_SERVICE_TYPES, guest = MLPA_GUEST_SERVICE_TYPES.",
            ["pool"],
            registry=registry,
        ),
        capacity_max_identities=Gauge(
            "mlpa_capacity_max_identities",
            "Capacity gate ceiling (pool=user|guest), read from mlpa_user_capacity on each scrape.",
            ["pool"],
            registry=registry,
        ),
        capacity_enforced=Gauge(
            "mlpa_capacity_enforced",
            "1 when the capacity gate is enforced (pool=user|guest), else 0.",
            ["pool"],
            registry=registry,
        ),
        capacity_last_swept_timestamp=Gauge(
            "mlpa_capacity_last_swept_timestamp_seconds",
            "Unix time of the last inactive-claim sweep (mlpa_user_capacity.last_swept_at), from the DB on each scrape. Alert when it gets old (pool=user|guest).",
            ["pool"],
            registry=registry,
        ),
        guest_enabled=Gauge(
            "mlpa_guest_enabled",
            "Guest kill switch (MLPA_GUEST_ENABLED): 1 when guest tokens are issued and accepted, else 0.",
            registry=registry,
        ),
        users_created_total=Counter(
            "mlpa_users_created_total",
            "New LiteLLM end users created by MLPA, by service_type. A guest using two services counts twice.",
            ["service_type"],
            registry=registry,
        ),
        guest_tokens_issued_total=Counter(
            "mlpa_guest_tokens_issued_total",
            "Guest tokens issued by GET /verify/v1/guest (json|redirect) and POST /verify/v1/guest/refresh (refresh), by flow.",
            ["flow"],
            registry=registry,
        ),
        guest_refresh_too_old_total=Counter(
            "mlpa_guest_refresh_too_old_total",
            "Guest refreshes rejected because the token was expired longer than MLPA_GUEST_REFRESH_IDLE_SECONDS (error 16).",
            registry=registry,
        ),
        chat_completion_latency=Histogram(
            "mlpa_chat_completion_latency_seconds",
            "Chat completion latency in seconds.",
            ["result", "model", "service_type", "purpose"],
            buckets=BUCKETS_COMPLETION,
            registry=registry,
        ),
        chat_completion_ttft=Histogram(
            "mlpa_chat_completion_ttft_seconds",
            "Time to first token for streaming chat completions in seconds.",
            ["model"],
            buckets=BUCKETS_TTFT,
            registry=registry,
        ),
        chat_completion_time_between_events=Histogram(
            "mlpa_chat_completion_time_between_events_seconds",
            "Time between consecutive token-bearing stream events for streaming chat completions in seconds.",
            ["model"],
            buckets=BUCKETS_TIME_BETWEEN_EVENTS,
            registry=registry,
        ),
        chat_tokens=Counter(
            "mlpa_chat_tokens",
            "Number of tokens for chat completions.",
            ["type", "model", "service_type", "purpose"],
            registry=registry,
        ),
        chat_tokens_per_request=Histogram(
            "mlpa_chat_tokens_per_request",
            "Distribution of tokens per chat completion request.",
            ["type", "model", "service_type", "purpose"],
            buckets=BUCKETS_TOKENS,
            registry=registry,
        ),
        chat_tool_calls=Counter(
            "mlpa_chat_tool_calls_total",
            "Total number of LLM tool invocations.",
            ["model", "service_type", "purpose"],
            registry=registry,
        ),
        chat_completions_with_tools=Counter(
            "mlpa_chat_completions_with_tools_total",
            "Number of completions that contained at least one tool call.",
            ["model", "service_type", "purpose"],
            registry=registry,
        ),
        chat_tool_calls_per_completion=Histogram(
            "mlpa_chat_tool_calls_per_completion",
            "Distribution of tool calls per completion.",
            ["model", "service_type", "purpose"],
            buckets=BUCKETS_TOOL_CALLS,
            registry=registry,
        ),
        chat_requests_with_tools=Counter(
            "mlpa_chat_requests_with_tools_total",
            "Number of chat requests that included a tools payload.",
            ["model", "service_type", "purpose"],
            registry=registry,
        ),
        chat_request_rejections=Counter(
            "mlpa_chat_request_rejections_total",
            "Number of chat requests rejected due to budget, rate limit, payload size, signup or guest cap, invalid model name, or invalid request body.",
            ["reason", "model", "service_type", "purpose"],
            registry=registry,
        ),
        chat_completion_latency_by_country=Histogram(
            "mlpa_chat_completion_latency_by_country_seconds",
            "Chat completion latency in seconds, by launch-market client country "
            "and service_type (AIPLAT-1266). Deliberately thin (no model/purpose) "
            "to keep cardinality bounded; client_country is one of "
            "LAUNCH_COUNTRIES or 'other'.",
            ["result", "client_country", "service_type"],
            buckets=BUCKETS_COMPLETION,
            registry=registry,
        ),
        chat_completion_ttft_by_country=Histogram(
            "mlpa_chat_completion_ttft_by_country_seconds",
            "Time to first token for streaming chat completions, by launch-market "
            "client country and service_type. See chat_completion_latency_by_country "
            "for the cardinality rationale.",
            ["client_country", "service_type"],
            buckets=BUCKETS_TTFT,
            registry=registry,
        ),
        chat_availability=Counter(
            "mlpa_chat_availability_total",
            "Interim availability outcomes for chat completions. outcome is success/failure/excluded/abort; reason is the bounded cause. Availability = success / (success + failure).",
            ["outcome", "reason", "model", "service_type", "purpose"],
            registry=registry,
        ),
        chat_availability_by_country=Counter(
            "mlpa_chat_availability_by_country_total",
            "Interim availability outcomes for chat completions, by launch-market "
            "client country and service_type (AIPLAT-1266). outcome only (no reason "
            "breakdown) to keep cardinality bounded; see chat_availability for the "
            "full reason breakdown without country.",
            ["outcome", "client_country", "service_type"],
            registry=registry,
        ),
        search_availability=Counter(
            "mlpa_search_availability_total",
            "Final availability outcomes for POST /v1/search. Availability = "
            "success / (success + failure); excluded and abort are ineligible.",
            ["outcome", "reason", "model", "service_type", "purpose"],
            registry=registry,
        ),
        search_availability_by_country=Counter(
            "mlpa_search_availability_by_country_total",
            "Interim availability outcomes for search completions, by launch-market "
            "client country and service_type (AIPLAT-1266). outcome only (no reason "
            "breakdown) to keep cardinality bounded; see search_availability for the "
            "full reason breakdown without country.",
            ["outcome", "client_country", "service_type"],
            registry=registry,
        ),
        search_latency=Histogram(
            "mlpa_search_latency_seconds",
            "Search latency in seconds.",
            ["result"],
            buckets=BUCKETS_SEARCH,
            registry=registry,
        ),
        search_request_rejections=Counter(
            "mlpa_search_request_rejections_total",
            "Number of search requests rejected due to budget, rate limit, payload size, signup or guest cap, invalid model name, or invalid request body.",
            ["reason", "model", "service_type", "purpose"],
            registry=registry,
        ),
        privacy_filter_availability=Counter(
            "mlpa_privacy_filter_availability_total",
            "Availability outcomes for POST /privacy-filter. Availability = "
            "success / (success + failure); excluded and abort are ineligible.",
            ["outcome", "reason"],
            registry=registry,
        ),
        privacy_filter_availability_by_country=Counter(
            "mlpa_privacy_filter_availability_by_country_total",
            "Availability outcomes for Privacy Filter by launch-market country.",
            ["outcome", "client_country"],
            registry=registry,
        ),
        exa_errors=Counter(
            "mlpa_exa_errors_total",
            "Errors returned by Exa for search and answer requests, by Exa status code and error tag.",
            ["endpoint", "model", "status_code", "tag"],
            registry=registry,
        ),
        litellm_routed_completions=Counter(
            "mlpa_litellm_routed_completions_total",
            "Successful chat completions with LiteLLM routing labels from response headers.",
            ["requested_model", "backend", "service_type", "purpose", "fallback_used"],
            registry=registry,
        ),
        litellm_attempted_fallbacks=Histogram(
            "mlpa_litellm_attempted_fallbacks",
            "LiteLLM-reported fallback attempts per successful completion (from x-litellm-attempted-fallbacks).",
            ["requested_model", "backend", "service_type", "purpose"],
            buckets=BUCKETS_LITELLM_ATTEMPTS,
            registry=registry,
        ),
        litellm_attempted_retries=Histogram(
            "mlpa_litellm_attempted_retries",
            "LiteLLM-reported retry attempts per successful completion (from x-litellm-attempted-retries).",
            ["requested_model", "backend", "service_type", "purpose"],
            buckets=BUCKETS_LITELLM_ATTEMPTS,
            registry=registry,
        ),
        litellm_reported_duration_seconds=Histogram(
            "mlpa_litellm_reported_duration_seconds",
            "LiteLLM proxy-reported request duration in seconds (x-litellm-response-duration-ms / 1000).",
            ["requested_model", "backend", "service_type", "purpose", "fallback_used"],
            buckets=BUCKETS_COMPLETION,
            registry=registry,
        ),
        litellm_reported_cost_usd_total=Counter(
            "mlpa_litellm_reported_cost_usd_total",
            "Cumulative LiteLLM-reported spend in USD (x-litellm-response-cost); use increase() over a range for windowed sums.",
            ["requested_model", "backend", "service_type", "purpose", "fallback_used"],
            registry=registry,
        ),
        litellm_routed_tokens=Counter(
            "mlpa_litellm_routed_tokens_total",
            "Token counts attributed to LiteLLM winning backend (from usage, same completion as routing headers).",
            [
                "type",
                "requested_model",
                "backend",
                "service_type",
                "purpose",
                "fallback_used",
            ],
            registry=registry,
        ),
        cache_lookups_total=Counter(
            "mlpa_cache_lookups_total",
            "In-process cache lookups by cache and result (hit|miss). Misses are the ones that reached the DB.",
            ["cache", "result"],
            registry=registry,
        ),
        dep_connections_total=Counter(
            "mlpa_dep_connections_total",
            "Completed connection attempts, not pool reuse.",
            ["dependency", "stage", "outcome"],
            registry=registry,
        ),
        dep_operations_total=Counter(
            "mlpa_dep_operations_total",
            "Completed Postgres query and Redis command attempts, including pool reuse; retries count separately.",
            ["dependency", "outcome"],
            registry=registry,
        ),
        dep_timeouts_total=Counter(
            "mlpa_dep_timeouts_total",
            "Timeouts, separate from connection outcomes.",
            ["dependency", "kind"],
            registry=registry,
        ),
        dep_pool_exhaustions_total=Counter(
            "mlpa_dep_pool_exhaustions_total",
            "Redis pool acquisitions rejected because the connection limit was reached.",
            ["dependency"],
            registry=registry,
        ),
    )


metrics = build_metrics()
