import hashlib
from asyncio import CancelledError
from typing import Annotated, Callable, TypeVar

from fastapi import Header, HTTPException, Request
from starlette.requests import ClientDisconnect

from mlpa.core.auth.dev_auth import auth_with_key
from mlpa.core.auth.fxa import fxa_auth
from mlpa.core.classes import (
    AuthorizedChatRequest,
    AuthorizedFilterRequest,
    AuthorizedSearchRequest,
    ChatRequest,
    PrivacyFilterRequest,
    SearchRequest,
    ServiceType,
)
from mlpa.core.config import (
    ERROR_CODE_INVALID_MODEL_NAME,
    ERROR_CODE_WRONG_SERVICE_TYPE_FOR_AUTH,
    AuthType,
    VirtualKeyConfigurationError,
    env,
    resolve_litellm_virtual_key,
)
from mlpa.core.metrics import (
    record_chat_availability_for,
    record_privacy_filter_availability,
    record_search_availability_for,
)
from mlpa.core.prometheus_metrics import AvailabilityReason
from mlpa.core.request_timings import measure
from mlpa.core.routers.appattest import app_attest_auth
from mlpa.core.routers.guest.guest import (
    is_guest_token,
    verify_guest_token,
)
from mlpa.core.utils import (
    extract_user_from_play_integrity_jwt,
    get_client_country,
    is_valid_model_name,
    parse_app_attest_jwt,
)

TAuthorizedRequest = TypeVar(
    "TAuthorizedRequest", AuthorizedChatRequest, AuthorizedSearchRequest
)


def _resolve_custom_virtual_key(virtual_key_header: str | None) -> str | None:
    """
    Normalize the `litellm-virtual-key` header into the key to forward upstream.

    Returns None when custom virtual keys are not allowed.
    Throws HTTPException when key not fund within custom_virtual_keys
    """
    if not env.ALLOW_CUSTOM_VIRTUAL_KEY:
        return None

    key = (virtual_key_header or "").strip()
    if not key:
        return None
    return key


def _resolve_purpose(service_type_value: str, purpose_header: str | None) -> str:
    """Validate purpose header and return value; raise HTTPException if invalid."""
    valid = env.valid_purposes_for_service_type(service_type_value)
    requires = env.service_type_requires_purpose(service_type_value)
    purpose = (purpose_header or "").strip()

    if purpose:
        if purpose not in valid:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid header 'purpose' for service-type '{service_type_value}'. "
                    f"Valid values: {', '.join(valid)}"
                ),
            )
        return purpose

    # If enforcement is enabled, require the header for service types that
    # have a configured purpose allowlist.
    if requires and env.MLPA_REQUIRE_PURPOSE_HEADER:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Header 'purpose' is required for service-type '{service_type_value}'. "
                f"Valid values: {', '.join(valid)}"
            ),
        )

    # NOTE: missing purpose is allowed.
    return ""


def _require_service_type_for_auth(service_type: str, auth_type: AuthType) -> None:
    if not env.valid_service_type_for_auth(service_type, auth_type):
        raise HTTPException(
            status_code=400,
            detail={
                "error": ERROR_CODE_WRONG_SERVICE_TYPE_FOR_AUTH,
            },
        )


def _authorize_guest(
    request: Request,
    build_authorized_request: Callable[[str, str], TAuthorizedRequest],
    authorization: str,
    service_type: ServiceType,
    purpose_value: str,
) -> TAuthorizedRequest:
    with measure("auth_check", request):
        guest_id = verify_guest_token(authorization)
    guest_service_type = f"{service_type.value}-guest"
    _require_service_type_for_auth(guest_service_type, AuthType.GUEST)
    # Read by the metrics middleware, it only sees the raw header otherwise
    request.state.service_type = guest_service_type
    authorized = build_authorized_request(
        f"{guest_id}:{guest_service_type}", purpose_value
    )
    return authorized.model_copy(
        update={
            "service_type": guest_service_type,
            "litellm_virtual_key": resolve_litellm_virtual_key(guest_service_type),
        }
    )


