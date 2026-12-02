import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from mlpa.core.classes import TrafficContractCounters, TrafficContractDecision
from mlpa.core.config import (
    ERROR_CODE_RATE_LIMIT_EXCEEDED,
    PRIVACY_FILTER_MASTER_AUTH_HEADERS,
    PRIVACY_FILTER_URL,
    env,
)
from mlpa.core.consts import TrafficContractKeyType, TrafficContractMode
from mlpa.core.prometheus_metrics import AvailabilityOutcome, AvailabilityReason
from mlpa.core.services.services import redis_service
from tests.consts import TEST_FXA_TOKEN, TEST_USER_ID


@pytest.mark.parametrize("debug", [False, True])
def test_filter_forwards_items_to_privacy_filter(
    mocked_client_integration, httpx_mock, mocker, metrics_spy, debug
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "MLPA_LAUNCH_COUNTRIES", {"US"})
    upstream_response = {
        "results": [
            {
                "masked_text": "email me at [EMAIL]",
                "tokens": 6,
                "spans": [
                    {
                        "category": "email",
                        "text": "jane@example.com",
                        "start": 12,
                        "end": 28,
                        "score": 0.99,
                    }
                ],
            }
        ],
        "model_id": "pii-filter",
        "num_items": 1,
    }
    httpx_mock.add_response(
        method="POST",
        url=PRIVACY_FILTER_URL,
        status_code=200,
        json=upstream_response,
    )

    headers = {"authorization": f"Bearer {TEST_FXA_TOKEN}", "X-Geo-Country": "US"}
    if debug:
        headers["debug-timing"] = "true"
    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers=headers,
        json={"items": ["email me at jane@example.com"]},
    )

    assert response.status_code == 200
    data = response.json()
    if debug:
        spans = data.pop("spans")
        assert [span["name"] for span in spans] == [
            "total",
            "request_body_read",
            "prompt_parsing",
            "context_checks",
            "auth_check",
            "request_preparation",
            "upstream",
        ]
    assert data == upstream_response
    assert (
        metrics_spy.value(
            "privacy_filter_availability",
            outcome=AvailabilityOutcome.SUCCESS,
            reason=AvailabilityReason.VALID_RESPONSE,
        )
        == 1
    )
    assert (
        metrics_spy.value(
            "privacy_filter_availability_by_country",
            outcome=AvailabilityOutcome.SUCCESS,
            client_country="US",
        )
        == 1
    )

    request = httpx_mock.get_request()
    assert request is not None
    request_body = json.loads(request.content)
    assert request_body == {"items": ["email me at jane@example.com"]}
    assert "user" not in request_body
    assert (
        request.headers["x-pf-api-key"]
        == PRIVACY_FILTER_MASTER_AUTH_HEADERS["x-pf-api-key"]
    )


@pytest.mark.parametrize(
    ("upstream_status", "outcome", "reason"),
    [
        (413, AvailabilityOutcome.EXCLUDED, AvailabilityReason.PAYLOAD_TOO_LARGE),
        (429, AvailabilityOutcome.EXCLUDED, AvailabilityReason.RATE_LIMITED_UPSTREAM),
        (503, AvailabilityOutcome.FAILURE, AvailabilityReason.UPSTREAM_ERROR),
    ],
)
def test_filter_preserves_upstream_error_status(
    mocked_client_integration,
    httpx_mock,
    mocker,
    metrics_spy,
    upstream_status,
    outcome,
    reason,
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    httpx_mock.add_response(
        method="POST",
        url=PRIVACY_FILTER_URL,
        status_code=upstream_status,
        json={"detail": "Privacy Filter request failed."},
    )

    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={"items": ["text"]},
    )

    assert response.status_code == upstream_status
    assert response.json() == {"error": "Error filtering data"}
    assert (
        metrics_spy.value("privacy_filter_availability", outcome=outcome, reason=reason)
        == 1
    )


