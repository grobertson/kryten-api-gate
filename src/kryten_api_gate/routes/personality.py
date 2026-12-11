"""Private operator routes backed by signed personality commands."""

import asyncio
import hmac
import json
import os
import time
from collections.abc import AsyncIterator
from hashlib import sha256
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from kryten import KrytenClient, KrytenError
from pydantic import BaseModel, ConfigDict, Field

from ..auth import verify_console_bearer
from ..config import Config, PersonalityPrincipal
from ..console_auth import InvalidConsoleToken
from ..deps import get_client

router = APIRouter()
bearer = HTTPBearer(auto_error=False)


def _find(config: Config, token: str) -> PersonalityPrincipal | None:
    if not token or len(token) > 512 or token in config.api_keys:
        return None
    digest = sha256(token.encode()).hexdigest()
    matches = [
        principal
        for principal in config.personality_principals
        if hmac.compare_digest(principal.token_sha256, digest)
    ]
    return matches[0] if len(matches) == 1 and "read" in matches[0].scopes else None


async def _operator(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    client: KrytenClient = Depends(get_client),
) -> PersonalityPrincipal:
    return await _operator_for_token(
        request,
        client,
        credentials.credentials if credentials else "",
    )


async def _operator_for_token(
    request: Request,
    client: KrytenClient,
    token: str,
) -> PersonalityPrincipal:
    config: Config = request.app.state.config
    static_principal = _find(config, token)
    if static_principal is not None:
        return static_principal

    if not token:
        raise _personality_credential_required()
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    try:
        console_principal = await verify_console_bearer(
            request,
            credentials,
            client,
            recheck_rank=True,
        )
    except InvalidConsoleToken as exc:
        raise _personality_credential_required() from exc
    if "read" not in console_principal.scopes:
        raise HTTPException(403, "Personality read access is required")
    return cast(PersonalityPrincipal, console_principal)


def _personality_credential_required() -> HTTPException:
    return HTTPException(
        401,
        "Personality operator credential required",
        headers={"WWW-Authenticate": "Bearer"},
    )


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(pattern=r"^[0-9]{1,19}$")
    profile: dict[str, Any]


class ProbeRequest(PreviewRequest):
    probe: dict[str, float] | None = None


class ActivationRequest(PreviewRequest):
    preview_token: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: str = Field(min_length=1, max_length=128)


async def _call(
    request: Request,
    client: KrytenClient,
    principal: PersonalityPrincipal,
    command: str,
    *,
    bot: str | None = None,
    **parameters: Any,
) -> dict[str, Any]:
    if bot is not None and bot not in principal.bots:
        raise HTTPException(404, "Bot is unavailable")
    if command.startswith("profile.") and "edit" not in principal.scopes:
        raise HTTPException(403, "Edit access is required")
    if (
        command == "reply.get" or command.startswith("relationship.")
    ) and "evidence" not in principal.scopes:
        raise HTTPException(403, "Evidence access is required")
    if command.startswith("erasure.") and "erasure" not in principal.scopes:
        raise HTTPException(403, "Erasure access is required")
    config: Config = request.app.state.config
    service = "memory" if command.startswith("memory.") else "personality"
    if service == "memory":
        if "memory_read" not in principal.scopes or (
            command in {"memory.correct", "memory.expire", "memory.retention.update"}
            and "memory_edit" not in principal.scopes
        ):
            raise HTTPException(403, "Memory access is required")
        subject = config.personality_memory_subjects.get(bot or "")
        if not subject:
            raise HTTPException(404, "Bot memory is unavailable")
        secret = os.environ.get(config.personality_memory_secret_env, "")
    else:
        subject = config.personality_command_subject
        secret = os.environ.get(config.personality_command_secret_env, "")
    if len(secret) < 32 or not subject:
        raise HTTPException(503, "Personality gateway unavailable")
    payload = {
        "service": service,
        "command": command,
        "issued_at": int(time.time()),
        "bot_id": bot,
        "scopes": list(principal.scopes),
        "allowed_bots": list(principal.bots),
        **parameters,
    }
    try:
        content = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (ValueError, TypeError, RecursionError) as error:
        raise HTTPException(400, "Invalid personality request") from error
    if len(content.encode()) > 512 * 1024:
        raise HTTPException(413, "Personality request is too large")
    payload["signature"] = hmac.new(
        secret.encode(), content.encode(), sha256
    ).hexdigest()
    try:
        reply = await client.nats_request(subject, payload, timeout=4)
    except Exception as error:
        raise HTTPException(503, "Personality service unavailable") from error
    if reply.get("service") != service or reply.get("command") != command:
        raise HTTPException(503, "Unexpected personality reply")
    data = reply.get("data")
    if reply.get("success") is True and isinstance(data, dict):
        return data
    statuses = {
        "invalid_request": 400,
        "forbidden": 403,
        "not_found": 404,
        "conflict": 409,
        "reset_required": 409,
    }
    code = reply.get("code")
    if code not in statuses:
        raise HTTPException(503, "Personality service unavailable")
    raise HTTPException(
        statuses[code],
        {
            "code": code,
            "message": reply.get("error", "Personality request failed"),
            "current_revision": reply.get("current_revision"),
        },
    )


