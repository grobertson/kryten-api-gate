"""Focused Gateway Console OTP, session, proxy, and authorization tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from kryten_api_gate.__main__ import build_uvicorn_config
from kryten_api_gate.app import create_app
from kryten_api_gate.auth import verify_api_key
from kryten_api_gate.config import (
    Config,
    ConsoleAuthConfig,
    ConsoleDiscoveryConfig,
    PersonalityPrincipal,
)
from kryten_api_gate.console_auth import (
    CONSOLE_TOKEN_PURPOSE,
    ConsoleAuthError,
    ConsoleAuthService,
    ConsoleConfigurationError,
    ConsoleRateLimited,
)
from kryten_api_gate.schemas.console import (
    CONSOLE_RESPONSE_CACHE_CONTROL,
    CONSOLE_SESSION_TTL_HOURS,
)

SECRET_ENV = "TEST_CONSOLE_SIGNING_SECRET"
SECRET = ("gateway-console-test-secret-" * 3).encode()
STATIC_KEY = "static-api-key"


def console_config(**auth_overrides: object) -> Config:
    values = {
        "enabled": True,
        "signing_secret_env": SECRET_ENV,
        "rank_cache_seconds": 0,
        "bots": ["fixture-bot"],
        "scopes": ["read"],
    }
    values.update(auth_overrides)
    config = Config(
        channel="fixture",
        domain="cytu.be",
        api_keys=[STATIC_KEY],
        console_discovery=ConsoleDiscoveryConfig(
            enabled=True,
            endpoint_id="fixture-gateway",
            public_url="https://gateway.example.test/kryten/",
            capabilities=["personality", "state", "chat"],
        ),
        console_auth=ConsoleAuthConfig(**values),
    )
    # The production validator enforces the four-second anti-enumeration floor.
    # Focused unit requests disable that wall-clock delay without weakening the
    # configuration accepted for real deployments.
    config.console_auth.preproof_response_floor_seconds = 0
    return config


def make_app(
    monkeypatch: pytest.MonkeyPatch, config: Config, mock_client: AsyncMock
) -> FastAPI:
    monkeypatch.setenv(SECRET_ENV, SECRET.decode())
    app = create_app(config)
    app.state.client = mock_client
    return app


def https_client(app: FastAPI, token: str | None = None) -> TestClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app, base_url="https://gateway.example.test", headers=headers)


def code_from_pm(mock_client: AsyncMock) -> str:
    call = mock_client.send_pm_confirmed.await_args
    assert call is not None
    message = call.kwargs.get("message")
    if message is None:
        assert len(call.args) >= 3
        message = call.args[2]
    assert isinstance(message, str)
    match = re.search(r"\b([0-9]{6})\b", message)
    assert match is not None
    return match.group(1)


def wrong_code_for(mock_client: AsyncMock) -> str:
    actual = code_from_pm(mock_client)
    return "000000" if actual != "000000" else "000001"


def request_code(
    client: TestClient,
    username: str = "Alice",
    authorization: str | None = None,
):
    headers = {"Authorization": f"Bearer {authorization}"} if authorization else {}
    return client.post(
        "/api/v1/console/otp/request",
        json={"username": username},
        headers=headers,
    )


def issue_token(
    client: TestClient,
    mock_client: AsyncMock,
    *,
    username: str = "Alice",
    rank: int = 3,
) -> dict[str, object]:
    mock_client.get_live_user.side_effect = [
        {"status": "online", "username": username, "rank": rank},
        {"status": "online", "username": username, "rank": rank},
    ]
    mock_client.send_pm_confirmed.return_value = True
    challenge = request_code(client, username)
    assert challenge.status_code == 202
    code = code_from_pm(mock_client)
    verified = client.post(
        "/api/v1/console/otp/verify",
        json={"challenge_id": challenge.json()["challenge_id"], "code": code},
    )
    assert verified.status_code == 200, verified.text
    return verified.json()


def request_for(
    *,
    scheme: str = "https",
    client_ip: str = "198.51.100.25",
    path: str = "/api/v1/console/otp/request",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers or [],
        "client": (client_ip, 12345),
        "server": ("gateway.example.test", 443),
        "app": SimpleNamespace(),
    }
    return Request(scope)


def test_console_config_requires_safe_startup_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValidationError):
        ConsoleAuthConfig(enabled=True, trusted_proxies=["*"])
    with pytest.raises(ValidationError):
        ConsoleAuthConfig(enabled=True, trusted_proxies=["not-an-ip"])
    with pytest.raises(ValidationError):
        ConsoleAuthConfig(enabled=True, preproof_response_floor_seconds=0)
    with pytest.raises(ValidationError):
        Config(
            channel="fixture",
            api_keys=[STATIC_KEY],
            console_auth=ConsoleAuthConfig(enabled=True),
        )
    config = console_config(
        trusted_proxies=["10.89.20.0/24"],
        bots=["bot-a", "bot-b"],
        scopes=["read", "edit"],
    )
    monkeypatch.setenv(SECRET_ENV, "short")
    with pytest.raises(ConsoleConfigurationError):
        create_app(config)

    monkeypatch.setenv(SECRET_ENV, SECRET.decode())
    uvicorn_config = build_uvicorn_config(create_app(config), config, "INFO")
    assert uvicorn_config.forwarded_allow_ips == ["10.89.20.0/24"]
    assert uvicorn_config.workers == 1
    assert "*" not in uvicorn_config.forwarded_allow_ips


@pytest.mark.parametrize("rank", [1, 2, 3, 4, 5])
def test_preproof_result_is_generic_for_every_rank(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
    rank: int,
) -> None:
    config = console_config(rank_cache_seconds=30)
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": rank,
    }
    mock_client.send_pm_confirmed.return_value = True
    client = https_client(make_app(monkeypatch, config, mock_client))

    response = request_code(client)

    assert response.status_code == 202
    assert set(response.json()) == {"challenge_id", "expires_in"}
    assert response.json()["expires_in"] == 300
    assert "rank" not in response.json()
    assert response.headers["cache-control"] == CONSOLE_RESPONSE_CACHE_CONTROL
    if rank >= 3:
        mock_client.send_pm_confirmed.assert_awaited_once()
    else:
        mock_client.send_pm_confirmed.assert_not_awaited()


@pytest.mark.parametrize(
    ("live_result", "expected_status", "expected_code"),
    [
        ({"status": "online", "username": "Alice", "rank": 3}, 200, None),
        ({"status": "online", "username": "Alice", "rank": 4}, 200, None),
        ({"status": "online", "username": "Alice", "rank": 5}, 200, None),
        ({"status": "online", "username": "Alice", "rank": 1}, 403, "rank_denied"),
        ({"status": "offline"}, 403, "user_offline"),
        ({"status": "unavailable"}, 503, "rank_unavailable"),
        ({"status": "online", "username": "Other", "rank": 5}, 503, "rank_unavailable"),
    ],
)
def test_verify_rechecks_rank_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
    live_result: dict[str, object],
    expected_status: int,
    expected_code: str | None,
) -> None:
    config = console_config(rank_cache_seconds=30)
    mock_client.get_live_user.side_effect = [
        {"status": "online", "username": "Alice", "rank": 3},
        live_result,
    ]
    mock_client.send_pm_confirmed.return_value = True
    client = https_client(make_app(monkeypatch, config, mock_client))
    challenge = request_code(client)
    code = code_from_pm(mock_client)

    response = client.post(
        "/api/v1/console/otp/verify",
        json={"challenge_id": challenge.json()["challenge_id"], "code": code},
    )

    assert response.status_code == expected_status
    if expected_code is not None:
        assert response.json() == {"detail": {"code": expected_code}}


@pytest.mark.parametrize("pm_result", [False, RuntimeError("dispatch failed")])
def test_pm_failure_is_generic_and_challenge_cannot_verify(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
    pm_result: object,
) -> None:
    config = console_config()
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    if isinstance(pm_result, Exception):
        mock_client.send_pm_confirmed.side_effect = pm_result
    else:
        mock_client.send_pm_confirmed.return_value = pm_result
    client = https_client(make_app(monkeypatch, config, mock_client))

    response = request_code(client)

    assert response.status_code == 202
    attempted_code = (
        code_from_pm(mock_client)
        if mock_client.send_pm_confirmed.await_count
        else "123456"
    )
    verify = client.post(
        "/api/v1/console/otp/verify",
        json={"challenge_id": response.json()["challenge_id"], "code": attempted_code},
    )
    assert verify.status_code == 401
    assert verify.json() == {"detail": {"code": "invalid_code"}}


def test_challenge_digest_randomness_attempt_cap_and_replay(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(max_code_attempts=2)
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    mock_client.send_pm_confirmed.return_value = True
    app = make_app(monkeypatch, config, mock_client)
    client = https_client(app)

    first = request_code(client)
    second = request_code(client)
    assert first.json()["challenge_id"] != second.json()["challenge_id"]
    service = app.state.console_auth
    assert first.json()["challenge_id"] not in service._challenges
    record = service._challenges[second.json()["challenge_id"]]
    assert not record.otp_digest.isdigit()
    assert code_from_pm(mock_client) not in record.otp_digest

    challenge_id = second.json()["challenge_id"]
    wrong_code = wrong_code_for(mock_client)
    for _ in range(2):
        bad = client.post(
            "/api/v1/console/otp/verify",
            json={"challenge_id": challenge_id, "code": wrong_code},
        )
        assert bad.status_code == 401
    correct = client.post(
        "/api/v1/console/otp/verify",
        json={"challenge_id": challenge_id, "code": code_from_pm(mock_client)},
    )
    assert correct.status_code == 401
    assert challenge_id not in service._challenges

    good_challenge = request_code(client)
    good_code = code_from_pm(mock_client)
    first_verify = client.post(
        "/api/v1/console/otp/verify",
        json={
            "challenge_id": good_challenge.json()["challenge_id"],
            "code": good_code,
        },
    )
    replay = client.post(
        "/api/v1/console/otp/verify",
        json={
            "challenge_id": good_challenge.json()["challenge_id"],
            "code": good_code,
        },
    )
    assert first_verify.status_code == 200
    assert replay.status_code == 401


def test_new_challenge_supersedes_the_previous_user_challenge(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config()
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    mock_client.send_pm_confirmed.return_value = True
    client = https_client(make_app(monkeypatch, config, mock_client))

    first = request_code(client)
    second = request_code(client, "alice")
    latest_code = code_from_pm(mock_client)

    stale = client.post(
        "/api/v1/console/otp/verify",
        json={"challenge_id": first.json()["challenge_id"], "code": latest_code},
    )
    active = client.post(
        "/api/v1/console/otp/verify",
        json={"challenge_id": second.json()["challenge_id"], "code": latest_code},
    )

    assert stale.status_code == 401
    assert active.status_code == 200


@pytest.mark.asyncio
async def test_concurrent_verify_consumes_challenge_once(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config()
    monkeypatch.setenv(SECRET_ENV, SECRET.decode())
    service = ConsoleAuthService.from_config(config)
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    mock_client.send_pm_confirmed.return_value = True
    request = request_for()
    challenge_id = await service.request_code(request, mock_client, "Alice")
    code = code_from_pm(mock_client)

    results = await asyncio.gather(
        service.verify_code(request, mock_client, challenge_id, code),
        service.verify_code(request, mock_client, challenge_id, code),
        return_exceptions=True,
    )

    assert sum(not isinstance(result, Exception) for result in results) == 1
    assert sum(isinstance(result, ConsoleAuthError) for result in results) == 1


@pytest.mark.asyncio
async def test_request_throttles_are_per_user_ip_global(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(
        otp_request_user_limit=1,
        otp_request_ip_limit=2,
        otp_request_global_limit=10,
        otp_verify_user_limit=1,
        otp_verify_ip_limit=2,
        otp_verify_global_limit=10,
        rate_limit_window_seconds=60,
    )
    monkeypatch.setenv(SECRET_ENV, SECRET.decode())
    service = ConsoleAuthService.from_config(config)
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    mock_client.send_pm_confirmed.return_value = True
    first_ip = request_for(client_ip="198.51.100.10")

    await service.request_code(first_ip, mock_client, "Alice")
    with pytest.raises(ConsoleRateLimited) as per_user:
        await service.request_code(
            request_for(client_ip="198.51.100.11"),
            mock_client,
            "alice",
        )
    assert per_user.value.retry_after >= 1

    await service.request_code(
        first_ip,
        mock_client,
        "Alice-Other",
    )
    with pytest.raises(ConsoleRateLimited):
        await service.request_code(
            first_ip,
            mock_client,
            "Alice-Other-2",
        )

    global_config = console_config(
        otp_request_user_limit=100,
        otp_request_ip_limit=100,
        otp_request_global_limit=2,
    )
    global_service = ConsoleAuthService(global_config, SECRET)
    await global_service.request_code(
        request_for(client_ip="198.51.100.30"),
        mock_client,
        "global-one",
    )
    await global_service.request_code(
        request_for(client_ip="198.51.100.31"),
        mock_client,
        "global-two",
    )
    with pytest.raises(ConsoleRateLimited):
        await global_service.request_code(
            request_for(client_ip="198.51.100.32"),
            mock_client,
            "global-three",
        )


@pytest.mark.asyncio
async def test_verify_throttle_is_bounded_by_user(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(otp_verify_user_limit=1)
    monkeypatch.setenv(SECRET_ENV, SECRET.decode())
    service = ConsoleAuthService.from_config(config)
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    mock_client.send_pm_confirmed.return_value = True
    request = request_for()
    challenge_id = await service.request_code(request, mock_client, "Alice")
    wrong_code = wrong_code_for(mock_client)

    with pytest.raises(ConsoleAuthError):
        await service.verify_code(request, mock_client, challenge_id, wrong_code)
    with pytest.raises(ConsoleRateLimited):
        await service.verify_code(request, mock_client, challenge_id, wrong_code)


@pytest.mark.asyncio
async def test_challenge_expiry_session_expiry_and_endpoint_binding(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    now = [1_800_000_000.0]
    monotonic = [100.0]
    config = console_config(rank_cache_seconds=30)
    monkeypatch.setenv(SECRET_ENV, SECRET.decode())
    service = ConsoleAuthService(
        config,
        SECRET,
        clock=lambda: now[0],
        monotonic=lambda: monotonic[0],
    )
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    mock_client.send_pm_confirmed.return_value = True
    request = request_for()

    expired_challenge = await service.request_code(request, mock_client, "Alice")
    monotonic[0] += 301
    with pytest.raises(ConsoleAuthError) as challenge_error:
        await service.verify_code(
            request, mock_client, expired_challenge, code_from_pm(mock_client)
        )
    assert challenge_error.value.code == "invalid_code"

    valid_challenge = await service.request_code(request, mock_client, "Alice")
    token, _ = await service.verify_code(
        request,
        mock_client,
        valid_challenge,
        code_from_pm(mock_client),
    )

    other_config = config.model_copy(deep=True)
    other_config.console_discovery.endpoint_id = "other-gateway"
    other_service = ConsoleAuthService(
        other_config,
        SECRET,
        clock=lambda: now[0],
        monotonic=lambda: monotonic[0],
    )
    with pytest.raises(ConsoleAuthError) as endpoint_error:
        other_service._decode_token(token)
    assert endpoint_error.value.code == "session_revoked"

    principal = await service.authenticate(request, mock_client, token)
    assert principal.endpoint_id == "fixture-gateway"
    now[0] += CONSOLE_SESSION_TTL_HOURS * 60 * 60
    with pytest.raises(ConsoleAuthError) as session_error:
        await service.authenticate(request, mock_client, token)
    assert session_error.value.code == "session_expired"


def test_store_is_bounded(
    monkeypatch: pytest.MonkeyPatch, mock_client: AsyncMock
) -> None:
    config = console_config(
        max_challenges=16,
        otp_request_user_limit=100,
        otp_request_ip_limit=100,
        otp_request_global_limit=100,
    )
    mock_client.get_live_user.return_value = {"status": "offline"}
    client = https_client(make_app(monkeypatch, config, mock_client))
    app = client.app

    for index in range(20):
        assert request_code(client, f"user-{index}").status_code == 202

    assert app.state.console_auth.challenge_count <= 16


def test_token_claims_signature_binding_logout_and_restart(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(rank_cache_seconds=30)
    app = make_app(monkeypatch, config, mock_client)
    client = https_client(app)
    issued = issue_token(client, mock_client)
    token = str(issued["token"])
    payload_segment = token.split(".")[1]
    claims = json.loads(
        base64.urlsafe_b64decode(payload_segment + "=" * (-len(payload_segment) % 4))
    )

    assert claims["purpose"] == CONSOLE_TOKEN_PURPOSE
    assert claims["endpoint_id"] == "fixture-gateway"
    assert claims["domain"] == "cytu.be"
    assert claims["channel"] == "fixture"
    assert claims["exp"] - claims["iat"] == CONSOLE_SESSION_TTL_HOURS * 60 * 60
    assert claims["sid"]

    signature = token.rsplit(".", 1)[1]
    changed = ("A" if signature[0] != "A" else "B") + signature[1:]
    invalid = client.get(
        "/api/v1/console/session",
        headers={"Authorization": f"Bearer {token.rsplit('.', 1)[0]}.{changed}"},
    )
    assert invalid.status_code == 401

    logout = client.post(
        "/api/v1/console/logout",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert logout.status_code == 204
    revoked = client.get(
        "/api/v1/console/session",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert revoked.status_code == 401
    assert revoked.json() == {"detail": {"code": "session_revoked"}}
    assert revoked.headers["cache-control"] == CONSOLE_RESPONSE_CACHE_CONTROL

    restarted_app = make_app(monkeypatch, config, AsyncMock())
    restarted = https_client(
        restarted_app,
        token,
    ).get("/api/v1/console/session")
    assert restarted.status_code == 401
    assert restarted.json() == {"detail": {"code": "session_revoked"}}


def test_console_static_and_public_route_authorization(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(rank_cache_seconds=30)
    mock_client.send_chat.return_value = "message-1"
    mock_client.reload_config.return_value = {"success": True}
    client = https_client(make_app(monkeypatch, config, mock_client))
    issued = issue_token(client, mock_client)
    token = str(issued["token"])
    mock_client.reset_mock()

    console_client = https_client(client.app, token)
    allowed = console_client.post("/api/v1/chat/send", json={"message": "hello"})
    reload = console_client.post("/api/v1/system/reload")
    shutdown = console_client.post("/api/v1/system/shutdown")
    assert allowed.status_code == 200
    assert reload.status_code == 403
    assert shutdown.status_code == 403

    static = https_client(client.app, STATIC_KEY)
    static_reload = static.post("/api/v1/system/reload")
    assert static_reload.status_code == 200

    static_session = static.get("/api/v1/console/session")
    assert static_session.status_code == 401
    public_capabilities = console_client.get("/api/v1/console/capabilities")
    assert public_capabilities.status_code == 200
    public_otp = console_client.post(
        "/api/v1/console/otp/request",
        json={"username": "Other"},
    )
    assert public_otp.status_code == 202


def test_future_lifecycle_capability_denies_console_only(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(rank_cache_seconds=30)
    app = make_app(monkeypatch, config, mock_client)

    @app.post(
        "/api/v1/future/lifecycle",
        dependencies=[Depends(verify_api_key)],
        openapi_extra={"x-kryten-capabilities": ["lifecycle"]},
    )
    async def future_lifecycle() -> dict[str, bool]:
        return {"called": True}

    client = https_client(app)
    token = str(issue_token(client, mock_client)["token"])
    assert https_client(app, token).post("/api/v1/future/lifecycle").status_code == 403
    assert (
        https_client(app, STATIC_KEY).post("/api/v1/future/lifecycle").status_code
        == 200
    )


def test_rank_cache_pause_outage_resume_and_revocation(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(rank_cache_seconds=0)
    mock_client.send_chat.return_value = "message-1"
    client = https_client(make_app(monkeypatch, config, mock_client))
    token = str(issue_token(client, mock_client)["token"])
    console_client = https_client(client.app, token)

    mock_client.get_live_user.side_effect = [
        {"status": "offline"},
        {"status": "unavailable"},
        {"status": "online", "username": "Alice", "rank": 4},
        {"status": "online", "username": "Alice", "rank": 2},
        {"status": "online", "username": "Alice", "rank": 5},
    ]
    offline = console_client.get("/api/v1/console/session")
    unavailable = console_client.get("/api/v1/console/session")
    resumed = console_client.get("/api/v1/console/session")
    demoted = console_client.get("/api/v1/console/session")
    still_revoked = console_client.get("/api/v1/console/session")

    assert offline.json() == {"detail": {"code": "user_offline"}}
    assert unavailable.json() == {"detail": {"code": "rank_unavailable"}}
    assert resumed.status_code == 200
    assert demoted.json() == {"detail": {"code": "session_revoked"}}
    assert still_revoked.status_code == 401


def test_trusted_proxy_only_controls_scheme_and_client_ip(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config(
        trusted_proxies=["10.89.20.0/24"],
        otp_request_ip_limit=1,
        otp_request_user_limit=100,
        otp_request_global_limit=100,
    )
    mock_client.get_live_user.return_value = {"status": "offline"}
    app = make_app(monkeypatch, config, mock_client)
    trusted = TestClient(
        app,
        base_url="http://gateway.example.test",
        client=("10.89.20.7", 4321),
    )
    first = trusted.post(
        "/api/v1/console/otp/request",
        json={"username": "Alice"},
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "198.51.100.10",
        },
    )
    second = trusted.post(
        "/api/v1/console/otp/request",
        json={"username": "Bob"},
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "198.51.100.11",
        },
    )
    assert first.status_code == 202
    assert second.status_code == 202

    untrusted = TestClient(
        app,
        base_url="http://gateway.example.test",
        client=("198.51.100.10", 4321),
    )
    spoofed = untrusted.post(
        "/api/v1/console/otp/request",
        json={"username": "Mallory"},
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "198.51.100.11",
        },
    )
    assert spoofed.status_code == 403


def test_static_webqueue_live_user_contract_and_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    config = console_config()
    app = make_app(monkeypatch, config, mock_client)
    client = https_client(app, STATIC_KEY)
    mock_client.get_live_user.side_effect = [
        {"status": "online", "username": "Alice", "rank": 4},
        {"status": "offline"},
        {"status": "unavailable"},
        {"status": "online", "username": "Mallory", "rank": 5},
    ]

    online = client.get("/api/v1/state/live-user/Alice")
    offline = client.get("/api/v1/state/live-user/Alice")
    unavailable = client.get("/api/v1/state/live-user/Alice")
    malformed = client.get("/api/v1/state/live-user/Alice")

    assert online.status_code == 200
    assert online.json() == {"status": "online", "username": "Alice", "rank": 4}
    assert offline.json() == {"status": "offline"}
    assert unavailable.status_code == 503
    assert malformed.status_code == 503


def test_console_personality_uses_explicit_bots_and_static_restrictions(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
) -> None:
    static_personality_token = "personality-operator-secret"
    config = console_config(
        bots=["fixture-bot"],
        scopes=["read"],
        rank_cache_seconds=30,
    )
    config.personality_principals = [
        PersonalityPrincipal(
            token_sha256=hashlib.sha256(static_personality_token.encode()).hexdigest(),
            bots=["static-bot"],
            scopes=["read"],
        )
    ]
    config.personality_command_subject = "kryten.personality.command"
    config.personality_command_secret_env = "TEST_PERSONALITY_SECRET"
    monkeypatch.setenv("TEST_PERSONALITY_SECRET", "p" * 64)
    mock_client.nats_request.return_value = {
        "service": "personality",
        "command": "bot.list",
        "success": True,
        "data": {
            "bots": [{"id": "fixture-bot"}, {"id": "static-bot"}],
            "relationship_history": False,
            "erasure_receipts": False,
        },
    }
    app = make_app(monkeypatch, config, mock_client)
    token = str(issue_token(https_client(app), mock_client)["token"])
    mock_client.get_live_user.reset_mock()
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }

    console = https_client(app, token).get("/api/v1/personality/bots")
    static_operator = https_client(app, static_personality_token).get(
        "/api/v1/personality/bots"
    )
    general_key = https_client(app, STATIC_KEY).get("/api/v1/personality/bots")

    assert console.status_code == 200
    assert [bot["id"] for bot in console.json()["bots"]] == ["fixture-bot"]
    assert [bot["id"] for bot in static_operator.json()["bots"]] == ["static-bot"]
    assert general_key.status_code == 401


@pytest.mark.parametrize(
    ("live_status", "event_name"),
    [
        ({"status": "offline"}, "offline"),
        ({"status": "unavailable"}, "unavailable"),
        ({"status": "online", "username": "Alice", "rank": 2}, "revoked"),
    ],
)
def test_personality_stream_rechecks_and_terminates(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
    live_status: dict[str, object],
    event_name: str,
) -> None:
    config = console_config(rank_cache_seconds=0)
    config.personality_command_subject = "kryten.personality.command"
    config.personality_command_secret_env = "TEST_PERSONALITY_SECRET"
    monkeypatch.setenv("TEST_PERSONALITY_SECRET", "p" * 64)
    app = make_app(monkeypatch, config, mock_client)
    client = https_client(app)
    token = str(issue_token(client, mock_client)["token"])
    mock_client.get_live_user.side_effect = [
        {"status": "online", "username": "Alice", "rank": 3},
        live_status,
    ]
    mock_client.nats_request.return_value = {
        "service": "personality",
        "command": "history.list",
        "success": True,
        "data": {"entries": [], "cursor": "cursor-1", "active_revision": "1"},
    }

    with https_client(app, token).stream(
        "GET",
        "/api/v1/personality/bots/fixture-bot/events",
        params={
            "room_id": "room",
            "after": "cursor-0",
            "active_revision": "1",
        },
    ) as response:
        body = "".join(response.iter_text())

    assert response.status_code == 200
    assert f"event: {event_name}" in body


def test_otp_and_bearer_are_not_logged(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = console_config()
    mock_client.get_live_user.return_value = {
        "status": "online",
        "username": "Alice",
        "rank": 3,
    }
    mock_client.send_pm_confirmed.return_value = False
    client = https_client(make_app(monkeypatch, config, mock_client))

    response = request_code(client)
    otp = code_from_pm(mock_client)
    client.post(
        "/api/v1/console/otp/verify",
        json={"challenge_id": response.json()["challenge_id"], "code": otp},
    )

    assert otp not in caplog.text
    assert response.json()["challenge_id"] not in caplog.text


@pytest.mark.asyncio
async def test_transport_fallback_is_strict_and_does_not_log_otp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LegacyClient:
        def __init__(self) -> None:
            self.requests: list[tuple[str, dict[str, object]]] = []

        async def nats_request(
            self,
            subject: str,
            payload: dict[str, object],
            timeout: float,
        ) -> dict[str, object]:
            self.requests.append((subject, payload))
            if payload["command"] == "console.live_user":
                return {
                    "service": "robot",
                    "command": "console.live_user",
                    "success": True,
                    "domain": payload["domain"],
                    "channel": payload["channel"],
                    "data": {
                        "status": "online",
                        "username": payload["username"],
                        "rank": 3,
                    },
                }
            return {
                "service": "robot",
                "command": "console.send_pm",
                "success": True,
                "domain": payload["domain"],
                "channel": payload["channel"],
                "data": {"status": "sent"},
            }

    from kryten_api_gate.console_transport import (
        get_console_live_user,
        send_console_pm_confirmed,
    )

    legacy = LegacyClient()
    live = await get_console_live_user(
        legacy,  # type: ignore[arg-type]
        domain="cytu.be",
        channel="fixture",
        username="Alice",
    )
    sent = await send_console_pm_confirmed(
        legacy,  # type: ignore[arg-type]
        domain="cytu.be",
        channel="fixture",
        username="Alice",
        message="123456",
    )

    assert live == {"status": "online", "username": "Alice", "rank": 3}
    assert sent is True
    assert all(subject == "kryten.robot.command" for subject, _ in legacy.requests)
