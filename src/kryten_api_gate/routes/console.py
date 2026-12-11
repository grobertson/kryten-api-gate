"""Version-1 Console discovery, OTP, and session routes."""

from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from kryten import KrytenClient

from .. import __version__
from ..auth import verify_console_bearer
from ..config import Config
from ..console_auth import (
    ConsoleAuthError,
    ConsoleAuthService,
    ConsoleRateLimited,
    InvalidConsoleToken,
    console_auth_error_response,
    console_rate_limit_response,
)
from ..deps import get_client, get_config
from ..schemas.console import (
    CONSOLE_PROTOCOL_VERSION,
    CONSOLE_RESPONSE_CACHE_CONTROL,
    ConsoleCapabilitiesResponse,
    ConsoleOtpChallengeResponse,
    ConsoleOtpRequest,
    ConsoleOtpVerifyRequest,
    ConsoleRank,
    ConsoleSessionResponse,
    ConsoleVerifyResponse,
)

router = APIRouter()
_bearer = HTTPBearer(auto_error=False)


def _service(request: Request) -> ConsoleAuthService:
    service: ConsoleAuthService | None = getattr(
        request.app.state, "console_auth", None
    )
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Console authentication is disabled",
            headers={"Cache-Control": CONSOLE_RESPONSE_CACHE_CONTROL},
        )
    return service


def _invalid_console_credential() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid Console credential",
        headers={
            "WWW-Authenticate": "Bearer",
            "Cache-Control": CONSOLE_RESPONSE_CACHE_CONTROL,
        },
    )


@router.get(
    "/capabilities",
    response_model=ConsoleCapabilitiesResponse,
)
async def capabilities(
    response: Response,
    config: Config = Depends(get_config),
) -> ConsoleCapabilitiesResponse:
    """Return opt-in public identity metadata for Console discovery."""

    discovery = config.console_discovery
    if not discovery.enabled or not discovery.endpoint_id or not discovery.public_url:
        raise HTTPException(status_code=404, detail="Console discovery is disabled")

    response.headers["Cache-Control"] = CONSOLE_RESPONSE_CACHE_CONTROL
    return ConsoleCapabilitiesResponse(
        protocol_version=CONSOLE_PROTOCOL_VERSION,
        endpoint_id=discovery.endpoint_id,
        public_url=discovery.public_url,
        service="kryten-api-gate",
        version=__version__,
        domain=config.domain,
        channel=config.channel,
        auth="cytube-otp",
        authorization="console-api-minus-lifecycle",
        capabilities=discovery.capabilities,
    )


@router.post(
    "/otp/request",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ConsoleOtpChallengeResponse,
)
async def request_otp(
    request: Request,
    body: ConsoleOtpRequest,
    client: KrytenClient = Depends(get_client),
) -> ConsoleOtpChallengeResponse:
    """Request an OTP without revealing presence, rank, or PM dispatch state."""

    try:
        challenge_id = await _service(request).request_code(
            request, client, body.username
        )
    except ConsoleAuthError as exc:
        raise console_auth_error_response(exc) from exc
    except ConsoleRateLimited as exc:
        raise console_rate_limit_response(exc) from exc
    return ConsoleOtpChallengeResponse(
        challenge_id=challenge_id,
        expires_in=300,
    )


@router.post("/otp/verify", response_model=ConsoleVerifyResponse)
async def verify_otp(
    request: Request,
    body: ConsoleOtpVerifyRequest,
    client: KrytenClient = Depends(get_client),
) -> ConsoleVerifyResponse:
    """Consume a proved challenge and create an endpoint-bound session."""

    try:
        token, principal = await _service(request).verify_code(
            request,
            client,
            body.challenge_id,
            body.code,
        )
    except ConsoleAuthError as exc:
        raise console_auth_error_response(exc) from exc
    except ConsoleRateLimited as exc:
        raise console_rate_limit_response(exc) from exc
    if principal.rank not in (3, 4, 5):
        raise AssertionError("Console session principal must be rank eligible")
    return ConsoleVerifyResponse(
        token=token,
        username=principal.username,
        rank=cast(ConsoleRank, principal.rank),
        expires_at=principal.expires_at,
    )


@router.get("/session", response_model=ConsoleSessionResponse)
async def session(
    request: Request,
    client: KrytenClient = Depends(get_client),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> ConsoleSessionResponse:
    """Return current session status after the bounded live-rank check."""

    _service(request)
    try:
        principal = await verify_console_bearer(
            request, credentials, client, recheck_rank=True
        )
    except InvalidConsoleToken as exc:
        raise _invalid_console_credential() from exc
    if principal.rank not in (3, 4, 5):
        raise AssertionError("Console session principal must be rank eligible")
    return ConsoleSessionResponse(
        username=principal.username,
        rank=cast(ConsoleRank, principal.rank),
        expires_at=principal.expires_at,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    client: KrytenClient = Depends(get_client),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Response:
    """Revoke the active process-local Console session."""

    service = _service(request)
    if credentials is None:
        raise _invalid_console_credential()
    try:
        await service.logout(request, client, credentials.credentials)
    except ConsoleAuthError as exc:
        raise console_auth_error_response(exc) from exc
    except InvalidConsoleToken as exc:
        raise _invalid_console_credential() from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
