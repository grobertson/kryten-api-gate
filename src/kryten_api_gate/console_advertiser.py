"""Guarded DNS-SD advertisement for the Kryten Console HTTPS ingress.

The sidecar accepts only public deployment metadata. It probes the frozen
capabilities contract over OS-trusted HTTPS before registering DNS-SD, and
withholds or withdraws the service when that probe fails.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import re
import signal
from collections.abc import Mapping, Sequence
from typing import Protocol
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from zeroconf import InterfaceChoice, IPVersion, ServiceInfo
from zeroconf.asyncio import AsyncZeroconf

from .schemas.console import (
    CONSOLE_DNS_SD_SERVICE_TYPE,
    CONSOLE_DNS_SD_TXT_KEYS,
    CONSOLE_ROUTE_CONTRACT,
    ConsoleCapabilitiesResponse,
    canonical_console_public_url,
)

logger = logging.getLogger("kryten_console_advertiser")

_DNS_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,61}[A-Za-z0-9])?$")
_DEFAULT_PROBE_INTERVAL_SECONDS = 15.0
_DEFAULT_PROBE_TIMEOUT_SECONDS = 5.0
_DEFAULT_FAILURE_THRESHOLD = 3
_DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024


class AdvertiserConfigurationError(ValueError):
    """The operator-supplied public advertisement settings are invalid."""


class CapabilityProbeError(RuntimeError):
    """The advertised ingress did not satisfy the frozen capabilities contract."""


class AdvertiserConfig(BaseModel):
    """Validated public metadata and bounded health-probe settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    public_url: str
    endpoint_id: str = Field(min_length=1, max_length=255)
    domain: str = Field(min_length=1, max_length=200)
    channel: str = Field(min_length=1, max_length=200)
    instance_name: str | None = Field(default=None, max_length=63)
    probe_interval_seconds: float = Field(
        default=_DEFAULT_PROBE_INTERVAL_SECONDS, gt=0, le=300
    )
    probe_timeout_seconds: float = Field(
        default=_DEFAULT_PROBE_TIMEOUT_SECONDS, gt=0, le=60
    )
    failure_threshold: int = Field(default=_DEFAULT_FAILURE_THRESHOLD, ge=1, le=100)
    max_response_bytes: int = Field(
        default=_DEFAULT_MAX_RESPONSE_BYTES, ge=1024, le=1024 * 1024
    )
    interfaces: tuple[str, ...] = ()

    @field_validator("public_url")
    @classmethod
    def validate_public_url(cls, value: str) -> str:
        return canonical_console_public_url(value)

    @field_validator("endpoint_id", "domain", "channel", "instance_name")
    @classmethod
    def validate_non_blank(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError(
                "metadata fields must be non-empty without surrounding whitespace"
            )
        return value

    @field_validator("interfaces")
    @classmethod
    def validate_interfaces(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for interface in value:
            if ipaddress.ip_address(interface).version != 4:
                raise ValueError("mDNS interfaces must be IPv4 addresses")
        return value

    @property
    def dns_sd_instance_name(self) -> str:
        value = self.instance_name or self.endpoint_id
        if (
            len(value.encode("utf-8")) > 63
            or not value.isascii()
            or _DNS_LABEL_PATTERN.fullmatch(value) is None
        ):
            raise AdvertiserConfigurationError(
                "endpoint_id, or the explicit instance_name, must be a DNS-SD label "
                "of at most 63 ASCII characters"
            )
        return value

    @property
    def capabilities_url(self) -> str:
        route = CONSOLE_ROUTE_CONTRACT["capabilities"][1].lstrip("/")
        return urljoin(self.public_url, route)

    @classmethod
    def from_environ(
        cls, environ: Mapping[str, str] | None = None
    ) -> "AdvertiserConfig":
        """Build sidecar settings from an explicit or process environment."""

        source = os.environ if environ is None else environ
        required = (
            "KRYTEN_CONSOLE_PUBLIC_URL",
            "KRYTEN_CONSOLE_ENDPOINT_ID",
            "KRYTEN_CONSOLE_DOMAIN",
            "KRYTEN_CONSOLE_CHANNEL",
        )
        missing = [name for name in required if not source.get(name, "").strip()]
        if missing:
            raise AdvertiserConfigurationError(
                f"missing required advertiser environment variables: {', '.join(missing)}"
            )

        try:
            instance_name = (
                source.get("KRYTEN_CONSOLE_ADVERTISER_INSTANCE", "").strip() or None
            )
            interfaces = tuple(
                item.strip()
                for item in source.get(
                    "KRYTEN_CONSOLE_ADVERTISER_INTERFACES", ""
                ).split(",")
                if item.strip()
            )
            config = cls(
                public_url=source["KRYTEN_CONSOLE_PUBLIC_URL"],
                endpoint_id=source["KRYTEN_CONSOLE_ENDPOINT_ID"],
                domain=source["KRYTEN_CONSOLE_DOMAIN"],
                channel=source["KRYTEN_CONSOLE_CHANNEL"],
                instance_name=instance_name,
                probe_interval_seconds=float(
                    source.get(
                        "KRYTEN_CONSOLE_ADVERTISER_PROBE_INTERVAL_SECONDS",
                        str(_DEFAULT_PROBE_INTERVAL_SECONDS),
                    )
                ),
                probe_timeout_seconds=float(
                    source.get(
                        "KRYTEN_CONSOLE_ADVERTISER_PROBE_TIMEOUT_SECONDS",
                        str(_DEFAULT_PROBE_TIMEOUT_SECONDS),
                    )
                ),
                failure_threshold=int(
                    source.get(
                        "KRYTEN_CONSOLE_ADVERTISER_FAILURE_THRESHOLD",
                        str(_DEFAULT_FAILURE_THRESHOLD),
                    )
                ),
                max_response_bytes=int(
                    source.get(
                        "KRYTEN_CONSOLE_ADVERTISER_MAX_RESPONSE_BYTES",
                        str(_DEFAULT_MAX_RESPONSE_BYTES),
                    )
                ),
                interfaces=interfaces,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise AdvertiserConfigurationError(
                "invalid Console advertiser environment configuration"
            ) from exc

        # Force the lazily evaluated DNS-SD label validation before opening sockets.
        _ = config.dns_sd_instance_name
        return config


class CapabilityProbe(Protocol):
    """Probe abstraction used by the state machine and focused unit tests."""

    async def probe(self) -> ConsoleCapabilitiesResponse:
        """Return a validated capabilities document or raise."""


class AdvertisementPublisher(Protocol):
    """mDNS publication abstraction."""

    async def register(self, capabilities: ConsoleCapabilitiesResponse) -> None:
        """Register the validated service."""

    async def unregister(self) -> None:
        """Withdraw the registered service."""

    async def close(self) -> None:
        """Release publication resources."""


def validate_capabilities_payload(
    payload: object,
    config: AdvertiserConfig,
) -> ConsoleCapabilitiesResponse:
    """Parse the frozen response and bind it to the configured public ingress."""

    try:
        capabilities = ConsoleCapabilitiesResponse.model_validate(payload)
    except ValidationError as exc:
        raise CapabilityProbeError("capabilities response is incompatible") from exc

    expected = {
        "endpoint_id": config.endpoint_id,
        "public_url": config.public_url,
        "domain": config.domain,
        "channel": config.channel,
    }
    for field, value in expected.items():
        if getattr(capabilities, field) != value:
            raise CapabilityProbeError(
                f"capabilities response does not match configured {field}"
            )
    return capabilities


class HttpCapabilitiesProbe:
    """Bounded HTTPS probe with redirects disabled and normal CA validation."""

    def __init__(self, config: AdvertiserConfig, client: httpx.AsyncClient) -> None:
        self._config = config
        self._client = client

    async def probe(self) -> ConsoleCapabilitiesResponse:
        body = bytearray()
        try:
            async with self._client.stream(
                "GET",
                self._config.capabilities_url,
                headers={"Accept": "application/json"},
            ) as response:
                if response.status_code != 200:
                    raise CapabilityProbeError(
                        f"capabilities endpoint returned HTTP {response.status_code}"
                    )
                if response.num_bytes_downloaded > self._config.max_response_bytes:
                    raise CapabilityProbeError("capabilities response is too large")
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > self._config.max_response_bytes:
                        raise CapabilityProbeError("capabilities response is too large")
        except httpx.HTTPError as exc:
            raise CapabilityProbeError("HTTPS capabilities probe failed") from exc

        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CapabilityProbeError("capabilities response is not JSON") from exc
        return validate_capabilities_payload(payload, self._config)


def build_dns_sd_txt(
    capabilities: ConsoleCapabilitiesResponse,
) -> dict[str, str]:
    """Build exactly the frozen safe TXT fields for DNS-SD."""

    metadata = {
        "v": str(capabilities.protocol_version),
        "id": capabilities.endpoint_id,
        "url": capabilities.public_url,
        "domain": capabilities.domain,
        "channel": capabilities.channel,
        "auth": capabilities.auth,
    }
    if tuple(metadata) != CONSOLE_DNS_SD_TXT_KEYS:
        raise AssertionError("DNS-SD TXT key contract drifted")
    for key, value in metadata.items():
        if len(f"{key}={value}".encode("utf-8")) > 255:
            raise CapabilityProbeError(f"DNS-SD TXT value is too large: {key}")
    return metadata


def build_service_info(
    config: AdvertiserConfig,
    capabilities: ConsoleCapabilitiesResponse,
) -> ServiceInfo:
    """Construct an SRV/TXT record for the public HTTPS URL, never a Podman IP."""

    capabilities = validate_capabilities_payload(capabilities.model_dump(), config)
    public = urlsplit(config.public_url)
    port = public.port or 443
    metadata = build_dns_sd_txt(capabilities)
    if public.hostname is None:
        raise AdvertiserConfigurationError("public_url has no hostname")
    return ServiceInfo(
        CONSOLE_DNS_SD_SERVICE_TYPE,
        f"{config.dns_sd_instance_name}.{CONSOLE_DNS_SD_SERVICE_TYPE}",
        addresses=[],
        port=port,
        properties=metadata,
        server=f"{public.hostname}.",
    )


class ZeroconfPublisher:
    """Publish and cleanly withdraw the Console service on host multicast."""

    def __init__(self, config: AdvertiserConfig) -> None:
        self._config = config
        self._zeroconf: AsyncZeroconf | None = None
        self._service: ServiceInfo | None = None

    async def register(self, capabilities: ConsoleCapabilitiesResponse) -> None:
        if self._zeroconf is None:
            interfaces: InterfaceChoice | list[str]
            if self._config.interfaces:
                interfaces = list(self._config.interfaces)
            else:
                interfaces = InterfaceChoice.All
            self._zeroconf = AsyncZeroconf(
                interfaces=interfaces,
                ip_version=IPVersion.V4Only,
            )

        service = build_service_info(self._config, capabilities)
        try:
            await self._zeroconf.async_register_service(service)
        except Exception:
            await self._zeroconf.async_close()
            self._zeroconf = None
            self._service = None
            raise
        self._service = service

    async def unregister(self) -> None:
        if self._zeroconf is None or self._service is None:
            return
        await self._zeroconf.async_unregister_service(self._service)
        self._service = None

    async def close(self) -> None:
        if self._zeroconf is not None:
            await self._zeroconf.async_close()
            self._zeroconf = None
            self._service = None


class AdvertisementController:
    """State machine that gates registration on repeated capability health."""

    def __init__(
        self,
        config: AdvertiserConfig,
        probe: CapabilityProbe,
        publisher: AdvertisementPublisher,
    ) -> None:
        self._config = config
        self._probe = probe
        self._publisher = publisher
        self._registered = False
        self._consecutive_failures = 0

    @property
    def is_registered(self) -> bool:
        return self._registered

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    async def reconcile_once(self) -> None:
        try:
            capabilities = await self._probe.probe()
        except Exception as exc:
            self._consecutive_failures += 1
            logger.warning(
                "Console HTTPS capabilities probe failed (%d/%d): %s",
                self._consecutive_failures,
                self._config.failure_threshold,
                type(exc).__name__,
            )
            if (
                self._registered
                and self._consecutive_failures >= self._config.failure_threshold
            ):
                try:
                    await self._publisher.unregister()
                except Exception as unregister_exc:
                    logger.warning(
                        "Could not send mDNS goodbye: %s",
                        type(unregister_exc).__name__,
                    )
                else:
                    self._registered = False
                    logger.warning("Withdrew Console DNS-SD advertisement")
            return

        self._consecutive_failures = 0
        if self._registered:
            return
        try:
            await self._publisher.register(capabilities)
        except Exception as exc:
            logger.warning(
                "Could not register Console DNS-SD advertisement: %s",
                type(exc).__name__,
            )
            return
        self._registered = True
        logger.info(
            "Registered %s for endpoint %s",
            CONSOLE_DNS_SD_SERVICE_TYPE,
            self._config.endpoint_id,
        )

    async def close(self) -> None:
        try:
            if self._registered:
                await self._publisher.unregister()
                self._registered = False
        finally:
            await self._publisher.close()

    async def run(self, stop_event: asyncio.Event) -> None:
        try:
            while not stop_event.is_set():
                await self.reconcile_once()
                try:
                    await asyncio.wait_for(
                        stop_event.wait(), timeout=self._config.probe_interval_seconds
                    )
                except TimeoutError:
                    pass
        finally:
            await self.close()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Advertise a validated Kryten Console HTTPS ingress over DNS-SD"
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default=os.environ.get("KRYTEN_CONSOLE_ADVERTISER_LOG_LEVEL", "INFO").upper(),
    )
    return parser.parse_args(argv)


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


async def run_advertiser(config: AdvertiserConfig) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop)
        except NotImplementedError:
            signal.signal(sig, lambda _signal_number, _frame: request_stop())

    timeout = httpx.Timeout(config.probe_timeout_seconds)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        verify=True,
    ) as client:
        controller = AdvertisementController(
            config=config,
            probe=HttpCapabilitiesProbe(config, client),
            publisher=ZeroconfPublisher(config),
        )
        await controller.run(stop_event)


def main() -> None:
    args = parse_args()
    setup_logging(args.log_level)
    try:
        config = AdvertiserConfig.from_environ()
    except AdvertiserConfigurationError as exc:
        logger.error("%s", exc)
        raise SystemExit(2) from exc

    logger.info(
        "Starting Console advertiser for endpoint %s; no Gateway or NATS credentials are loaded",
        config.endpoint_id,
    )
    try:
        asyncio.run(run_advertiser(config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
