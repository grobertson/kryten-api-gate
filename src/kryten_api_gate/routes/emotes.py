"""Emotes routes — update, remove, bulk import/export emotes."""

from fastapi import APIRouter, Depends
from kryten import KrytenClient
from pydantic import BaseModel

from ..auth import verify_api_key
from ..config import Config
from ..deps import get_client, get_config

router = APIRouter(dependencies=[Depends(verify_api_key)])


class UpdateEmoteRequest(BaseModel):
    image: str


class EmoteImportItem(BaseModel):
    name: str
    image: str


class BulkImportRequest(BaseModel):
    emotes: list[EmoteImportItem]


@router.get("/")
async def export_emotes(
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    emotes = await client.export_emotes(config.channel, domain=config.domain)
    return {"emotes": emotes}


@router.post("/import")
async def import_emotes(
    body: BulkImportRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    emote_dicts = [{"name": e.name, "image": e.image} for e in body.emotes]
    message_ids = await client.import_emotes(
        config.channel, emote_dicts, domain=config.domain
    )
    return {"message_ids": message_ids, "count": len(message_ids)}


@router.post("/replace")
async def replace_emotes(
    body: BulkImportRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    """Replace the entire emote list in one request (safe for bulk restore).

    Unlike ``/import`` (one ``updateEmote`` socket event per item, no
    throttling), this sends the whole list as a single ``setEmotes`` command.
    """
    emote_dicts = [{"name": e.name, "image": e.image} for e in body.emotes]
    message_id = await client.set_emotes(
        config.channel, emote_dicts, domain=config.domain
    )
    return {"message_id": message_id, "count": len(emote_dicts)}


@router.put("/{name}")
async def update_emote(
    name: str,
    body: UpdateEmoteRequest,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    msg_id = await client.update_emote(
        config.channel, name, body.image, domain=config.domain
    )
    return {"message_id": msg_id}


@router.delete("/{name}")
async def remove_emote(
    name: str,
    client: KrytenClient = Depends(get_client),
    config: Config = Depends(get_config),
) -> dict:
    msg_id = await client.remove_emote(config.channel, name, domain=config.domain)
    return {"message_id": msg_id}
