"""State routes — query channel state (users, playlist, now-playing, channels)."""

import logging
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException
from kryten import KrytenClient

from ..auth import verify_api_key
from ..config import Config
from ..console_auth import normalize_live_user
from ..console_transport import get_console_live_user
from ..deps import get_client, get_config, get_playback_cache
from ..playback_cache import PlaybackCache
from ..schemas.console import (
    LiveUserOfflineResponse,
    LiveUserOnlineResponse,
    LiveUserResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(verify_api_key)])


@router.get("/user/{username}")
async def get_user(
    username: str,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict[str, Any]:
    result = await client.get_user(config.channel, username, domain=config.domain)
    if result is None:
        return {"username": username, "rank": 0, "online": False}
    return cast(dict[str, Any], result)


@router.get("/live-user/{username}", response_model=LiveUserResponse)
async def get_live_user(
    username: str,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> LiveUserResponse:
    """Return a fresh scoped Robot roster result, never stale KV state."""

    try:
        payload = await get_console_live_user(
            client,
            domain=config.domain,
            channel=config.channel,
            username=username,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="Live user state is unavailable"
        ) from exc
    live = normalize_live_user(payload, username)
    if live.status == "offline":
        return LiveUserOfflineResponse(status="offline")
    if live.status != "online" or live.username is None or live.rank is None:
        raise HTTPException(status_code=503, detail="Live user state is unavailable")
    return LiveUserOnlineResponse(
        status="online",
        username=live.username,
        rank=live.rank,
    )


@router.get("/channels")
async def get_channels(
    client: KrytenClient = Depends(get_client),
) -> dict[str, Any]:
    channels = await client.get_channels()
    return {"channels": channels}


@router.get("/playlist")
async def get_playlist(
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict[str, Any]:
    try:
        items = await client.get_state_playlist_items(config.channel)
    except Exception as exc:
        logger.warning("state/playlist KV unavailable (kryten-robot down?): %s", exc)
        items = []
    return {"items": items}


@router.get("/now-playing")
async def get_now_playing(
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
    cache: PlaybackCache | None = Depends(get_playback_cache),
) -> dict[str, Any]:
    try:
        media = await client.get_state_current_media(config.channel)
    except Exception as exc:
        logger.warning("state/now-playing KV unavailable (kryten-robot down?): %s", exc)
        media = None
    if not media:
        return {}
    if cache is not None:
        media = cache.overlay(media)
    return cast(dict[str, Any], media)
