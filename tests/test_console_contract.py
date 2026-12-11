"""Focused version-1 HTTP contract fixtures for future Console routes."""

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError

from kryten_api_gate.schemas.console import (
    CONSOLE_ERROR_STATUS_CODES,
    CONSOLE_RATE_LIMIT_STATUS,
    CONSOLE_RESPONSE_CACHE_CONTROL,
    CONSOLE_RETRY_AFTER_HEADER,
    CONSOLE_ROUTE_CONTRACT,
    CONSOLE_ROUTE_STATUS_CODES,
    CONSOLE_SESSION_TTL_HOURS,
    LIVE_USER_ROUTE,
    LIVE_USER_UNAVAILABLE_STATUS,
    ConsoleCapabilitiesResponse,
    ConsoleErrorResponse,
    ConsoleOtpChallengeResponse,
    ConsoleOtpRequest,
    ConsoleOtpVerifyRequest,
    ConsoleSessionResponse,
    ConsoleVerifyResponse,
    LiveUserResponse,
    console_bearer_allowed_for_protected_route,
)


def test_capabilities_fixture_is_public_https_identity_metadata() -> None:
    fixture = {
        "protocol_version": 1,
        "endpoint_id": "fixture-gateway",
        "public_url": "https://gateway.example.test/kryten/",
        "service": "kryten-api-gate",
        "version": "0.11.0-fixture",
        "domain": "cytu.be",
        "channel": "fixture",
        "auth": "cytube-otp",
        "authorization": "console-api-minus-lifecycle",
        "capabilities": ["personality", "state", "chat"],
    }

    assert ConsoleCapabilitiesResponse.model_validate(fixture).model_dump() == fixture
    with pytest.raises(ValidationError):
        ConsoleCapabilitiesResponse.model_validate(
            {**fixture, "public_url": "http://gateway.example.test/kryten/"}
        )
    with pytest.raises(ValidationError):
        ConsoleCapabilitiesResponse.model_validate(
            {**fixture, "public_url": "https://gateway.example.test/kryten"}
        )
    with pytest.raises(ValidationError):
        ConsoleCapabilitiesResponse.model_validate(
            {**fixture, "public_url": "https://127.0.0.1/kryten/"}
        )
    with pytest.raises(ValidationError):
        ConsoleCapabilitiesResponse.model_validate(
            {
                **fixture,
                "public_url": "https://gateway.example.test/a/%2e%2e/kryten/",
            }
        )


def test_console_http_status_and_auth_dtos_are_frozen() -> None:
    assert CONSOLE_ROUTE_CONTRACT == {
        "capabilities": ("GET", "/api/v1/console/capabilities", 200),
        "otp_request": ("POST", "/api/v1/console/otp/request", 202),
        "otp_verify": ("POST", "/api/v1/console/otp/verify", 200),
        "session": ("GET", "/api/v1/console/session", 200),
        "logout": ("POST", "/api/v1/console/logout", 204),
    }
    assert CONSOLE_ROUTE_STATUS_CODES == {
        "capabilities": 200,
        "otp_request": 202,
        "otp_verify": 200,
        "session": 200,
        "logout": 204,
    }
    assert CONSOLE_ERROR_STATUS_CODES == {
        "invalid_code": 401,
        "session_expired": 401,
        "session_revoked": 401,
        "user_offline": 403,
        "rank_denied": 403,
        "rank_unavailable": 503,
    }
    assert CONSOLE_SESSION_TTL_HOURS == 720
    assert CONSOLE_RATE_LIMIT_STATUS == 429
    assert CONSOLE_RETRY_AFTER_HEADER == "Retry-After"
    assert CONSOLE_RESPONSE_CACHE_CONTROL == "no-store"
    assert LIVE_USER_ROUTE == "/api/v1/state/live-user/{username}"
    assert LIVE_USER_UNAVAILABLE_STATUS == 503

    assert ConsoleOtpRequest.model_validate({"username": "Alice"}).username == "Alice"
    assert (
        ConsoleOtpChallengeResponse.model_validate(
            {"challenge_id": "opaque-fixture", "expires_in": 300}
        ).expires_in
        == 300
    )
    assert (
        ConsoleOtpVerifyRequest.model_validate(
            {"challenge_id": "opaque-fixture", "code": "012345"}
        ).code
        == "012345"
    )
    assert (
        ConsoleVerifyResponse.model_validate(
            {
                "token": "fixture-bearer",
                "username": "Alice",
                "rank": 3,
                "expires_at": 1_800_000_000,
            }
        ).rank
        == 3
    )
    assert (
        ConsoleSessionResponse.model_validate(
            {"username": "Alice", "rank": 5, "expires_at": 1_800_000_000}
        ).rank
        == 5
    )
    assert (
        ConsoleErrorResponse.model_validate(
            {"detail": {"code": "rank_unavailable"}}
        ).detail.code
        == "rank_unavailable"
    )

    with pytest.raises(ValidationError):
        ConsoleOtpVerifyRequest.model_validate(
            {"challenge_id": "opaque-fixture", "code": "12345"}
        )
    with pytest.raises(ValidationError):
        ConsoleVerifyResponse.model_validate(
            {
                "token": "fixture-bearer",
                "username": "Alice",
                "rank": 2,
                "expires_at": 1_800_000_000,
            }
        )


def test_console_bearer_is_all_protected_routes_minus_lifecycle() -> None:
    assert console_bearer_allowed_for_protected_route("/api/v1/chat/send")
    assert console_bearer_allowed_for_protected_route(
        "/api/v1/personality/bots/fixture/state"
    )
    assert not console_bearer_allowed_for_protected_route("/api/v1/system/reload")
    assert not console_bearer_allowed_for_protected_route("/api/v1/system/shutdown")
    assert not console_bearer_allowed_for_protected_route("/api/v1/console/otp/request")
    assert not console_bearer_allowed_for_protected_route(
        "/api/v1/deployment/future", lifecycle_capability=True
    )


def test_live_user_fixture_is_online_or_offline_and_strict() -> None:
    adapter = TypeAdapter(LiveUserResponse)

    assert (
        adapter.validate_python(
            {"status": "online", "username": "Alice", "rank": 3}
        ).status
        == "online"
    )
    assert adapter.validate_python({"status": "offline"}).status == "offline"

    with pytest.raises(ValidationError):
        adapter.validate_python({"status": "offline", "username": "Alice"})
    with pytest.raises(ValidationError):
        adapter.validate_python({"status": "online", "username": "Alice", "rank": "3"})


def test_static_api_key_still_authorizes_lifecycle_route(
    client, mock_client: AsyncMock
) -> None:
    mock_client.reload_config.return_value = {"success": True}

    response = client.post("/api/v1/system/reload")

    assert response.status_code == 200
    assert response.json() == {"result": {"success": True}}
    mock_client.reload_config.assert_awaited_once_with()


def test_static_lifecycle_auth_still_rejects_missing_or_unknown_bearer(
    app, mock_client: AsyncMock
) -> None:
    missing = TestClient(app).post("/api/v1/system/reload")
    unknown = TestClient(
        app, headers={"Authorization": "Bearer console-or-other-unknown"}
    ).post("/api/v1/system/reload")

    assert missing.status_code == 401
    assert unknown.status_code == 401
    mock_client.reload_config.assert_not_awaited()