@pytest.mark.parametrize("upstream_status", [200, 503])
def test_filter_charges_rpm_before_forwarding_and_blocks_next_request(
    mocked_client_integration, httpx_mock, mocker, upstream_status
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 1)
    allowed = TrafficContractDecision(
        allowed=True,
        feature_count=1,
        basket_count=1,
        retry_after_seconds=25,
    )
    denied = TrafficContractDecision(
        allowed=False,
        feature_count=2,
        basket_count=2,
        retry_after_seconds=25,
        limited_by="feature",
        mode=TrafficContractMode.BORROWED,
    )
    check = mocker.patch.object(
        redis_service,
        "check_feature_traffic_contracts",
        side_effect=[(allowed, allowed), (denied, allowed)],
    )
    increment = mocker.patch.object(
        redis_service,
        "increment_feature_traffic_contract",
        return_value=TrafficContractCounters(1, 1),
    )

    def upstream_response(_request):
        increment.assert_awaited_once()
        return httpx.Response(upstream_status, json={})

    httpx_mock.add_callback(upstream_response, method="POST", url=PRIVACY_FILTER_URL)
    request = {
        "headers": {"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        "json": {"items": ["text"]},
    }

    first = mocked_client_integration.post("/privacy-filter/", **request)
    second = mocked_client_integration.post("/privacy-filter/", **request)

    assert first.status_code == upstream_status
    assert second.status_code == 429
    assert second.json() == {"error": ERROR_CODE_RATE_LIMIT_EXCEEDED}
    assert second.headers["Retry-After"] == "25"
    assert len(httpx_mock.get_requests()) == 1
    first_check = check.await_args_list[0].kwargs
    increment.assert_awaited_once_with(
        key_prefix=first_check["key_prefix"],
        key_type=TrafficContractKeyType.RPM,
        feature=first_check["feature"],
        increment_amount=first_check["rpm_increment_amount"],
        window_seconds=first_check["rpm_window_seconds"],
        now=first_check["now"],
    )


def test_filter_limits_ten_concurrent_requests_from_one_user(
    mocked_client_integration, httpx_mock, mocker, metrics_spy
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 3)
    allowed = TrafficContractDecision(True, 1, 1, 25)
    all_checked = asyncio.Event()
    checks = 0
    count = 0

    async def check(**_kwargs):
        nonlocal checks
        checks += 1
        if checks == 10:
            all_checked.set()
        await asyncio.wait_for(all_checked.wait(), timeout=5)
        return allowed, allowed

    async def increment(**_kwargs):
        nonlocal count
        count += 1
        return TrafficContractCounters(count, count)

    mocker.patch.object(
        redis_service, "check_feature_traffic_contracts", side_effect=check
    )
    mocker.patch.object(
        redis_service, "increment_feature_traffic_contract", side_effect=increment
    )
    httpx_mock.add_response(
        method="POST",
        url=PRIVACY_FILTER_URL,
        json={"results": [{"masked_text": "text", "spans": [], "tokens": 1}]},
        is_reusable=True,
    )

    def submit():
        return mocked_client_integration.post(
            "/privacy-filter",
            headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
            json={"items": ["text"]},
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(submit) for _ in range(10)]
        responses = [future.result() for future in futures]

    assert (
        sorted(response.status_code for response in responses) == [200] * 3 + [429] * 7
    )
    assert len(httpx_mock.get_requests()) == 3
    samples = [
        (sample.labels, sample.value)
        for sample in metrics_spy.samples("privacy_filter_availability")
        if sample.name.endswith("_total")
    ]
    assert sorted(
        (labels["outcome"], labels["reason"], value) for labels, value in samples
    ) == [
        ("excluded", "rate_limited_platform", 7),
        ("success", "valid_response", 3),
    ]
    for response in responses:
        if response.status_code == 429:
            assert response.json() == {"error": ERROR_CODE_RATE_LIMIT_EXCEEDED}
            assert response.headers["Retry-After"] == "25"


def test_filter_charges_reported_tokens_and_blocks_above_tpm_limit(
    mocked_client_integration, httpx_mock, mocker
):
    tokens = 6
    key_prefix = "test:privacy"
    user_key_prefix = f"{key_prefix}:{TEST_USER_ID}"
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 2)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_TPM_LIMIT", 5)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_TPM_WINDOW_SECONDS", 30)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_REDIS_KEY_PREFIX", key_prefix)
    clock = mocker.Mock(time=mocker.Mock(return_value=125))
    mocker.patch("mlpa.core.middleware.privacy_filter_rate_limiter.time", clock)
    mocker.patch("mlpa.core.services.redis_service.time", clock)
    eval_script = mocker.AsyncMock(
        side_effect=[
            ([1, 1, 1, "", "normal", ""], [1, 0, 0, "", "normal", ""]),
            [1, 1],
            [tokens, tokens],
            (
                [1, 2, 2, "", "normal", ""],
                [
                    0,
                    tokens,
                    tokens,
                    "feature",
                    "borrowed",
                    str(tokens / 5),
                ],
            ),
            ([1, 2, 2, "", "normal", ""], [1, 0, 0, "", "normal", ""]),
            [2, 2],
        ]
    )
    mocker.patch.object(redis_service, "redis", mocker.Mock(eval=eval_script))
    httpx_mock.add_response(
        method="POST", url=PRIVACY_FILTER_URL, json={"results": [{"tokens": tokens}]}
    )
    httpx_mock.add_response(method="POST", url=PRIVACY_FILTER_URL, json={})
    request = {
        "headers": {"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        "json": {"items": ["text"]},
    }
    assert (
        mocked_client_integration.post("/privacy-filter/", **request).status_code == 200
    )
    second = mocked_client_integration.post("/privacy-filter/", **request)

    assert second.status_code == 429
    assert second.json() == {"error": ERROR_CODE_RATE_LIMIT_EXCEEDED}
    assert second.headers["Retry-After"] == "25"
    assert len(httpx_mock.get_requests()) == 1
    clock.time.return_value = 150
    assert (
        mocked_client_integration.post("/privacy-filter/", **request).status_code == 200
    )
    first_check, rpm_write, tpm_write, second_check, next_check, next_rpm_write = (
        eval_script.await_args_list
    )
    assert first_check.args[1:] == (
        2,
        f"{user_key_prefix}:rpm:120",
        f"{user_key_prefix}:tpm:120",
        "privacy_filter",
        "__basket__",
        2,
        0,
        1,
        5,
        0,
        0,
        "",
        1,
    )
    assert rpm_write.args[1:] == (
        1,
        f"{user_key_prefix}:rpm:120",
        "privacy_filter",
        "__basket__",
        120,
        1,
    )
    assert tpm_write.args[1:] == (
        1,
        f"{user_key_prefix}:tpm:120",
        "privacy_filter",
        "__basket__",
        120,
        tokens,
    )
    assert second_check.args == first_check.args
    assert next_check.args[2:4] == (
        f"{user_key_prefix}:rpm:120",
        f"{user_key_prefix}:tpm:150",
    )
    assert next_rpm_write.args == rpm_write.args


@pytest.mark.parametrize("fail_open", [False, True])
def test_filter_handles_redis_check_failure(
    mocked_client_integration, httpx_mock, mocker, metrics_spy, fail_open
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 1)
    mocker.patch.object(env, "TRAFFIC_CONTRACT_FAIL_OPEN_ON_REDIS_ERROR", fail_open)
    mocker.patch.object(
        redis_service, "check_feature_traffic_contracts", side_effect=ConnectionError
    )
    if fail_open:
        httpx_mock.add_response(
            method="POST",
            url=PRIVACY_FILTER_URL,
            json={"results": [{"masked_text": "text"}]},
        )

    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={"items": ["text"]},
    )

    assert response.status_code == (200 if fail_open else 503)
    assert len(httpx_mock.get_requests()) == int(fail_open)
    samples = [
        (sample.labels, sample.value)
        for sample in metrics_spy.samples("privacy_filter_availability")
        if sample.name.endswith("_total")
    ]
    assert samples == [
        ({"outcome": "success", "reason": "valid_response"}, 1)
        if fail_open
        else ({"outcome": "failure", "reason": "traffic_contract_unavailable"}, 1)
    ]


