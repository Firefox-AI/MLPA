from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mlpa.core import config
from mlpa.core.config import (
    ERROR_CODE_BUDGET_LIMIT_EXCEEDED,
    ERROR_CODE_GUEST_DISABLED,
    ERROR_CODE_TOKEN_EXPIRED,
    env,
)
from mlpa.core.routers.mock.mock import MOCK_GUEST_TOKEN
from mlpa.core.routers.mock.scenarios import MOCK_ERRORS
from mlpa.core.utils import GENERIC_UPSTREAM_ERROR
from tests.consts import (
    MOCK_CHAT_RESPONSE,
    MOCK_JWKS_RESPONSE,
    MOCK_MODEL_NAME,
    MOCK_SEARCH_RESPONSE,
    MOCK_STREAMING_CHUNKS,
    SAMPLE_CHAT_REQUEST,
    TEST_FXA_TOKEN,
)

sample_chat_request = SAMPLE_CHAT_REQUEST.model_dump(exclude_unset=True)


class TestMockRouterIntegration:
    """Integration tests for the mock router endpoints."""

    def test_mock_chat_completions_success(self, mocked_client_integration):
        """Test successful request to /mock/chat/completions endpoint."""
        response = mocked_client_integration.post(
            "/mock/chat/completions",
            headers={
                "authorization": f"Bearer {TEST_FXA_TOKEN}",
                "service-type": "ai",
                "purpose": "chat",
            },
            json=sample_chat_request,
        )

        assert response.status_code == 200
        response_data = response.json()
        assert (
            response_data["choices"][0]["message"]["content"]
            == "mock completion response"
        )
        assert response_data["model"] == MOCK_MODEL_NAME
        assert response_data["usage"]["prompt_tokens"] == 10
        assert response_data["usage"]["completion_tokens"] == 5
        assert response_data["usage"]["total_tokens"] == 15

    def test_mock_chat_completions_streaming(self, mocked_client_integration):
        """Test streaming request to /mock/chat/completions endpoint."""
        response = mocked_client_integration.post(
            "/mock/chat/completions",
            headers={
                "authorization": f"Bearer {TEST_FXA_TOKEN}",
                "service-type": "ai",
                "purpose": "chat",
            },
            json={
                **sample_chat_request,
                "stream": True,
            },
        )

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")

        content = response.text
        assert 'data: {"choices":[{"delta":{"content":"mock token 1"}}]}\n\n' in content
        assert 'data: {"choices":[{"delta":{"content":"mock token 2"}}]}\n\n' in content
        assert "data: [DONE]\n\n" in content

    def test_mock_chat_completions_missing_auth(self, mocked_client_integration):
        """Test /mock/chat/completions endpoint with missing authentication."""
        response = mocked_client_integration.post(
            "/mock/chat/completions",
            headers={"service-type": "ai", "purpose": "chat"},
            json=sample_chat_request,
        )

        assert response.status_code == 422

    def test_mock_chat_completions_invalid_auth(self, mocked_client_integration):
        """Test /mock/chat/completions endpoint with invalid authentication."""
        response = mocked_client_integration.post(
            "/mock/chat/completions",
            headers={
                "authorization": "Bearer invalid-token",
                "service-type": "ai",
                "purpose": "chat",
            },
            json={
                "model": MOCK_MODEL_NAME,
                "messages": [{"role": "user", "content": "Hello"}],
            },
        )

        assert response.status_code == 401

    def test_mock_search_success(self, mocked_client_integration):
        """Test successful request to /mock/search endpoint."""
        response = mocked_client_integration.post(
            "/mock/search",
            headers={
                "authorization": f"Bearer {TEST_FXA_TOKEN}",
                "service-type": "search",
            },
            json={"query": "browser news", "max_results": 5},
        )

        assert response.status_code == 200
        assert response.json() == MOCK_SEARCH_RESPONSE

    def test_mock_search_missing_auth(self, mocked_client_integration):
        """Test /mock/search endpoint with missing authentication."""
        response = mocked_client_integration.post(
            "/mock/search",
            headers={"service-type": "search"},
            json={"query": "browser news", "max_results": 5},
        )

        assert response.status_code == 422

    def test_mock_search_invalid_auth(self, mocked_client_integration):
        """Test /mock/search endpoint with invalid authentication."""
        response = mocked_client_integration.post(
            "/mock/search",
            headers={
                "authorization": "Bearer invalid-token",
                "service-type": "search",
            },
            json={"query": "browser news", "max_results": 5},
        )

        assert response.status_code == 401

    def test_mock_search_invalid_service_type(self, mocked_client_integration):
        """Test /mock/search endpoint with invalid service type."""
        response = mocked_client_integration.post(
            "/mock/search",
            headers={
                "authorization": f"Bearer {TEST_FXA_TOKEN}",
                "service-type": "invalid",
            },
            json={"query": "browser news", "max_results": 5},
        )

        assert response.status_code == 422

    def test_mock_chat_completions_invalid_service_type(
        self, mocked_client_integration
    ):
        """Test /mock/chat/completions endpoint with invalid service type."""
        response = mocked_client_integration.post(
            "/mock/chat/completions",
            headers={
                "authorization": "Bearer " + TEST_FXA_TOKEN,
                "service-type": "invalid",
            },
            json={
                "model": MOCK_MODEL_NAME,
                "messages": [{"role": "user", "content": "Hello"}],
            },
        )

        assert response.status_code == 422

    def test_mock_chat_completions_no_auth_success(self, mocked_client_integration):
        """Test successful request to /mock/chat/completions_no_auth endpoint."""
        response = mocked_client_integration.post(
            "/mock/chat/completions_no_auth",
            headers={
                "authorization": f"Bearer {TEST_FXA_TOKEN}",
                "service-type": "ai",
                "purpose": "chat",
            },
            json=sample_chat_request,
        )

        assert response.status_code == 200
        response_data = response.json()
        assert (
            response_data["choices"][0]["message"]["content"]
            == "mock completion response"
        )
        assert response_data["model"] == MOCK_MODEL_NAME
        assert response_data["usage"]["prompt_tokens"] == 10
        assert response_data["usage"]["completion_tokens"] == 5
        assert response_data["usage"]["total_tokens"] == 15

    def test_mock_chat_completions_no_auth_streaming(self, mocked_client_integration):
        """Test streaming request to /mock/chat/completions_no_auth endpoint."""
        response = mocked_client_integration.post(
            "/mock/chat/completions_no_auth",
            headers={
                "authorization": f"Bearer {TEST_FXA_TOKEN}",
                "service-type": "ai",
                "purpose": "chat",
            },
            json={
                "model": MOCK_MODEL_NAME,
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": True,
            },
        )

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")

        content = response.text
        assert 'data: {"choices":[{"delta":{"content":"mock token 1"}}]}\n\n' in content
        assert 'data: {"choices":[{"delta":{"content":"mock token 2"}}]}\n\n' in content
        assert "data: [DONE]\n\n" in content

    def test_mock_chat_completions_no_auth_missing_header(
        self, mocked_client_integration
    ):
        """Test /mock/chat/completions_no_auth endpoint with missing authorization header."""
        response = mocked_client_integration.post(
            "/mock/chat/completions_no_auth",
            json=sample_chat_request,
        )

        assert response.status_code == 422

    def test_mock_chat_completions_no_auth_invalid_token(
        self, mocked_client_integration
    ):
        """Test /mock/chat/completions_no_auth endpoint with invalid JWT token."""
        with patch("mlpa.core.routers.mock.mock.fxa_client") as mock_fxa_client:
            mock_api_client = MagicMock()
            mock_api_client.get.return_value = MOCK_JWKS_RESPONSE
            mock_fxa_client.apiclient = mock_api_client

            import jwt

            mock_fxa_client._verify_jwt_token.side_effect = (
                jwt.exceptions.ExpiredSignatureError("Token has expired")
            )

            response = mocked_client_integration.post(
                "/mock/chat/completions_no_auth",
                headers={"authorization": "Bearer invalid-token"},
                json={
                    "model": MOCK_MODEL_NAME,
                    "messages": [{"role": "user", "content": "Hello"}],
                },
            )

            assert response.status_code == 401
            assert (
                "JWT verification failed: Token has expired"
                in response.json()["detail"]
            )

    def test_mock_chat_completions_no_auth_invalid_signature(
        self, mocked_client_integration
    ):
        """Test /mock/chat/completions_no_auth endpoint with invalid token signature."""
        with patch("mlpa.core.routers.mock.mock.fxa_client") as mock_fxa_client:
            mock_api_client = MagicMock()
            mock_api_client.get.return_value = MOCK_JWKS_RESPONSE
            mock_fxa_client.apiclient = mock_api_client

            import jwt

            mock_fxa_client._verify_jwt_token.side_effect = (
                jwt.exceptions.InvalidSignatureError("Invalid signature")
            )

            response = mocked_client_integration.post(
                "/mock/chat/completions_no_auth",
                headers={"authorization": "Bearer invalid-signature-token"},
                json={
                    "model": MOCK_MODEL_NAME,
                    "messages": [{"role": "user", "content": "Hello"}],
                },
            )

            assert response.status_code == 401
            assert "Invalid token signature" in response.json()["detail"]

    def test_mock_chat_completions_no_auth_missing_user_in_token(
        self, mocked_client_integration
    ):
        """Test /mock/chat/completions_no_auth endpoint when JWT token doesn't contain user."""
        with patch("mlpa.core.routers.mock.mock.fxa_client") as mock_fxa_client:
            mock_api_client = MagicMock()
            mock_api_client.get.return_value = MOCK_JWKS_RESPONSE
            mock_fxa_client.apiclient = mock_api_client

            mock_fxa_client._verify_jwt_token.return_value = {
                "client_id": "test-client-id",
                "scope": ["profile:uid"],
            }

            response = mocked_client_integration.post(
                "/mock/chat/completions_no_auth",
                headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
                json={
                    "model": MOCK_MODEL_NAME,
                    "messages": [{"role": "user", "content": "Hello"}],
                },
            )

        assert response.status_code == 400
        assert "User not found from JWT token" in response.json()["error"]

    def test_mock_chat_completions_no_auth_blocked_user(
        self, mocked_client_integration
    ):
        """Test /mock/chat/completions_no_auth endpoint with blocked user."""
        with patch("mlpa.core.routers.mock.mock.fxa_client") as mock_fxa_client:
            mock_api_client = MagicMock()
            mock_api_client.get.return_value = MOCK_JWKS_RESPONSE
            mock_fxa_client.apiclient = mock_api_client

            mock_fxa_client._verify_jwt_token.return_value = {
                "user": "blocked-user-id",
                "client_id": "test-client-id",
                "scope": ["profile:uid"],
            }

            with patch(
                "mlpa.core.routers.mock.mock.get_or_create_user",
                new_callable=AsyncMock,
            ) as mock_get_user:
                mock_get_user.return_value = (
                    {"user_id": "blocked-user-id", "blocked": True},
                    False,
                )

                response = mocked_client_integration.post(
                    "/mock/chat/completions_no_auth",
                    headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
                    json={
                        "model": MOCK_MODEL_NAME,
                        "messages": [{"role": "user", "content": "Hello"}],
                    },
                )

            assert response.status_code == 403
            assert "User is blocked" in response.json()["error"]

    def test_mock_chat_completions_latency_simulation(
        self, mocked_client_integration, monkeypatch
    ):
        """Test that mock endpoints wait MOCK_TTFT_MS before answering."""
        import time

        # Above the 200ms default, so passing proves the setting is read.
        monkeypatch.setattr(env, "MOCK_TTFT_MS", 300)
        start_time = time.time()
        response = mocked_client_integration.post(
            "/mock/chat/completions_no_auth",
            headers={"authorization": f"Bearer {TEST_FXA_TOKEN}"},
            json={
                "model": MOCK_MODEL_NAME,
                "messages": [{"role": "user", "content": "Hello"}],
            },
        )

        assert response.status_code == 200
        assert (time.time() - start_time) >= 0.3


