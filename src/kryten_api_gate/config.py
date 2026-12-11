"""Configuration model for kryten-api-gate."""

import json
import logging
from ipaddress import ip_network
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from .schemas.console import canonical_console_public_url

logger = logging.getLogger(__name__)

PersonalityScope = Literal[
    "read", "edit", "evidence", "memory_read", "memory_edit", "erasure"
]


def _default_personality_scopes() -> list[PersonalityScope]:
    return ["read"]


# Config search paths in priority order
CONFIG_SEARCH_PATHS = [
    Path("./config.json"),
    Path("/etc/kryten/api-gate/config.json"),
    Path("/opt/kryten/api-gate/config.json"),
]


class PersonalityPrincipal(BaseModel):
    token_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    bots: list[str] = Field(min_length=1)
    scopes: list[PersonalityScope] = Field(default_factory=_default_personality_scopes)


class ConsoleDiscoveryConfig(BaseModel):
    """Public metadata for the optional Console capabilities endpoint."""

    enabled: bool = False
    endpoint_id: str | None = None
    public_url: str | None = None
    capabilities: list[str] = Field(default_factory=list)

    @field_validator("public_url")
    @classmethod
    def validate_public_url(cls, value: str | None) -> str | None:
        if value is not None:
            return canonical_console_public_url(value)
        return None

    @field_validator("endpoint_id")
    @classmethod
    def validate_endpoint_id(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or value != value.strip()):
            raise ValueError(
                "endpoint_id must be non-empty without surrounding whitespace"
            )
        return value

    @field_validator("capabilities")
    @classmethod
    def validate_capabilities(cls, value: list[str]) -> list[str]:
        if any(not item or item != item.strip() for item in value):
            raise ValueError("capabilities must contain non-empty strings")
        if len(set(value)) != len(value):
            raise ValueError("capabilities must not contain duplicates")
        return value

    @model_validator(mode="after")
    def require_public_identity_when_enabled(self) -> "ConsoleDiscoveryConfig":
        if self.enabled and (not self.endpoint_id or not self.public_url):
            raise ValueError(
                "enabled Console discovery requires endpoint_id and public_url"
            )
        return self


