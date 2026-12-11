"""Prompt access must respect operator evidence and bot scope."""

from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kryten_api_gate.config import Config, PersonalityPrincipal
from kryten_api_gate.routes.personality import _prompt_call, _settings_call


def setup(scopes):
    config = Config(
        channel="test",
        api_keys=[],
        personality_llm_subjects={"test-bot": "kryten.llm.command"},
    )
    request = Request(
        {
            "type": "http",
            "app": type(
                "App", (), {"state": type("State", (), {"config": config})()}
            )(),
        }
    )
    principal = PersonalityPrincipal(
        token_sha256=sha256(b"fixture").hexdigest(), bots=["test-bot"], scopes=scopes
    )
    client = AsyncMock()
    return request, client, principal


@pytest.mark.asyncio
async def test_prompt_access_needs_evidence_and_correct_bot():
    for bot, scopes, status in [
        ("other-bot", ["read", "evidence"], 404),
        ("test-bot", ["read"], 403),
    ]:
        request, client, principal = setup(scopes)
        with pytest.raises(HTTPException) as error:
            await _prompt_call(request, client, principal, bot, "test-room")
        assert error.value.status_code == status
        client.nats_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_complete_prompt_uses_scoped_command_without_truncation():
    request, client, principal = setup(["read", "evidence"])
    full = "fixture evidence " * 1000
    client.nats_request.return_value = {
        "service": "llm",
        "command": "context.get",
        "success": True,
        "data": {"system_prompt": full, "user_prompt": full},
    }
    result = await _prompt_call(
        request, client, principal, "test-bot", "test-room", "fixture-id"
    )
    assert result["system_prompt"] == full and result["user_prompt"] == full
    payload = client.nats_request.call_args.args[1]
    assert payload["bot_id"] == "test-bot" and payload["room_id"] == "test-room"
    assert payload["correlation_id"] == "fixture-id"


@pytest.mark.asyncio
async def test_missing_session_entry_is_visible_as_not_found():
    request, client, principal = setup(["read", "evidence"])
    client.nats_request.return_value = {
        "service": "llm",
        "command": "context.get",
        "success": False,
    }
    with pytest.raises(HTTPException) as error:
        await _prompt_call(
            request, client, principal, "test-bot", "test-room", "missing"
        )
    assert error.value.status_code == 404


def resolve(coroutine):
    try:
        coroutine.send(None)
    except StopIteration as result:
        return result.value
    raise AssertionError("The settings route unexpectedly suspended")


def test_settings_access_separates_read_and_edit_scopes():
    request, client, principal = setup(["read"])
    with pytest.raises(HTTPException) as error:
        resolve(
            _settings_call(
                request, client, principal, "test-bot", "test-room", "settings.get"
            )
        )
    assert error.value.status_code == 403
    client.nats_request.assert_not_awaited()

    request, client, principal = setup(["read", "evidence"])
    client.nats_request.return_value = {
        "service": "llm",
        "command": "settings.get",
        "success": True,
        "data": {"fingerprint": "a" * 64},
    }
    result = resolve(
        _settings_call(
            request, client, principal, "test-bot", "test-room", "settings.get"
        )
    )
    assert result["fingerprint"] == "a" * 64

    request, client, principal = setup(["read", "edit"])
    client.nats_request.return_value = {
        "service": "llm",
        "command": "settings.source.preview",
        "success": True,
        "data": {"restart_required": True},
    }
    source_result = resolve(
        _settings_call(
            request,
            client,
            principal,
            "test-bot",
            "test-room",
            "settings.source.preview",
            expected_fingerprint="a" * 64,
            updates={"nats": {"servers": ["nats://replacement:4222"]}},
        )
    )
    assert source_result["restart_required"] is True
    assert client.nats_request.call_args.args[1]["command"] == "settings.source.preview"

    request, client, principal = setup(["read", "edit"])
    with pytest.raises(HTTPException):
        resolve(
            _settings_call(
                request,
                client,
                principal,
                "other-bot",
                "test-room",
                "settings.update",
                expected_fingerprint="a" * 64,
                updates={"testing": {"dry_run": True}},
            )
        )
    client.nats_request.assert_not_awaited()


def test_settings_conflict_is_visible_to_console():
    request, client, principal = setup(["read", "edit"])
    client.nats_request.return_value = {
        "service": "llm",
        "command": "settings.preview",
        "success": False,
        "code": "conflict",
        "error": "Refresh settings",
    }

    with pytest.raises(HTTPException) as error:
        resolve(
            _settings_call(
                request,
                client,
                principal,
                "test-bot",
                "test-room",
                "settings.preview",
                expected_fingerprint="a" * 64,
                updates={"testing": {"dry_run": True}},
            )
        )
    assert error.value.status_code == 409
