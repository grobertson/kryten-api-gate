"""Economy proxy routes — forwards to kryten-economy via NATS."""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from kryten import KrytenClient
from pydantic import BaseModel, Field, StrictInt

from ..auth import verify_api_key
from ..config import Config
from ..deps import get_client, get_config

router = APIRouter(dependencies=[Depends(verify_api_key)])
logger = logging.getLogger(__name__)


def _unwrap(result: dict) -> dict:
    """Unwrap NATS economy response envelope, raising HTTP 502 on failure."""
    if not result.get("success"):
        raise HTTPException(
            status_code=502, detail=result.get("error", "economy error")
        )
    return result.get("data", {})


async def _economy_request(
    client: KrytenClient, channel: str, command: str, payload: dict
) -> dict:
    """Wrapper for economy_request with timeout/error handling.

    Converts NATS timeouts and connection errors to HTTP 504 Gateway Timeout
    instead of letting them bubble up as 500 Internal Server Error.
    HTTPException from _unwrap is allowed to pass through unchanged.
    """
    try:
        result = await client.economy_request(channel, command, payload)
        return _unwrap(result)
    except HTTPException:
        # Let economy business logic errors pass through unchanged
        raise
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=504, detail="economy service request timed out"
        ) from exc
    except Exception as exc:
        # Log the actual exception for debugging
        logger.error("Economy NATS request failed: %s: %s", type(exc).__name__, exc)
        raise HTTPException(
            status_code=502, detail=f"economy service unavailable: {type(exc).__name__}"
        ) from exc


# ── Phase 1: Balance display ───────────────────────────────────


@router.get("/balance/{username}")
async def get_balance(
    username: str,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    return await _economy_request(
        client, config.channel, "balance.get", {"username": username}
    )


@router.get("/transactions/{username}")
async def get_transactions(
    username: str,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    return await _economy_request(
        client,
        config.channel,
        "transactions.list",
        {"username": username, "limit": limit, "offset": offset},
    )


# ── Account summary & vanity items ─────────────────────────────


@router.get("/account/{username}")
async def get_account_summary(
    username: str,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    """Full user-facing account snapshot: balance, rank progression, perks, vanity."""
    return await _economy_request(
        client, config.channel, "account.summary", {"username": username}
    )


# ── Race view (web spectator feed) ─────────────────────────────


@router.get("/race")
async def get_race_state(
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    """Live race snapshot for the web race view (read-only, safe to poll).

    Proxies the economy ``race.state`` command. Returns
    ``{"active": bool, "frame": {...}|None}`` — the live race frame while one is
    running, the final result for a short window after it finishes, else inactive.
    """
    return await _economy_request(client, config.channel, "race.state", {})


class VanityGreetingRequest(BaseModel):
    username: str
    value: str


@router.post("/vanity/greeting")
async def set_vanity_greeting(
    body: VanityGreetingRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    """Purchase/update the user's custom greeting."""
    return await _economy_request(
        client, config.channel, "vanity.set_greeting", body.model_dump()
    )


class VanityColorRequest(BaseModel):
    username: str
    value: str


@router.post("/vanity/color")
async def set_vanity_color(
    body: VanityColorRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    """Purchase/update the user's custom chat color (6-digit hex)."""
    return await _economy_request(
        client, config.channel, "vanity.set_color", body.model_dump()
    )


class VanityShoutoutRequest(BaseModel):
    username: str
    value: str


@router.post("/vanity/shoutout")
async def set_vanity_shoutout(
    body: VanityShoutoutRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    """Purchase a shoutout — bot posts the user's message to public chat."""
    return await _economy_request(
        client, config.channel, "vanity.shoutout", body.model_dump()
    )


# ── Phase 2: Queue spending ────────────────────────────────────


class QueuePreviewRequest(BaseModel):
    username: str
    duration_sec: int
    tier: str = "queue"


@router.post("/queue-preview")
async def queue_preview(
    body: QueuePreviewRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    return await _economy_request(
        client, config.channel, "spending.queue_preview", body.model_dump()
    )


class QueueSpendRequest(BaseModel):
    expected_cost_z: StrictInt | None = Field(default=None, ge=0)
    username: str
    duration_sec: int
    tier: str = "queue"
    request_id: str


@router.post("/queue-spend")
async def queue_spend(
    body: QueueSpendRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    return await _economy_request(
        client, config.channel, "spending.queue", body.model_dump()
    )


class QueueRefundRequest(BaseModel):
    username: str
    request_id: str
    reason: str


@router.post("/queue-refund")
async def queue_refund(
    body: QueueRefundRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    return await _economy_request(
        client, config.channel, "spending.queue_refund", body.model_dump()
    )


class QueueSpendStatusRequest(BaseModel):
    username: str
    request_id: str


@router.post("/queue-spend-status")
async def queue_spend_status(
    body: QueueSpendStatusRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    return await _economy_request(
        client, config.channel, "spending.queue_status", body.model_dump()
    )
