"""Separately scoped library/checkout gateway, HTTP to owner NATS only."""

import hmac
import os
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from kryten import KrytenClient
from kryten.checkout import CONTEXT_HEADER, validate_arguments, verify_context
from pydantic import BaseModel, ConfigDict

from ..config import Config
from ..deps import get_client, get_config

router = APIRouter()


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    arguments: dict[str, Any]


@router.post("/{operation}")
async def checkout_command(
    operation: str,
    body: CheckoutRequest,
    response: Response,
    authorization: str = Header(default=""),
    context: str = Header(default="", alias=CONTEXT_HEADER),
    config: Config = Depends(get_config),
    client: KrytenClient = Depends(get_client),
) -> dict[str, Any]:
    cfg = config.checkout
    token = os.environ.get(cfg.token_env, "")
    secret = os.environ.get(cfg.signing_secret_env, "")
    if not cfg.enabled:
        raise HTTPException(404, "Checkout is disabled")
    if len(token) < 32 or len(secret) < 32:
        raise HTTPException(503, "Checkout is unavailable")
    if not hmac.compare_digest(authorization, f"Bearer {token}"):
        raise HTTPException(401, "Checkout authorization required")
    try:
        args = validate_arguments(operation, body.arguments)
        verify_context(
            secret,
            context,
            operation,
            args,
            domain=config.domain,
            channel=config.channel,
            bot=cfg.bot,
        )
    except ValueError as exc:
        raise HTTPException(403, "Invalid checkout context") from exc
    try:
        result = await client.nats_request(
            "kryten.webqueue.command",
            {
                "command": operation,
                "arguments": args,
                "actor_context": context,
            },
            timeout=15,
        )
    except Exception as exc:
        raise HTTPException(503, "Checkout owner is unavailable") from exc
    if (
        result.get("service") != "webqueue"
        or result.get("command") != operation
        or result.get("success") is not True
        or not isinstance(result.get("data"), dict)
    ):
        raise HTTPException(503, "Checkout owner could not process the request")
    response.headers["Cache-Control"] = "no-store"
    return dict(result["data"])
