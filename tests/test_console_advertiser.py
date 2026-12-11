"""Focused contract, config, and mDNS state tests for the Console advertiser."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from kryten_api_gate.app import create_app
from kryten_api_gate.config import Config, ConsoleDiscoveryConfig
from kryten_api_gate.console_advertiser import (
    CONSOLE_DNS_SD_SERVICE_TYPE,
    AdvertisementController,
    AdvertiserConfig,
    AdvertiserConfigurationError,
    CapabilityProbeError,
    HttpCapabilitiesProbe,
    build_dns_sd_txt,
    build_service_info,
    validate_capabilities_payload,
)
from kryten_api_gate.schemas.console import ConsoleCapabilitiesResponse


def capability_payload(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "protocol_version": 1,
        "endpoint_id": "zcoinbank-console",
        "public_url": "https://gateway.example.test/kryten/",
        "service": "kryten-api-gate",
        "version": "0.11.0-test",
        "domain": "cytu.be",
        "channel": "fixture",
        "auth": "cytube-otp",
        "authorization": "console-api-minus-lifecycle",
        "capabilities": ["personality", "state", "chat"],
    }
    value.update(overrides)
    return value


def advertiser_config(**overrides: Any) -> AdvertiserConfig:
    values: dict[str, Any] = {
        "public_url": "https://gateway.example.test/kryten/",
        "endpoint_id": "zcoinbank-console",
        "domain": "cytu.be",
        "channel": "fixture",
        "probe_interval_seconds": 0.01,
        "probe_timeout_seconds": 0.1,
        "failure_threshold": 3,
    }
    values.update(overrides)
    return AdvertiserConfig.model_validate(values)


def environment() -> dict[str, str]:
    return {
        "KRYTEN_CONSOLE_PUBLIC_URL": "https://gateway.example.test/kryten/",
        "KRYTEN_CONSOLE_ENDPOINT_ID": "zcoinbank-console",
        "KRYTEN_CONSOLE_DOMAIN": "cytu.be",
        "KRYTEN_CONSOLE_CHANNEL": "fixture",
    }


def test_advertiser_environment_parser_is_bounded_and_public_only() -> None:
    config = AdvertiserConfig.from_environ(
        {
            **environment(),
            "KRYTEN_CONSOLE_ADVERTISER_INTERFACES": "192.0.2.10, 192.0.2.11",
            "KRYTEN_CONSOLE_ADVERTISER_FAILURE_THRESHOLD": "4",
        }
    )

    assert config.interfaces == ("192.0.2.10", "192.0.2.11")
    assert config.failure_threshold == 4
    assert config.capabilities_url == (
        "https://gateway.example.test/kryten/api/v1/console/capabilities"
    )

    with pytest.raises(AdvertiserConfigurationError):
        AdvertiserConfig.from_environ({})
    with pytest.raises(AdvertiserConfigurationError):
        AdvertiserConfig.from_environ(
            {
                **environment(),
                "KRYTEN_CONSOLE_PUBLIC_URL": "http://gateway.example.test/",
            }
        )
    with pytest.raises(AdvertiserConfigurationError):
        AdvertiserConfig.from_environ(
            {**environment(), "KRYTEN_CONSOLE_ADVERTISER_INTERFACES": "2001:db8::1"}
        )


def test_capabilities_are_strictly_bound_to_the_configured_ingress() -> None:
    config = advertiser_config()
    document = capability_payload()

    assert validate_capabilities_payload(document, config).model_dump() == document

    with pytest.raises(CapabilityProbeError):
        validate_capabilities_payload(
            capability_payload(endpoint_id="other-endpoint"),
            config,
        )
    with pytest.raises(CapabilityProbeError):
        validate_capabilities_payload(
            {**document, "nats_url": "nats://forbidden:4222"},
            config,
        )
    with pytest.raises(CapabilityProbeError):
        validate_capabilities_payload(
            capability_payload(public_url="https://other.example.test/kryten/"),
            config,
        )


def test_dns_sd_record_contains_only_frozen_safe_fields_and_public_srv() -> None:
    config = advertiser_config(public_url="https://gateway.example.test:8443/kryten/")
    capabilities = ConsoleCapabilitiesResponse.model_validate(
        capability_payload(public_url=config.public_url)
    )
    service = build_service_info(config, capabilities)

    assert service.type == CONSOLE_DNS_SD_SERVICE_TYPE
    assert service.name == f"zcoinbank-console.{CONSOLE_DNS_SD_SERVICE_TYPE}"
    assert service.server == "gateway.example.test."
    assert service.port == 8443
    assert service.parsed_addresses() == []
    assert service.decoded_properties == {
        "v": "1",
        "id": "zcoinbank-console",
        "url": "https://gateway.example.test:8443/kryten/",
        "domain": "cytu.be",
        "channel": "fixture",
        "auth": "cytube-otp",
    }
    assert tuple(service.decoded_properties) == (
        "v",
        "id",
        "url",
        "domain",
        "channel",
        "auth",
    )
    assert tuple(build_dns_sd_txt(capabilities)) == (
        "v",
        "id",
        "url",
        "domain",
        "channel",
        "auth",
    )

    with pytest.raises(CapabilityProbeError):
        build_service_info(
            config,
            ConsoleCapabilitiesResponse.model_validate(
                capability_payload(
                    endpoint_id="forged-endpoint",
                    public_url=config.public_url,
                )
            ),
        )


@pytest.mark.asyncio
async def test_http_probe_is_bounded_and_does_not_follow_redirects() -> None:
    config = advertiser_config(max_response_bytes=1024)
    seen_urls: list[str] = []

    async def valid_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, json=capability_payload())

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(valid_handler),
        follow_redirects=False,
        verify=True,
    ) as client:
        result = await HttpCapabilitiesProbe(config, client).probe()

    assert result.endpoint_id == config.endpoint_id
    assert seen_urls == [config.capabilities_url]

    async def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "https://other.example.test/api"},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler),
        follow_redirects=False,
    ) as client:
        with pytest.raises(CapabilityProbeError):
            await HttpCapabilitiesProbe(config, client).probe()

    async def oversized_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (config.max_response_bytes + 1))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(oversized_handler),
        follow_redirects=False,
    ) as client:
        with pytest.raises(CapabilityProbeError):
            await HttpCapabilitiesProbe(config, client).probe()


class FakeProbe:
    def __init__(self, results: Sequence[object]) -> None:
        self.results = list(results)

    async def probe(self) -> ConsoleCapabilitiesResponse:
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, ConsoleCapabilitiesResponse)
        return result


class FakePublisher:
    def __init__(self) -> None:
        self.registered = 0
        self.unregistered = 0
        self.closed = 0

    async def register(self, capabilities: ConsoleCapabilitiesResponse) -> None:
        self.registered += 1

    async def unregister(self) -> None:
        self.unregistered += 1

    async def close(self) -> None:
        self.closed += 1


@pytest.mark.asyncio
async def test_advertisement_requires_success_and_withdraws_after_threshold() -> None:
    capabilities = ConsoleCapabilitiesResponse.model_validate(capability_payload())
    publisher = FakePublisher()
    probe = FakeProbe(
        [
            CapabilityProbeError("first failure"),
            capabilities,
            CapabilityProbeError("failure 1"),
            CapabilityProbeError("failure 2"),
            CapabilityProbeError("failure 3"),
        ]
    )
    controller = AdvertisementController(advertiser_config(), probe, publisher)

    await controller.reconcile_once()
    assert publisher.registered == 0
    assert not controller.is_registered

    await controller.reconcile_once()
    assert publisher.registered == 1
    assert controller.is_registered

    await controller.reconcile_once()
    await controller.reconcile_once()
    assert controller.is_registered
    assert publisher.unregistered == 0

    await controller.reconcile_once()
    assert not controller.is_registered
    assert publisher.unregistered == 1

    await controller.close()
    assert publisher.closed == 1


@pytest.mark.asyncio
async def test_controller_goodbye_is_sent_on_shutdown() -> None:
    publisher = FakePublisher()
    controller = AdvertisementController(
        advertiser_config(),
        FakeProbe([ConsoleCapabilitiesResponse.model_validate(capability_payload())]),
        publisher,
    )

    await controller.reconcile_once()
    await controller.close()

    assert publisher.registered == 1
    assert publisher.unregistered == 1
    assert publisher.closed == 1


def test_public_capabilities_route_is_opt_in_and_no_store() -> None:
    discovery = ConsoleDiscoveryConfig(
        enabled=True,
        endpoint_id="zcoinbank-console",
        public_url="https://gateway.example.test/kryten/",
        capabilities=["personality", "state", "chat"],
    )
    config = Config(
        channel="fixture",
        domain="cytu.be",
        api_keys=["static-test-key"],
        console_discovery=discovery,
    )
    app = create_app(config)
    app.state.config = config

    response = TestClient(app).get("/api/v1/console/capabilities")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["endpoint_id"] == "zcoinbank-console"
    assert response.json()["public_url"] == "https://gateway.example.test/kryten/"
    assert response.json()["capabilities"] == ["personality", "state", "chat"]


def test_console_discovery_requires_complete_config_only_when_enabled() -> None:
    assert not ConsoleDiscoveryConfig().enabled
    with pytest.raises(ValidationError):
        ConsoleDiscoveryConfig(enabled=True)

    app_config = Config(channel="fixture", api_keys=["static-test-key"])
    app = create_app(app_config)
    app.state.config = app_config
    response = TestClient(app).get("/api/v1/console/capabilities")
    assert response.status_code == 404
