"""Typed authorization principals returned by Gateway dependencies."""

from dataclasses import dataclass
from typing import Literal, TypeAlias

from .config import PersonalityScope


@dataclass(frozen=True, slots=True)
class StaticApiKeyPrincipal:
    """A configured machine API key, with its existing broad route access."""

    kind: Literal["api_key"] = "api_key"


@dataclass(frozen=True, slots=True)
class ConsolePrincipal:
    """A live-rank-checked Console session."""

    kind: Literal["console"]
    username: str
    rank: int
    session_id: str
    endpoint_id: str
    domain: str
    channel: str
    expires_at: int
    bots: tuple[str, ...]
    scopes: tuple[PersonalityScope, ...]


ApiPrincipal: TypeAlias = StaticApiKeyPrincipal | ConsolePrincipal