class ConsoleAuthConfig(BaseModel):
    """Validated controls for the optional process-local Console login."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    signing_secret_env: str = Field(
        default="KRYTEN_CONSOLE_SIGNING_SECRET",
        pattern=r"^[A-Z_][A-Z0-9_]*$",
    )
    trusted_proxies: list[str] = Field(default_factory=list)
    bots: list[str] = Field(default_factory=list)
    scopes: list[PersonalityScope] = Field(default_factory=list)
    max_challenges: int = Field(default=2048, ge=16, le=100_000)
    max_sessions: int = Field(default=4096, ge=16, le=100_000)
    max_rate_limit_keys: int = Field(default=16_384, ge=64, le=1_000_000)
    max_code_attempts: int = Field(default=5, ge=1, le=20)
    rate_limit_window_seconds: int = Field(default=300, ge=1, le=3600)
    otp_request_user_limit: int = Field(default=3, ge=1, le=1000)
    otp_request_ip_limit: int = Field(default=12, ge=1, le=10_000)
    otp_request_global_limit: int = Field(default=120, ge=1, le=100_000)
    otp_verify_user_limit: int = Field(default=10, ge=1, le=10_000)
    otp_verify_ip_limit: int = Field(default=30, ge=1, le=10_000)
    otp_verify_global_limit: int = Field(default=1000, ge=1, le=100_000)
    rank_cache_seconds: float = Field(default=15.0, ge=0, le=30)
    preproof_response_floor_seconds: float = Field(default=4.0, ge=4, le=10)

    @field_validator("trusted_proxies")
    @classmethod
    def validate_trusted_proxies(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            if not value or value != value.strip():
                raise ValueError(
                    "trusted_proxies must contain canonical IP addresses or CIDRs"
                )
            if value == "*":
                raise ValueError("trusted_proxies must never contain '*'")
            try:
                network = ip_network(value, strict=False)
            except ValueError as exc:
                raise ValueError(
                    "trusted_proxies must contain IP addresses or CIDRs"
                ) from exc
            if network.prefixlen == 0:
                raise ValueError("trusted_proxies must not trust an entire IP family")
            normalized.append(str(network))
        if len(set(normalized)) != len(normalized):
            raise ValueError("trusted_proxies must not contain duplicates")
        return normalized

    @field_validator("bots")
    @classmethod
    def validate_bots(cls, values: list[str]) -> list[str]:
        if any(
            not value or value != value.strip() or len(value) > 200 for value in values
        ):
            raise ValueError(
                "Console bots must be non-blank trimmed strings of at most 200 characters"
            )
        if len(set(values)) != len(values):
            raise ValueError("Console bots must not contain duplicates")
        return values

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, values: list[PersonalityScope]) -> list[PersonalityScope]:
        if len(set(values)) != len(values):
            raise ValueError("Console scopes must not contain duplicates")
        return values


class CheckoutConfig(BaseModel):
    enabled: bool = False
    bot: str = "FaxHeadroom"
    token_env: str = "KRYTEN_CHECKOUT_GATEWAY_TOKEN"
    signing_secret_env: str = "KRYTEN_CHECKOUT_SIGNING_SECRET"


class Config(BaseModel):
    checkout: CheckoutConfig = Field(default_factory=CheckoutConfig)

    """API gate configuration."""

    nats_url: str = Field(default="nats://localhost:4222")
    channel: str = Field(description="CyTube channel name")
    domain: str = Field(default="cytu.be")
    http_host: str = Field(default="127.0.0.1")
    http_port: int = Field(default=28288)
    api_keys: list[str] = Field(description="Authorized bearer tokens")
    personality_principals: list[PersonalityPrincipal] = Field(default_factory=list)
    personality_command_subject: str | None = None
    personality_command_secret_env: str = "KRYTEN_PERSONALITY_COMMAND_SECRET"
    personality_notification_subjects: dict[str, str] = Field(default_factory=dict)
    personality_memory_subjects: dict[str, str] = Field(default_factory=dict)
    personality_llm_subjects: dict[str, str] = Field(default_factory=dict)
    personality_memory_secret_env: str = "KRYTEN_MEMORY_COMMAND_SECRET"
    console_discovery: ConsoleDiscoveryConfig = Field(
        default_factory=ConsoleDiscoveryConfig
    )
    console_auth: ConsoleAuthConfig = Field(default_factory=ConsoleAuthConfig)
    kv_read_only: bool = Field(default=False)
    service_name: str = Field(default="api-gate")
    log_level: str = Field(default="INFO")
    disabled_routes: list[str] = Field(
        default_factory=list,
        description=(
            "List of route operation IDs to disable "
            "(e.g. 'playback_pause', 'playback_seek')"
        ),
    )
    allowed_origins: list[str] = Field(
        default_factory=list,
        description=(
            "Origins permitted to make cross-origin requests "
            "(e.g. 'https://www.dropsugar.co'). Empty list disables CORS."
        ),
    )

    @model_validator(mode="after")
    def validate_console_auth(self) -> "Config":
        if not self.console_auth.enabled:
            return self
        if not self.console_discovery.enabled:
            raise ValueError(
                "enabled Console auth requires enabled console_discovery metadata"
            )
        if self.console_auth.signing_secret_env in {
            self.personality_command_secret_env,
            self.personality_memory_secret_env,
        }:
            raise ValueError(
                "Console signing secret must be independent of personality secrets"
            )
        return self


def load_config(config_path: str | None = None) -> Config:
    """Load configuration from JSON file.

    Search order:
    1. Explicit path (if provided)
    2. ./config.json (cwd)
    3. /etc/kryten/api-gate/config.json
    4. /opt/kryten/api-gate/config.json
    """
    if config_path:
        path = Path(config_path)
        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")
        logger.info(f"Loading config from: {path}")
        data = json.loads(path.read_text())
        return Config(**data)

    for path in CONFIG_SEARCH_PATHS:
        if path.exists():
            logger.info(f"Loading config from: {path}")
            data = json.loads(path.read_text())
            return Config(**data)

    raise FileNotFoundError(
        f"No config file found. Searched: {[str(p) for p in CONFIG_SEARCH_PATHS]}"
    )