@pytest.mark.parametrize("result", [{}, {"tokens": None}, {"tokens": 0}, {"tokens": 6}])
def test_filter_preserves_success_when_token_usage_cannot_be_recorded(
    mocked_client_integration, httpx_mock, mocker, result
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_TPM_LIMIT", 5)
    allowed = TrafficContractDecision(True, 0, 0, 60)
    mocker.patch.object(
        redis_service,
        "check_feature_traffic_contracts",
        return_value=(allowed, allowed),
    )
    increment = mocker.patch.object(
        redis_service, "increment_feature_traffic_contract", side_effect=ConnectionError
    )
    httpx_mock.add_response(
        method="POST", url=PRIVACY_FILTER_URL, json={"results": [result]}
    )

    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={"items": ["text"]},
    )

    assert response.status_code == 200
    assert response.json()["results"] == [result]
    assert increment.await_count == int(result.get("tokens") == 6)


@pytest.mark.parametrize("upstream_status", [200, 503])
def test_filter_charges_rpm_before_forwarding_and_blocks_next_request(
    mocked_client_integration, httpx_mock, mocker, upstream_status
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 1)
    allowed = TrafficContractDecision(
        allowed=True,
        feature_count=1,
        basket_count=1,
        retry_after_seconds=25,
    )
    denied = TrafficContractDecision(
        allowed=False,
        feature_count=2,
        basket_count=2,
        retry_after_seconds=25,
        limited_by="feature",
        mode=TrafficContractMode.BORROWED,
    )
    check = mocker.patch.object(
        redis_service,
        "check_feature_traffic_contracts",
        side_effect=[(allowed, allowed), (denied, allowed)],
    )
    increment = mocker.patch.object(
        redis_service,
        "increment_feature_traffic_contract",
        return_value=TrafficContractCounters(1, 1),
    )

    def upstream_response(_request):
        increment.assert_awaited_once()
        return httpx.Response(upstream_status, json={})

    httpx_mock.add_callback(upstream_response, method="POST", url=PRIVACY_FILTER_URL)
    request = {
        "headers": {"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        "json": {"items": ["text"]},
    }

    first = mocked_client_integration.post("/privacy-filter/", **request)
    second = mocked_client_integration.post("/privacy-filter/", **request)

    assert first.status_code == upstream_status
    assert second.status_code == 429
    assert second.json() == {"error": ERROR_CODE_RATE_LIMIT_EXCEEDED}
    assert second.headers["Retry-After"] == "25"
    assert len(httpx_mock.get_requests()) == 1
    first_check = check.await_args_list[0].kwargs
    increment.assert_awaited_once_with(
        key_prefix=first_check["key_prefix"],
        key_type=TrafficContractKeyType.RPM,
        feature=first_check["feature"],
        increment_amount=first_check["rpm_increment_amount"],
        window_seconds=first_check["rpm_window_seconds"],
        now=first_check["now"],
    )


def test_filter_limits_ten_concurrent_requests_from_one_user(
    mocked_client_integration, httpx_mock, mocker
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 3)
    allowed = TrafficContractDecision(True, 1, 1, 25)
    all_checked = asyncio.Event()
    checks = 0
    count = 0

    async def check(**_kwargs):
        nonlocal checks
        checks += 1
        if checks == 10:
            all_checked.set()
        await asyncio.wait_for(all_checked.wait(), timeout=5)
        return allowed, allowed

    async def increment(**_kwargs):
        nonlocal count
        count += 1
        return TrafficContractCounters(count, count)

    mocker.patch.object(
        redis_service, "check_feature_traffic_contracts", side_effect=check
    )
    mocker.patch.object(
        redis_service, "increment_feature_traffic_contract", side_effect=increment
    )
    httpx_mock.add_response(
        method="POST", url=PRIVACY_FILTER_URL, json={}, is_reusable=True
    )

    def submit():
        return mocked_client_integration.post(
            "/privacy-filter",
            headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
            json={"items": ["text"]},
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(submit) for _ in range(10)]
        responses = [future.result() for future in futures]

    assert (
        sorted(response.status_code for response in responses) == [200] * 3 + [429] * 7
    )
    assert len(httpx_mock.get_requests()) == 3
    for response in responses:
        if response.status_code == 429:
            assert response.json() == {"error": ERROR_CODE_RATE_LIMIT_EXCEEDED}
            assert response.headers["Retry-After"] == "25"


def test_filter_charges_reported_tokens_and_blocks_above_tpm_limit(
    mocked_client_integration, httpx_mock, mocker
):
    tokens = 6
    key_prefix = "test:privacy"
    user_key_prefix = f"{key_prefix}:{TEST_USER_ID}"
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 2)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_TPM_LIMIT", 5)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_TPM_WINDOW_SECONDS", 30)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_REDIS_KEY_PREFIX", key_prefix)
    clock = mocker.Mock(time=mocker.Mock(return_value=125))
    mocker.patch("mlpa.core.middleware.privacy_filter_rate_limiter.time", clock)
    mocker.patch("mlpa.core.services.redis_service.time", clock)
    eval_script = mocker.AsyncMock(
        side_effect=[
            ([1, 1, 1, "", "normal", ""], [1, 0, 0, "", "normal", ""]),
            [1, 1],
            [tokens, tokens],
            (
                [1, 2, 2, "", "normal", ""],
                [
                    0,
                    tokens,
                    tokens,
                    "feature",
                    "borrowed",
                    str(tokens / 5),
                ],
            ),
            ([1, 2, 2, "", "normal", ""], [1, 0, 0, "", "normal", ""]),
            [2, 2],
        ]
    )
    mocker.patch.object(redis_service, "redis", mocker.Mock(eval=eval_script))
    httpx_mock.add_response(
        method="POST", url=PRIVACY_FILTER_URL, json={"results": [{"tokens": tokens}]}
    )
    httpx_mock.add_response(method="POST", url=PRIVACY_FILTER_URL, json={})
    request = {
        "headers": {"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        "json": {"items": ["text"]},
    }
    assert (
        mocked_client_integration.post("/privacy-filter/", **request).status_code == 200
    )
    second = mocked_client_integration.post("/privacy-filter/", **request)

    assert second.status_code == 429
    assert second.json() == {"error": ERROR_CODE_RATE_LIMIT_EXCEEDED}
    assert second.headers["Retry-After"] == "25"
    assert len(httpx_mock.get_requests()) == 1
    clock.time.return_value = 150
    assert (
        mocked_client_integration.post("/privacy-filter/", **request).status_code == 200
    )
    first_check, rpm_write, tpm_write, second_check, next_check, next_rpm_write = (
        eval_script.await_args_list
    )
    assert first_check.args[1:] == (
        2,
        f"{user_key_prefix}:rpm:120",
        f"{user_key_prefix}:tpm:120",
        "privacy_filter",
        "__basket__",
        2,
        0,
        1,
        5,
        0,
        0,
        "",
        1,
    )
    assert rpm_write.args[1:] == (
        1,
        f"{user_key_prefix}:rpm:120",
        "privacy_filter",
        "__basket__",
        120,
        1,
    )
    assert tpm_write.args[1:] == (
        1,
        f"{user_key_prefix}:tpm:120",
        "privacy_filter",
        "__basket__",
        120,
        tokens,
    )
    assert second_check.args == first_check.args
    assert next_check.args[2:4] == (
        f"{user_key_prefix}:rpm:120",
        f"{user_key_prefix}:tpm:150",
    )
    assert next_rpm_write.args == rpm_write.args


@pytest.mark.parametrize("fail_open", [False, True])
def test_filter_handles_redis_check_failure(
    mocked_client_integration, httpx_mock, mocker, fail_open
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_RPM_LIMIT", 1)
    mocker.patch.object(env, "TRAFFIC_CONTRACT_FAIL_OPEN_ON_REDIS_ERROR", fail_open)
    mocker.patch.object(
        redis_service, "check_feature_traffic_contracts", side_effect=ConnectionError
    )
    if fail_open:
        httpx_mock.add_response(method="POST", url=PRIVACY_FILTER_URL, json={})

    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={"items": ["text"]},
    )

    assert response.status_code == (200 if fail_open else 503)
    assert len(httpx_mock.get_requests()) == int(fail_open)


@pytest.mark.parametrize("result", [{}, {"tokens": None}, {"tokens": 0}, {"tokens": 6}])
def test_filter_preserves_success_when_token_usage_cannot_be_recorded(
    mocked_client_integration, httpx_mock, mocker, result
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    mocker.patch.object(env, "PRIVACY_FILTER_RATE_LIMIT_TPM_LIMIT", 5)
    allowed = TrafficContractDecision(True, 0, 0, 60)
    mocker.patch.object(
        redis_service,
        "check_feature_traffic_contracts",
        return_value=(allowed, allowed),
    )
    increment = mocker.patch.object(
        redis_service, "increment_feature_traffic_contract", side_effect=ConnectionError
    )
    httpx_mock.add_response(
        method="POST", url=PRIVACY_FILTER_URL, json={"results": [result]}
    )

    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={"items": ["text"]},
    )

    assert response.status_code == 200
    assert response.json()["results"] == [result]
    assert increment.await_count == int(result.get("tokens") == 6)


def test_filter_returns_502_when_upstream_disconnects(
    mocked_client_integration, httpx_mock, mocker
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    httpx_mock.add_exception(
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        method="POST",
        url=PRIVACY_FILTER_URL,
    )

    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={"items": ["text"]},
    )

    assert response.status_code == 502
    assert response.json() == {"error": "Failed to proxy request to Privacy Filter"}


def test_filter_returns_503_when_privacy_filter_disabled(
    mocked_client_integration, mocker
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", False)
    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={"items": ["email me at jane@example.com"]},
    )

    assert response.status_code == 503
    assert response.json() == {"error": "Privacy Filter is disabled."}


def test_filter_rejects_missing_items(mocked_client_integration):
    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
        json={},
    )

    assert response.status_code == 422


def test_filter_rejects_invalid_fxa_auth(mocked_client_integration, mocker):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", False)
    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}invalid"},
        json={"items": ["email me at jane@example.com"]},
    )

    assert response.status_code == 503  # privacy filter is disabled


def test_filter_rejects_invalid_fxa_auth_when_enabled(
    mocked_client_integration, mocker, metrics_spy
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}invalid"},
        json={"items": ["email me at jane@example.com"]},
    )

    assert response.status_code == 401
    assert (
        metrics_spy.value(
            "privacy_filter_availability",
            outcome=AvailabilityOutcome.EXCLUDED,
            reason=AvailabilityReason.AUTH_REJECTED,
        )
        == 1
    )
