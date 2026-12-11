"""Compatibility access to the frozen Robot Console command contract.

The Gateway prefers the typed ``KrytenClient`` methods. The fallback remains
inside ``KrytenClient.nats_request`` so deployments can bridge the short gap
between the unreleased client build and the previously locked package without
ever importing ``nats-py`` or relaxing reply validation.
"""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from kryten import KrytenClient
from kryten.subject_builder import build_command_subject

_ROBOT_COMMAND_SUBJECT = build_command_subject("robot")


async def get_console_live_user(
    client: KrytenClient,
    *,
    domain: str,
    channel: str,
    username: str,
    timeout: float = 2.0,
) -> object:
    """Prefer ``get_live_user`` and otherwise issue its exact v1 contract."""

    method = cast(
        Callable[..., Awaitable[object]] | None,
        getattr(client, "get_live_user", None),
    )
    if callable(method):
        return await method(channel, username, domain=domain, timeout=timeout)

    request = {
        "service": "robot",
        "command": "console.live_user",
        "domain": domain,
        "channel": channel,
        "username": username,
    }
    try:
        reply = await client.nats_request(
            _ROBOT_COMMAND_SUBJECT,
            request,
            timeout=timeout,
        )
    except Exception:
        return {"status": "unavailable"}
    return _parse_live_reply(request, reply)


async def send_console_pm_confirmed(
    client: KrytenClient,
    *,
    domain: str,
    channel: str,
    username: str,
    message: str,
    timeout: float = 2.0,
) -> bool:
    """Prefer ``send_pm_confirmed`` and otherwise issue its exact v1 contract."""

    method = cast(
        Callable[..., Awaitable[bool]] | None,
        getattr(client, "send_pm_confirmed", None),
    )
    if callable(method):
        return await method(
            channel,
            username,
            message,
            domain=domain,
            timeout=timeout,
        )

    request = {
        "service": "robot",
        "command": "console.send_pm",
        "domain": domain,
        "channel": channel,
        "username": username,
        "message": message,
    }
    try:
        reply = await client.nats_request(
            _ROBOT_COMMAND_SUBJECT,
            request,
            timeout=timeout,
        )
    except Exception:
        # The request contains the OTP. Never include it in an exception or log.
        return False
    return _confirmed_pm_reply(request, reply)


def _matching_reply(
    request: Mapping[str, Any], reply: object
) -> Mapping[str, Any] | None:
    if not isinstance(reply, Mapping):
        return None
    if (
        reply.get("service") != request["service"]
        or reply.get("command") != request["command"]
        or reply.get("domain") != request["domain"]
        or reply.get("channel") != request["channel"]
        or reply.get("success") is not True
    ):
        return None
    return reply


def _parse_live_reply(
    request: Mapping[str, Any],
    reply: object,
) -> Mapping[str, Any]:
    matching = _matching_reply(request, reply)
    if matching is None or not isinstance(matching.get("data"), Mapping):
        return {"status": "unavailable"}
    data = matching["data"]
    status = data.get("status")
    if status == "offline" and set(data) == {"status"}:
        return {"status": "offline"}
    if status == "unavailable" and set(data) == {"status"}:
        return {"status": "unavailable"}
    if status != "online" or set(data) != {"status", "username", "rank"}:
        return {"status": "unavailable"}
    username = data.get("username")
    rank = data.get("rank")
    if (
        not isinstance(username, str)
        or type(rank) is not int
        or rank < 0
        or username.casefold() != str(request["username"]).casefold()
    ):
        return {"status": "unavailable"}
    return {"status": "online", "username": username, "rank": rank}


def _confirmed_pm_reply(request: Mapping[str, Any], reply: object) -> bool:
    matching = _matching_reply(request, reply)
    if matching is None or not isinstance(matching.get("data"), Mapping):
        return False
    return set(matching["data"]) == {"status"} and matching["data"]["status"] == "sent"
