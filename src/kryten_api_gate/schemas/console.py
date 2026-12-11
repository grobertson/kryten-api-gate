"""Frozen version-1 Console HTTP, live-user, and route-policy contracts."""

from ipaddress import ip_address
from types import MappingProxyType
from typing import Annotated, Final, Literal, Mapping, TypeAlias
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

CONSOLE_PROTOCOL_VERSION: Final = 1
CONSOLE_DNS_SD_SERVICE_TYPE = "_kryten-console._tcp.local."
CONSOLE_DNS_SD_TXT_KEYS = ("v", "id", "url", "domain", "channel", "auth")
CONSOLE_SESSION_TTL_HOURS = 720
CONSOLE_OTP_EXPIRES_IN_SECONDS = 300
CONSOLE_LIFECYCLE_ROUTE_DENYLIST = frozenset(
    {
        "/api/v1/system/reload",
        "/api/v1/system/shutdown",
    }
)
CONSOLE_RATE_LIMIT_STATUS = 429
CONSOLE_RETRY_AFTER_HEADER = "Retry-After"
CONSOLE_RESPONSE_CACHE_CONTROL = "no-store"
LIVE_USER_ROUTE = "/api/v1/state/live-user/{username}"
LIVE_USER_UNAVAILABLE_STATUS = 503

CONSOLE_ROUTE_CONTRACT: Mapping[str, tuple[str, str, int]] = MappingProxyType(
    {
        "capabilities": ("GET", "/api/v1/console/capabilities", 200),
        "otp_request": ("POST", "/api/v1/console/otp/request", 202),
        "otp_verify": ("POST", "/api/v1/console/otp/verify", 200),
        "session": ("GET", "/api/v1/console/session", 200),
        "logout": ("POST", "/api/v1/console/logout", 204),
    }
)
CONSOLE_ROUTE_STATUS_CODES: Mapping[str, int] = MappingProxyType(
    {name: contract[2] for name, contract in CONSOLE_ROUTE_CONTRACT.items()}
)
CONSOLE_PUBLIC_ROUTE_PATHS = frozenset(
    {
        "/api/v1/console/capabilities",
        "/api/v1/console/otp/request",
        "/api/v1/console/otp/verify",
    }
)
CONSOLE_ERROR_STATUS_CODES: Mapping[str, int] = MappingProxyType(
    {
        "invalid_code": 401,
        "session_expired": 401,
        "session_revoked": 401,
        "user_offline": 403,
        "rank_denied": 403,
        "rank_unavailable": 503,
    }
)

ConsoleAuthErrorCode: TypeAlias = Literal[
    "invalid_code",
    "session_expired",
    "session_revoked",
    "user_offline",
    "rank_denied",
    "rank_unavailable",
]
ConsoleRank: TypeAlias = Literal[3, 4, 5]
SixDigitCode: TypeAlias = Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]


class _ConsoleContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def canonical_console_public_url(value: str) -> str:
    """Validate and return a canonical HTTPS Console base URL."""

    parsed = urlsplit(value)
    if (
        not value.startswith("https://")
        or parsed.scheme != "https"
        or not parsed.hostname
    ):
        raise ValueError("public_url must be an absolute HTTPS URL")
    labels = parsed.hostname.split(".")
    if (
        len(parsed.hostname) > 253
        or len(labels) < 2
        or any(
            not label
            or len(label) > 63
            or not label.isascii()
            or not label[0].isalnum()
            or not label[-1].isalnum()
            or any(not (character.isalnum() or character == "-") for character in label)
            for label in labels
        )
    ):
        raise ValueError("public_url must use a canonical DNS hostname")
    try:
        ip_address(parsed.hostname)
    except ValueError:
        pass
    else:
        raise ValueError("public_url must use a DNS hostname, not an IP address")
    expected_netloc = parsed.hostname
    if parsed.port is not None:
        if parsed.port == 443:
            raise ValueError("public_url must omit the default HTTPS port")
        expected_netloc = f"{expected_netloc}:{parsed.port}"
    if parsed.netloc != expected_netloc:
        raise ValueError("public_url hostname and port must be canonical")
    if parsed.username or parsed.password:
        raise ValueError("public_url must not contain user information")
    if parsed.query or parsed.fragment:
        raise ValueError("public_url must not contain a query or fragment")
    if not parsed.path.endswith("/"):
        raise ValueError("public_url must have a trailing slash")
    decoded_path = unquote(parsed.path)
    if "//" in decoded_path or any(
        segment in {".", ".."} for segment in decoded_path.split("/")
    ):
        raise ValueError("public_url must not contain ambiguous path segments")
    return value