@router.get("/bots")
async def bots(
    request: Request,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    result = await _call(request, client, principal, "bot.list")
    config: Config = request.app.state.config
    return {
        "bots": [
            {
                **bot,
                "memory_available": "memory_read" in principal.scopes
                and bot["id"] in config.personality_memory_subjects,
                "settings_available": bot["id"] in config.personality_llm_subjects,
            }
            for bot in result["bots"]
            if bot["id"] in principal.bots
        ],
        "can_edit": "edit" in principal.scopes,
        "can_view_evidence": "evidence" in principal.scopes,
        "can_view_settings": any(
            scope in principal.scopes for scope in ("edit", "evidence")
        )
        and bool(config.personality_llm_subjects),
        "can_edit_settings": "edit" in principal.scopes
        and bool(config.personality_llm_subjects),
        "relationship_history": result.get("relationship_history") is True
        and "evidence" in principal.scopes,
        "can_edit_memory": "memory_edit" in principal.scopes,
        "erasure_receipts": result.get("erasure_receipts") is True
        and "erasure" in principal.scopes,
    }


@router.get("/bots/{bot}/state")
async def state(
    request: Request,
    bot: str,
    room_id: str,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request, client, principal, "state.get", bot=bot, room_id=room_id
    )


async def _llm_call(
    request: Request,
    client: KrytenClient,
    principal: PersonalityPrincipal,
    bot: str,
    room: str,
    command: str,
    *,
    scopes: tuple[str, ...],
    unavailable_message: str,
    **parameters: Any,
) -> dict[str, Any]:
    if bot not in principal.bots:
        raise HTTPException(404, "Bot is unavailable")
    if not any(scope in principal.scopes for scope in scopes):
        raise HTTPException(403, "This credential lacks access to that operation")
    config: Config = request.app.state.config
    subject = config.personality_llm_subjects.get(bot)
    if not subject:
        raise HTTPException(404, unavailable_message)
    payload = {
        "service": "llm",
        "command": command,
        "bot_id": bot,
        "room_id": room,
        **parameters,
    }
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    except (TypeError, ValueError, RecursionError) as error:
        raise HTTPException(400, "Invalid LLM operator request") from error
    if len(encoded) > 512 * 1024:
        raise HTTPException(413, "LLM settings request is too large")
    try:
        reply = await client.nats_request(
            subject,
            payload,
            timeout=4,
        )
    except Exception as error:
        raise HTTPException(503, "LLM operator service unavailable") from error
    if reply.get("service") != "llm" or reply.get("command") != command:
        raise HTTPException(503, "Unexpected LLM reply")
    if reply.get("success") is not True or not isinstance(reply.get("data"), dict):
        code = reply.get("code")
        message = reply.get("error", unavailable_message)
        if code == "conflict":
            raise HTTPException(409, message)
        if code == "invalid_request":
            raise HTTPException(400, message)
        if command in {"context.recent", "context.get"}:
            raise HTTPException(
                404, "Prompt unavailable in the current service session"
            )
        raise HTTPException(503, message)
    return dict(reply["data"])


async def _prompt_call(
    request: Request,
    client: KrytenClient,
    principal: PersonalityPrincipal,
    bot: str,
    room: str,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    command = "context.get" if correlation_id is not None else "context.recent"
    parameters: dict[str, Any] = {"limit": 25}
    if correlation_id is not None:
        parameters["correlation_id"] = correlation_id
    return await _llm_call(
        request,
        client,
        principal,
        bot,
        room,
        command,
        scopes=("evidence",),
        unavailable_message="Prompt inspection is unavailable for this bot",
        **parameters,
    )


async def _settings_call(
    request: Request,
    client: KrytenClient,
    principal: PersonalityPrincipal,
    bot: str,
    room: str,
    command: str,
    **parameters: Any,
) -> dict[str, Any]:
    editable = command not in {"settings.get"}
    return await _llm_call(
        request,
        client,
        principal,
        bot,
        room,
        command,
        scopes=("edit",) if editable else ("edit", "evidence"),
        unavailable_message="LLM settings are unavailable for this bot",
        **parameters,
    )


@router.get("/bots/{bot}/prompts")
async def recent_prompts(
    request: Request,
    bot: str,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _prompt_call(request, client, principal, bot, room_id)


@router.get("/bots/{bot}/prompts/{correlation_id}")
async def response_prompt(
    request: Request,
    bot: str,
    correlation_id: str,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    if not 1 <= len(correlation_id) <= 128:
        raise HTTPException(400, "Invalid correlation ID")
    return await _prompt_call(request, client, principal, bot, room_id, correlation_id)


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    updates: dict[str, Any] = Field(min_length=1)


@router.get("/bots/{bot}/settings")
async def settings(
    request: Request,
    bot: str,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _settings_call(
        request, client, principal, bot, room_id, "settings.get"
    )


@router.post("/bots/{bot}/settings/preview")
async def preview_settings(
    request: Request,
    bot: str,
    body: SettingsUpdate,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _settings_call(
        request,
        client,
        principal,
        bot,
        room_id,
        "settings.preview",
        **body.model_dump(),
    )


@router.post("/bots/{bot}/settings")
async def update_settings(
    request: Request,
    bot: str,
    body: SettingsUpdate,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _settings_call(
        request,
        client,
        principal,
        bot,
        room_id,
        "settings.update",
        **body.model_dump(),
    )


@router.post("/bots/{bot}/settings/source/preview")
async def preview_source_settings(
    request: Request,
    bot: str,
    body: SettingsUpdate,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _settings_call(
        request,
        client,
        principal,
        bot,
        room_id,
        "settings.source.preview",
        **body.model_dump(),
    )


@router.post("/bots/{bot}/settings/source")
async def save_source_settings(
    request: Request,
    bot: str,
    body: SettingsUpdate,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _settings_call(
        request,
        client,
        principal,
        bot,
        room_id,
        "settings.source.save",
        **body.model_dump(),
    )


@router.post("/bots/{bot}/settings/reload")
async def reload_settings(
    request: Request,
    bot: str,
    room_id: str = Query(min_length=1, max_length=128),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _settings_call(
        request, client, principal, bot, room_id, "system.reload"
    )


@router.get("/bots/{bot}/replies/{attempt_id}")
async def reply_evidence(
    request: Request,
    bot: str,
    attempt_id: str,
    room_id: str,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "reply.get",
        bot=bot,
        room_id=room_id,
        attempt_id=attempt_id,
    )


@router.get("/bots/{bot}/history")
async def history(
    request: Request,
    bot: str,
    room_id: str,
    after: str | None = None,
    before: str | None = None,
    limit: int = Query(40, ge=1, le=100),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "history.list",
        bot=bot,
        room_id=room_id,
        after=after,
        before=before,
        limit=limit,
    )


@router.get("/bots/{bot}/relationships")
async def relationship_people(
    request: Request,
    bot: str,
    room_id: str,
    after: str | None = Query(None, max_length=256),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "relationship.people",
        bot=bot,
        room_id=room_id,
        after=after,
    )


@router.get("/bots/{bot}/relationships/history")
async def relationship_history(
    request: Request,
    bot: str,
    room_id: str,
    user_id: str = Query(min_length=1, max_length=256),
    before: str | None = Query(None, max_length=19),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "relationship.history",
        bot=bot,
        room_id=room_id,
        user_id=user_id,
        before=before,
    )


class MemoryMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")
    expected_revision: int = Field(strict=True, ge=0, le=2**31 - 2)


class MemoryCorrection(MemoryMutation):
    content: str = Field(min_length=1, max_length=5000)
    reason: str = Field(min_length=1, max_length=1000)


class MemoryRetention(MemoryMutation):
    kind: Literal["fact", "episode"]
    days: int = Field(strict=True, ge=1, le=3650)


class ErasureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")
    user_id: str = Field(min_length=1, max_length=256)


@router.get("/bots/{bot}/memory")
async def memory_list(
    request: Request,
    bot: str,
    room_id: str,
    kind: Literal["fact", "episode"] | None = None,
    before: str | None = Query(None, max_length=19),
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "memory.list",
        bot=bot,
        room_id=room_id,
        kind=kind,
        before=before,
    )


@router.get("/bots/{bot}/memory/retention")
async def memory_retention(
    request: Request,
    bot: str,
    room_id: str,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request, client, principal, "memory.retention", bot=bot, room_id=room_id
    )


@router.post("/bots/{bot}/memory/retention")
async def memory_update_retention(
    request: Request,
    bot: str,
    room_id: str,
    body: MemoryRetention,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "memory.retention.update",
        bot=bot,
        room_id=room_id,
        **body.model_dump(),
    )


@router.get("/bots/{bot}/memory/{record_id}")
async def memory_detail(
    request: Request,
    bot: str,
    room_id: str,
    record_id: str,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "memory.get",
        bot=bot,
        room_id=room_id,
        record_id=record_id,
    )


@router.post("/bots/{bot}/memory/{record_id}/correct")
async def memory_correct(
    request: Request,
    bot: str,
    room_id: str,
    record_id: str,
    body: MemoryCorrection,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "memory.correct",
        bot=bot,
        room_id=room_id,
        record_id=record_id,
        **body.model_dump(),
    )


@router.post("/bots/{bot}/memory/{record_id}/expire")
async def memory_expire(
    request: Request,
    bot: str,
    room_id: str,
    record_id: str,
    body: MemoryMutation,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "memory.expire",
        bot=bot,
        room_id=room_id,
        record_id=record_id,
        **body.model_dump(),
    )


@router.get("/bots/{bot}/erasure")
async def erasure_list(
    request: Request,
    bot: str,
    room_id: str,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request, client, principal, "erasure.list", bot=bot, room_id=room_id
    )


@router.post("/bots/{bot}/erasure")
async def erasure_request(
    request: Request,
    bot: str,
    room_id: str,
    body: ErasureRequest,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "erasure.request",
        bot=bot,
        room_id=room_id,
        **body.model_dump(),
    )


@router.get("/bots/{bot}/history/{sequence}")
async def transition(
    request: Request,
    bot: str,
    room_id: str,
    sequence: str,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request,
        client,
        principal,
        "history.get",
        bot=bot,
        room_id=room_id,
        sequence=sequence,
    )


@router.get("/bots/{bot}/profile")
async def profile(
    request: Request,
    bot: str,
    revision: str | None = None,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request, client, principal, "profile.get", bot=bot, revision=revision
    )


@router.post("/bots/{bot}/profile/preview")
async def preview(
    request: Request,
    bot: str,
    body: ProbeRequest,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request, client, principal, "profile.preview", bot=bot, **body.model_dump()
    )


@router.post("/bots/{bot}/profile/activate")
async def activate(
    request: Request,
    bot: str,
    body: ActivationRequest,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
) -> dict[str, Any]:
    return await _call(
        request, client, principal, "profile.activate", bot=bot, **body.model_dump()
    )


@router.get("/bots/{bot}/events")
async def events(
    request: Request,
    bot: str,
    room_id: str,
    after: str,
    active_revision: str,
    client: KrytenClient = Depends(get_client),
    principal: PersonalityPrincipal = Depends(_operator),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> StreamingResponse:
    async def page(current: PersonalityPrincipal, cursor: str) -> dict[str, Any]:
        return await _call(
            request,
            client,
            current,
            "history.list",
            bot=bot,
            room_id=room_id,
            after=cursor,
            limit=1,
        )

    initial = await page(principal, after)

    async def stream() -> AsyncIterator[str]:
        wake = asyncio.Event()
        selected = initial
        subscription = None

        async def on_change(_message: Any) -> None:
            wake.set()

        try:
            config: Config = request.app.state.config
            subject = config.personality_notification_subjects.get(bot)
            if subject:
                try:
                    subscription = await client.subscribe(subject, on_change)
                except KrytenError:
                    pass
            cursor = after
            for _ in range(10):
                if await request.is_disconnected():
                    return
                try:
                    current = await _operator_for_token(
                        request,
                        client,
                        credentials.credentials if credentials else "",
                    )
                except HTTPException as error:
                    detail = error.detail
                    code = detail.get("code") if isinstance(detail, dict) else None
                    if code == "user_offline":
                        yield "event: offline\ndata: {}\n\n"
                    elif code == "rank_unavailable":
                        yield "event: unavailable\ndata: {}\n\n"
                    else:
                        yield "event: revoked\ndata: {}\n\n"
                    return
                if bot not in current.bots:
                    yield "event: revoked\ndata: {}\n\n"
                    return
                if (
                    selected["entries"]
                    or selected.get("active_revision") != active_revision
                ):
                    yield "event: changed\ndata: {}\n\n"
                    return
                cursor = selected["cursor"]
                yield ": keepalive\n\n"
                try:
                    await asyncio.wait_for(wake.wait(), timeout=2)
                except TimeoutError:
                    pass
                wake.clear()
                try:
                    current = await _operator_for_token(
                        request,
                        client,
                        credentials.credentials if credentials else "",
                    )
                except HTTPException as error:
                    detail = error.detail
                    code = detail.get("code") if isinstance(detail, dict) else None
                    if code == "user_offline":
                        yield "event: offline\ndata: {}\n\n"
                    elif code == "rank_unavailable":
                        yield "event: unavailable\ndata: {}\n\n"
                    else:
                        yield "event: revoked\ndata: {}\n\n"
                    return
                if bot not in current.bots:
                    yield "event: revoked\ndata: {}\n\n"
                    return
                try:
                    selected = await page(current, cursor)
                except HTTPException as error:
                    if error.status_code == 409:
                        yield "event: reset\ndata: {}\n\n"
                    return
        finally:
            if subscription is not None:
                await client.unsubscribe(subscription)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
