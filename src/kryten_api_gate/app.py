"""FastAPI application factory for kryten-api-gate."""

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from . import __version__
from .config import Config
from .console_auth import ConsoleAuthService
from .routes import (
    admin,
    chat,
    checkout,
    console,
    economy,
    emotes,
    filters,
    kv,
    library,
    moderator_service,
    personality,
    playback,
    playlist,
    polls,
    state,
    system,
)


def create_app(config: Config | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="kryten-api-gate",
        version=__version__,
        description="HTTP REST gateway for the Kryten ecosystem",
    )

    if config is not None:
        app.state.config = config
        app.state.console_auth = (
            ConsoleAuthService.from_config(config)
            if config.console_auth.enabled
            else None
        )

    @app.middleware("http")
    async def console_responses_are_not_cached(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/api/v1/console/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    if config and config.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.allowed_origins,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    app.include_router(checkout.router, prefix="/api/v1/checkout", tags=["checkout"])

    # Public routes (no auth)
    app.include_router(system.public_router, prefix="/api/v1/system", tags=["system"])
    app.include_router(console.router, prefix="/api/v1/console", tags=["console"])

    # Protected routes (require API key)
    app.include_router(system.router, prefix="/api/v1/system", tags=["system"])
    app.include_router(chat.router, prefix="/api/v1/chat", tags=["chat"])
    app.include_router(playlist.router, prefix="/api/v1/playlist", tags=["playlist"])
    app.include_router(playback.router, prefix="/api/v1/playback", tags=["playback"])
    app.include_router(
        moderator_service.channels_router,
        prefix="/api/v1/channels",
        tags=["moderator"],
    )
    app.include_router(
        moderator_service.system_router,
        prefix="/api/v1/moderator",
        tags=["moderator"],
    )
    app.include_router(admin.router, prefix="/api/v1/admin", tags=["admin"])
    app.include_router(emotes.router, prefix="/api/v1/emotes", tags=["emotes"])
    app.include_router(filters.router, prefix="/api/v1/filters", tags=["filters"])
    app.include_router(polls.router, prefix="/api/v1/polls", tags=["polls"])
    app.include_router(library.router, prefix="/api/v1/library", tags=["library"])
    app.include_router(kv.router, prefix="/api/v1/kv", tags=["kv"])
    app.include_router(state.router, prefix="/api/v1/state", tags=["state"])
    app.include_router(economy.router, prefix="/api/v1/economy", tags=["economy"])
    app.include_router(
        personality.router, prefix="/api/v1/personality", tags=["personality"]
    )

    return app