async def _authorize_common_request(
    request: Request,
    build_authorized_request: Callable[[str, str], TAuthorizedRequest],
    authorization: Annotated[str, Header()],
    service_type: Annotated[ServiceType, Header()],
    purpose: Annotated[str | None, Header()] = None,
    x_dev_authorization: Annotated[str | None, Header()] = None,
    use_app_attest: Annotated[bool | None, Header()] = None,
    use_qa_certificates: Annotated[bool | None, Header()] = None,
    use_play_integrity: Annotated[bool | None, Header()] = None,
) -> TAuthorizedRequest:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing authorization header")

    purpose_value = _resolve_purpose(service_type.value, purpose)

    # Apple App Attest
    if use_app_attest:
        request.state.auth_type = AuthType.APP_ATTEST
        _require_service_type_for_auth(service_type.value, AuthType.APP_ATTEST)
        with measure("auth_check", request):
            body_bytes = await request.body()
            assertionAuth = parse_app_attest_jwt(authorization, "assert")
            expected_hash = hashlib.sha256(body_bytes).digest()
            data = await app_attest_auth(
                assertionAuth, expected_hash, bool(use_qa_certificates)
            )
        if not data or data.get("error"):
            raise HTTPException(status_code=401, detail=data["error"])
        return build_authorized_request(
            f"{assertionAuth.key_id_b64}:{service_type.value}", purpose_value
        )

    # Google Play integrity
    if use_play_integrity:
        request.state.auth_type = AuthType.PLAY_INTEGRITY
        _require_service_type_for_auth(service_type.value, AuthType.PLAY_INTEGRITY)
        with measure("auth_check", request):
            play_user_id = extract_user_from_play_integrity_jwt(authorization)
        return build_authorized_request(
            f"{play_user_id}:{service_type.value}", purpose_value
        )
    # Guest
    if is_guest_token(authorization):
        request.state.auth_type = AuthType.GUEST
        return _authorize_guest(
            request,
            build_authorized_request,
            authorization,
            service_type,
            purpose_value,
        )

    # FxA
    request.state.auth_type = AuthType.FXA
    _require_service_type_for_auth(service_type.value, AuthType.FXA)
    if service_type.value.endswith("-dev"):
        if x_dev_authorization is None:
            raise HTTPException(
                status_code=401,
                detail=(
                    "x-dev-authorization required for dev service types "
                    "(ai-dev, memories-dev, mochi-dev, convo-starters-dev, agent-dev)"
                ),
            )
        with measure("auth_check", request):
            fxa_profile = await auth_with_key(x_dev_authorization, authorization)
        return build_authorized_request(
            f"{fxa_profile['user']}:{service_type.value}", purpose_value
        )

    with measure("auth_check", request):
        fxa_user_id = await fxa_auth(authorization)
    if not fxa_user_id or fxa_user_id.get("error"):
        raise HTTPException(status_code=401, detail=fxa_user_id["error"])
    return build_authorized_request(
        f"{fxa_user_id['user']}:{service_type.value}", purpose_value
    )