MOCK_ERROR_HEADERS = {
    "authorization": f"Bearer {TEST_FXA_TOKEN}",
    "service-type": "ai",
    "purpose": "chat",
}


@pytest.fixture
def mock_errors_enabled(monkeypatch):
    monkeypatch.setattr(env, "MLPA_MOCK_ERRORS_ENABLED", True)
    monkeypatch.setattr(env, "MOCK_TTFT_MS", 0)
    monkeypatch.setattr(env, "MOCK_HANG_SECONDS", 0)


def _mock_chat(client, scenario, stream=False, after_chunks=None):
    headers = {**MOCK_ERROR_HEADERS, "x-mlpa-mock-error": scenario}
    if after_chunks is not None:
        headers["x-mlpa-mock-error-after-chunks"] = str(after_chunks)
    return client.post(
        "/mock/chat/completions",
        headers=headers,
        json={**sample_chat_request, "stream": stream},
    )


@pytest.mark.usefixtures("mock_errors_enabled")
class TestMockErrors:
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("scenario", MOCK_ERRORS)
    def test_coded_scenarios(self, mocked_client_integration, scenario, stream):
        err = MOCK_ERRORS[scenario]
        response = _mock_chat(mocked_client_integration, scenario, stream)

        if stream and err.upstream:
            assert response.status_code == 200
            assert response.text == f'data: {{"error": {err.error}}}\n\n'
            return
        assert response.status_code == err.status
        assert response.json() == {"error": err.error}
        if err.error == ERROR_CODE_BUDGET_LIMIT_EXCEEDED:
            assert int(response.headers["retry-after"]) > 0
        else:
            assert response.headers.get("retry-after") == err.retry_after

    def test_upstream_status(self, mocked_client_integration):
        response = _mock_chat(mocked_client_integration, "upstream-502")
        assert response.status_code == 502
        assert response.json() == {"error": GENERIC_UPSTREAM_ERROR}

    def test_upstream_status_streaming(self, mocked_client_integration):
        response = _mock_chat(mocked_client_integration, "upstream-502", stream=True)
        assert response.status_code == 200
        assert response.text == (
            f'data: {{"code": 502, "error": "{GENERIC_UPSTREAM_ERROR}"}}\n\n'
        )

    def test_error_after_chunks(self, mocked_client_integration):
        response = _mock_chat(mocked_client_integration, "1", True, after_chunks=2)
        assert response.text == "".join(MOCK_STREAMING_CHUNKS[:2]) + (
            'data: {"error": 1}\n\n'
        )

    def test_html_502(self, mocked_client_integration):
        response = _mock_chat(mocked_client_integration, "html-502")
        assert response.status_code == 502
        assert response.headers["content-type"].startswith("text/html")

    def test_hang_then_normal_response(self, mocked_client_integration):
        response = _mock_chat(mocked_client_integration, "hang")
        assert response.status_code == 200
        assert response.json() == MOCK_CHAT_RESPONSE

    def test_unknown_scenario(self, mocked_client_integration):
        response = _mock_chat(mocked_client_integration, "nope")
        assert response.status_code == 400

    def test_http_errors_skip_auth(self, mocked_client_integration):
        response = mocked_client_integration.post(
            "/mock/chat/completions",
            headers={"x-mlpa-mock-error": "17"},
            json=sample_chat_request,
        )
        assert response.status_code == 401
        assert response.json() == {"error": ERROR_CODE_TOKEN_EXPIRED}

    def test_guest_issue(self, mocked_client_integration):
        response = mocked_client_integration.get(
            "/mock/verify/v1/guest", headers={"x-mlpa-mock-error": "15-issue"}
        )
        assert response.status_code == 404
        assert response.json() == {"error": ERROR_CODE_GUEST_DISABLED}

    @pytest.mark.parametrize("scenario", ["12", "15", "16"])
    def test_guest_refresh(self, mocked_client_integration, scenario):
        response = mocked_client_integration.post(
            "/mock/verify/v1/guest/refresh", headers={"x-mlpa-mock-error": scenario}
        )
        assert response.status_code == MOCK_ERRORS[scenario].status
        assert response.json() == {"error": int(scenario)}

    @pytest.mark.parametrize(
        "method,path",
        [("get", "/mock/verify/v1/guest"), ("post", "/mock/verify/v1/guest/refresh")],
    )
    def test_guest_without_error_returns_fake_token(
        self, mocked_client_integration, method, path
    ):
        response = getattr(mocked_client_integration, method)(path)
        assert response.status_code == 200
        assert response.json() == MOCK_GUEST_TOKEN

    def test_negative_after_chunks_rejected(self, mocked_client_integration):
        response = _mock_chat(
            mocked_client_integration, "1", stream=True, after_chunks=-1
        )
        assert response.status_code == 422


def test_mock_errors_disabled_ignores_header(mocked_client_integration, monkeypatch):
    monkeypatch.setattr(env, "MOCK_TTFT_MS", 0)
    response = _mock_chat(mocked_client_integration, "1")
    assert response.status_code == 200
    assert response.json() == MOCK_CHAT_RESPONSE


def test_every_error_code_has_a_mock():
    codes = {v for k, v in vars(config).items() if k.startswith("ERROR_CODE_")}
    mocked = {err.error for err in MOCK_ERRORS.values()}
    fastly_only = {config.ERROR_CODE_FASTLY_WAF_RATE_LIMIT}
    assert codes - mocked == fastly_only
