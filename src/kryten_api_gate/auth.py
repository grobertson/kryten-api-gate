"""Authentication dependencies for static and Console Gateway principals."""

import hmac
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from kryten import KrytenClient

from .config import Config
from .console_auth import (
    ConsoleAuthError,
    ConsoleAuthService,
    InvalidConsoleToken,
    console_auth_error_response,
)
from .deps import get_client
from .principals import ApiPrincipal, ConsolePrincipal, StaticApiKeyPrincipal
from .schemas.console import console_bearer_allowed_for_protected_route

_bearer_scheme = HTTPBearer(auto_error=False)


def _static_token_matches(config: Config, token: str) -> bool:
    return any(hmac.compare_digest(token, configured) for configured in config.api_keys)


def _route_has_lifecycle_capability(request: Request) -> bool:
    route = request.scope.get("route")
    if route is None:
        return False
    capabilities: Any = getattr(route, "openapi_extra", None)
    if isinstance(capabilities, dict):
        values = capabilities.get("x-kryten-capabilities", ())
        if isinstance(values, (list, tuple, set)) and "lifecycle" in values:
            return True
    tags = getattr(route, "tags", ())
    if "lifecycle" in tags:
        return True
    return bool(
        getattr(
            getattr(route, "endpoint", None),
            "__kryten_lifecycle_capability__",
            False,
        )
    )


async def verify_console_bearer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    client: KrytenClient,
    *,
    recheck_rank: bool = True,
) -> ConsolePrincipal:
    """Resolve only a Console bearer; static and unknown tokens are rejected."""

    service: ConsoleAuthService | None = getattr(
        request.app.state, "console_auth", None
    )
    if credentials is None or service is None:
        raise InvalidConsoleToken("Console authentication is unavailable")
    try:
        return await service.authenticate(
            request,
            client,
            credentials.credentials,
            recheck_rank=recheck_rank,
        )
    except ConsoleAuthError as exc:
        raise console_auth_error_response(exc) from exc


async def verify_api_key(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> ApiPrincipal:
    """Return a typed static API-key or live-checked Console principal."""

    config: Config = request.app.state.config
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authorization header",
            headers={
                "WWW-Authenticate": "Bearer",
                "Cache-Control": "no-store",
            },
        )

    if _static_token_matches(config, credentials.credentials):
        return StaticApiKeyPrincipal()

    if getattr(request.app.state, "console_auth", None) is not None:
        console_allowed = console_bearer_allowed_for_protected_route(
            request.url.path,
            lifecycle_capability=_route_has_lifecycle_capability(request),
        )
        try:
            client = await get_client(request)
            principal = await verify_console_bearer(
                request,
                credentials,
                client,
                recheck_rank=console_allowed,
            )
        except InvalidConsoleToken:
            principal = None
        if principal is not None:
            if not console_allowed:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Console sessions cannot access this route",
                    headers={"Cache-Control": "no-store"},
                )
            return principal

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid API key",
        headers={"WWW-Authenticate": "Bearer"},
    )