async def authorize_chat_request(
    request: Request,
    chat_request: ChatRequest,
    authorization: Annotated[str, Header()],
    service_type: Annotated[ServiceType, Header()],
    purpose: Annotated[str | None, Header()] = None,
    x_dev_authorization: Annotated[str | None, Header()] = None,
    use_app_attest: Annotated[bool | None, Header()] = None,
    use_qa_certificates: Annotated[bool | None, Header()] = None,
    use_play_integrity: Annotated[bool | None, Header()] = None,
    litellm_virtual_key: Annotated[str | None, Header()] = None,
    chat_id: Annotated[str | None, Header()] = None,
) -> AuthorizedChatRequest:
    with measure("context_checks", request):
        client_country = get_client_country(request)
        custom_virtual_key = _resolve_custom_virtual_key(litellm_virtual_key)

        # Charset/length check runs before any auth, DB, or LiteLLM work below, so
        # fuzzed/scanner model values are rejected without that cost.
        if not is_valid_model_name(chat_request.model):
            record_chat_availability_for(
                AvailabilityReason.INVALID_MODEL_NAME,
                model=chat_request.model,
                service_type=service_type.value,
                purpose=purpose or "",
                client_country=client_country,
            )
            raise HTTPException(
                status_code=400,
                detail={"error": ERROR_CODE_INVALID_MODEL_NAME},
            )

        is_service_type_valid = env.valid_service_type_for_model(
            service_type.value, chat_request.model
        )

        if not is_service_type_valid:
            valid_service_types = env.forced_model_service_type_pairs.get(
                chat_request.model
            )
            if valid_service_types is not None:
                detail = f"Invalid service-type value for model {chat_request.model}. Should be one of {valid_service_types}"
            else:
                valid_models = [
                    model
                    for model, service_types in env.forced_model_service_type_pairs.items()
                    if service_type.value in service_types
                ]
                detail = f"Invalid service-type value {service_type.value} for model {chat_request.model}. Service type {service_type.value} is only valid for models {valid_models}"
            record_chat_availability_for(
                AvailabilityReason.INVALID_SERVICE_TYPE_FOR_MODEL,
                model=chat_request.model,
                service_type=service_type.value,
                purpose=purpose or "",
                client_country=client_country,
            )
            raise HTTPException(
                status_code=400,
                detail=detail,
            )

    try:
        authorized = await _authorize_common_request(
            request=request,
            build_authorized_request=lambda user, purpose_value: AuthorizedChatRequest(
                user=user,
                service_type=service_type.value,
                auth_type=request.state.auth_type,
                purpose=purpose_value,
                client_country=client_country,
                litellm_virtual_key=custom_virtual_key,
                # Client-supplied, so cap it: Firefox sends a UUID (36 chars).
                chat_id=(chat_id or "").strip()[:64] or None,
                **chat_request.model_dump(exclude_unset=True),
            ),
            authorization=authorization,
            service_type=service_type,
            purpose=purpose,
            x_dev_authorization=x_dev_authorization,
            use_app_attest=use_app_attest,
            use_qa_certificates=use_qa_certificates,
            use_play_integrity=use_play_integrity,
        )
        # Guest keys were resolved above; custom keys were normalized already.
        # Check defaults before the route can start a streaming response.
        if authorized.litellm_virtual_key is None:
            resolve_litellm_virtual_key(authorized.service_type)
        return authorized
    except VirtualKeyConfigurationError as exc:
        record_chat_availability_for(
            AvailabilityReason.VIRTUAL_KEY_CONFIG_ERROR,
            model=chat_request.model,
            service_type=getattr(request.state, "service_type", service_type.value),
            purpose=(purpose or "").strip(),
            client_country=client_country,
        )
        raise HTTPException(status_code=503, detail={"error": str(exc)}) from exc
    except HTTPException as exc:
        # Only record terminal HTTP failures from the shared auth call:
        # - 401: expected or normalized auth rejection (bad creds, expired token, etc.),
        #        guest_auth_rejected when it carried an MLPA guest token
        # - 400: client error to the auth layer (invalid purpose, or malformed App
        #        Attest base64 decoded in app_attest_auth before its try block)
        # - anything else (e.g. App Attest's explicit 500): re-raised unrecorded;
        #   auth-system-failure capture is left to a follow-on auth backend change
        # Non-HTTPException errors are not caught here and propagate unrecorded.
        if exc.status_code == 401:
            reason = (
                AvailabilityReason.GUEST_AUTH_REJECTED
                if is_guest_token(authorization)
                else AvailabilityReason.AUTH_REJECTED
            )
        elif exc.status_code == 400:
            reason = AvailabilityReason.INVALID_AUTH_REQUEST
        else:
            raise
        record_chat_availability_for(
            reason,
            model=chat_request.model,
            service_type=service_type.value,
            purpose=purpose or "",
            client_country=client_country,
        )
        raise


