import json

import httpx
import pytest

from mlpa.core.config import (
    PRIVACY_FILTER_MASTER_AUTH_HEADERS,
    PRIVACY_FILTER_URL,
    env,
)
from tests.consts import TEST_FXA_TOKEN


@pytest.mark.parametrize("debug", [False, True])
def test_filter_forwards_items_to_privacy_filter(
    mocked_client_integration, httpx_mock, mocker, debug
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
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

    headers = {"authorization": f"Bearer {TEST_FXA_TOKEN}"}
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

    request = httpx_mock.get_request()
    assert request is not None
    request_body = json.loads(request.content)
    assert request_body == {"items": ["email me at jane@example.com"]}
    assert "user" not in request_body
    assert (
        request.headers["x-pf-api-key"]
        == PRIVACY_FILTER_MASTER_AUTH_HEADERS["x-pf-api-key"]
    )


@pytest.mark.parametrize("upstream_status", [413, 503])
def test_filter_preserves_upstream_error_status(
    mocked_client_integration, httpx_mock, mocker, upstream_status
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


def test_filter_rejects_invalid_fxa_auth(mocked_client_integration):
    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}invalid"},
        json={"items": ["email me at jane@example.com"]},
    )

    assert response.status_code == 503  # privacy filter is disabled


def test_filter_rejects_invalid_fxa_auth_when_enabled(
    mocked_client_integration, mocker
):
    mocker.patch.object(env, "PRIVACY_FILTER_ENABLED", True)
    response = mocked_client_integration.post(
        "/privacy-filter/",
        headers={"authorization": f"Bearer {TEST_FXA_TOKEN}invalid"},
        json={"items": ["email me at jane@example.com"]},
    )

    assert response.status_code == 401