class ConsoleCapabilitiesResponse(_ConsoleContractModel):
    protocol_version: Literal[1]
    endpoint_id: str = Field(min_length=1)
    public_url: str
    service: Literal["kryten-api-gate"]
    version: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    auth: Literal["cytube-otp"]
    authorization: Literal["console-api-minus-lifecycle"]
    capabilities: list[str]

    @field_validator("public_url")
    @classmethod
    def validate_public_url(cls, value: str) -> str:
        return canonical_console_public_url(value)


class ConsoleOtpRequest(_ConsoleContractModel):
    username: str = Field(min_length=1, max_length=200)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("username must not contain surrounding whitespace")
        return value


class ConsoleOtpChallengeResponse(_ConsoleContractModel):
    challenge_id: str = Field(min_length=1)
    expires_in: Literal[300]


class ConsoleOtpVerifyRequest(_ConsoleContractModel):
    challenge_id: str = Field(min_length=1, max_length=256)
    code: SixDigitCode


class ConsoleVerifyResponse(_ConsoleContractModel):
    token: str = Field(min_length=1)
    username: str = Field(min_length=1)
    rank: ConsoleRank
    expires_at: int = Field(gt=0)


class ConsoleSessionResponse(_ConsoleContractModel):
    username: str = Field(min_length=1)
    rank: ConsoleRank
    expires_at: int = Field(gt=0)


class ConsoleErrorDetail(_ConsoleContractModel):
    code: ConsoleAuthErrorCode


class ConsoleErrorResponse(_ConsoleContractModel):
    detail: ConsoleErrorDetail


class LiveUserOnlineResponse(_ConsoleContractModel):
    status: Literal["online"]
    username: str = Field(min_length=1)
    rank: int = Field(ge=0)


class LiveUserOfflineResponse(_ConsoleContractModel):
    status: Literal["offline"]


LiveUserResponse: TypeAlias = Annotated[
    LiveUserOnlineResponse | LiveUserOfflineResponse, Field(discriminator="status")
]


def console_bearer_allowed_for_protected_route(
    path: str, *, lifecycle_capability: bool = False
) -> bool:
    """Return whether a Console bearer may use a protected version-1 route."""

    if not path.startswith("/api/v1/"):
        return False
    if path in CONSOLE_PUBLIC_ROUTE_PATHS:
        return False
    if lifecycle_capability or path in CONSOLE_LIFECYCLE_ROUTE_DENYLIST:
        return False
    return True


__all__ = [
    "CONSOLE_ERROR_STATUS_CODES",
    "CONSOLE_DNS_SD_SERVICE_TYPE",
    "CONSOLE_DNS_SD_TXT_KEYS",
    "CONSOLE_LIFECYCLE_ROUTE_DENYLIST",
    "CONSOLE_OTP_EXPIRES_IN_SECONDS",
    "CONSOLE_PROTOCOL_VERSION",
    "CONSOLE_PUBLIC_ROUTE_PATHS",
    "CONSOLE_RATE_LIMIT_STATUS",
    "CONSOLE_RESPONSE_CACHE_CONTROL",
    "CONSOLE_RETRY_AFTER_HEADER",
    "CONSOLE_ROUTE_CONTRACT",
    "CONSOLE_ROUTE_STATUS_CODES",
    "CONSOLE_SESSION_TTL_HOURS",
    "ConsoleCapabilitiesResponse",
    "ConsoleErrorDetail",
    "ConsoleErrorResponse",
    "ConsoleOtpChallengeResponse",
    "ConsoleOtpRequest",
    "ConsoleOtpVerifyRequest",
    "ConsoleRank",
    "ConsoleSessionResponse",
    "ConsoleVerifyResponse",
    "LiveUserOfflineResponse",
    "LiveUserOnlineResponse",
    "LiveUserResponse",
    "LIVE_USER_ROUTE",
    "LIVE_USER_UNAVAILABLE_STATUS",
    "canonical_console_public_url",
    "console_bearer_allowed_for_protected_route",
]
