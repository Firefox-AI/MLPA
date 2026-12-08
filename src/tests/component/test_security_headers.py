import pytest

from mlpa.core.config import env


def test_security_headers_present(mocked_client_integration):
    """Test that security headers are present in API responses."""
    response = mocked_client_integration.get("/health/liveness")

    assert response.status_code == 200
    assert "X-Content-Type-Options" in response.headers
    assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("include_subdomains", [True, False])
def test_hsts_header_present_for_https(
    mocked_client_integration, monkeypatch, include_subdomains
):
    """Test that HSTS header is present when X-Forwarded-Proto is https."""
    monkeypatch.setattr(env, "HSTS_INCLUDE_SUBDOMAINS", include_subdomains)
    response = mocked_client_integration.get(
        "/health/liveness", headers={"X-Forwarded-Proto": "https"}
    )

    assert response.status_code == 200
    expected = f"max-age={env.HSTS_MAX_AGE}"
    if include_subdomains:
        expected += "; includeSubDomains"
    assert response.headers["Strict-Transport-Security"] == expected


def test_hsts_header_not_present_for_http(mocked_client_integration):
    """Test that HSTS header is not present when X-Forwarded-Proto is http."""
    response = mocked_client_integration.get(
        "/health/liveness", headers={"X-Forwarded-Proto": "http"}
    )

    assert response.status_code == 200
    assert "Strict-Transport-Security" not in response.headers


def test_security_headers_configurable(mocked_client_integration, mocker):
    """Test that security headers can be disabled via configuration."""
    mocker.patch(
        "mlpa.core.middleware.security_headers.env.SECURITY_HEADERS_ENABLED", False
    )

    import importlib

    from mlpa.core import middleware

    importlib.reload(middleware.security_headers)

    response = mocked_client_integration.get("/health/liveness")

    assert response.status_code == 200
    assert "X-Content-Type-Options" not in response.headers

    importlib.reload(middleware.security_headers)