async def authorize_search_request(
    request: Request,
    search_request: SearchRequest,
    authorization: Annotated[str, Header()],
    service_type: Annotated[ServiceType, Header()] = ServiceType.search,
    purpose: Annotated[str | None, Header()] = None,
    x_dev_authorization: Annotated[str | None, Header()] = None,
    use_app_attest: Annotated[bool | None, Header()] = None,
    use_qa_certificates: Annotated[bool | None, Header()] = None,
    use_play_integrity: Annotated[bool | None, Header()] = None,
    litellm_virtual_key: Annotated[str | None, Header()] = None,
) -> AuthorizedSearchRequest:
    with measure("context_checks", request):
        client_country = get_client_country(request)
        custom_virtual_key = _resolve_custom_virtual_key(litellm_virtual_key)
    try:
        authorized = await _authorize_common_request(
            request=request,
            build_authorized_request=lambda user,
            purpose_value: AuthorizedSearchRequest(
                user=user,
                service_type=service_type.value,
                auth_type=request.state.auth_type,
                purpose=purpose_value,
                client_country=client_country,
                litellm_virtual_key=custom_virtual_key,
                **search_request.model_dump(exclude_unset=True),
            ),
            authorization=authorization,
            service_type=service_type,
            purpose=purpose,
            x_dev_authorization=x_dev_authorization,
            use_app_attest=use_app_attest,
            use_qa_certificates=use_qa_certificates,
            use_play_integrity=use_play_integrity,
        )
        # Guest keys were resolved above; custom keys were normalized already.
        # Check defaults before the route can start a streaming response.
        if authorized.litellm_virtual_key is None:
            resolve_litellm_virtual_key(authorized.service_type)
        return authorized
    except VirtualKeyConfigurationError as exc:
        record_search_availability_for(
            AvailabilityReason.VIRTUAL_KEY_CONFIG_ERROR,
            service_type=getattr(request.state, "service_type", service_type.value),
            purpose=(purpose or "").strip(),
            client_country=client_country,
        )
        raise HTTPException(status_code=503, detail={"error": str(exc)}) from exc
    except HTTPException as exc:
        # As for chat, normalized 401s are excluded, including backend failures
        # that auth cannot currently distinguish from invalid credentials.
        if exc.status_code == 401:
            reason = (
                AvailabilityReason.GUEST_AUTH_REJECTED
                if is_guest_token(authorization)
                else AvailabilityReason.AUTH_REJECTED
            )
        elif exc.status_code == 400:
            reason = AvailabilityReason.INVALID_AUTH_REQUEST
        else:
            raise
        record_search_availability_for(
            reason,
            service_type=service_type.value,
            purpose=purpose or "",
            client_country=client_country,
        )
        raise


async def authorize_filter_request(
    request: Request,
    filter_request: PrivacyFilterRequest,
    authorization: Annotated[str, Header()],
) -> AuthorizedFilterRequest:
    with measure("context_checks", request):
        if not env.PRIVACY_FILTER_ENABLED:
            record_privacy_filter_availability(
                request, AvailabilityReason.FEATURE_DISABLED
            )
            raise HTTPException(
                status_code=503,
                detail={"error": "Privacy Filter is disabled."},
            )

        if not authorization:
            record_privacy_filter_availability(
                request, AvailabilityReason.AUTH_REJECTED
            )
            raise HTTPException(status_code=401, detail="Missing authorization header")

    request.state.auth_type = AuthType.FXA
    try:
        with measure("auth_check", request):
            fxa_user_id = await fxa_auth(authorization)
        if not fxa_user_id or fxa_user_id.get("error"):
            raise HTTPException(status_code=401, detail=fxa_user_id["error"])
        return AuthorizedFilterRequest(
            user=fxa_user_id["user"], **filter_request.model_dump(exclude_unset=True)
        )
    except HTTPException as exc:
        reason = (
            AvailabilityReason.AUTH_REJECTED
            if exc.status_code == 401
            else AvailabilityReason.UPSTREAM_ERROR
        )
        record_privacy_filter_availability(request, reason)
        raise
    except (CancelledError, ClientDisconnect):
        record_privacy_filter_availability(
            request, AvailabilityReason.CLIENT_DISCONNECT
        )
        raise
    except Exception:
        record_privacy_filter_availability(request, AvailabilityReason.UPSTREAM_ERROR)
        raise
