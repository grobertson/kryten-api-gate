import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from kryten.checkout import CONTEXT_HEADER, CheckoutActor, sign_context

from kryten_api_gate.app import create_app
from kryten_api_gate.config import CheckoutConfig, Config

TOKEN = "synthetic-scoped-checkout-token-" * 2
SECRET = "synthetic-checkout-signing-key-" * 2


@pytest.fixture
def checkout(monkeypatch):
    monkeypatch.setenv("KRYTEN_CHECKOUT_GATEWAY_TOKEN", TOKEN)
    monkeypatch.setenv("KRYTEN_CHECKOUT_SIGNING_SECRET", SECRET)
    config = Config(
        channel="Channel-Z",
        api_keys=["general-api-key"],
        checkout=CheckoutConfig(enabled=True),
    )
    app = create_app(config)
    client = AsyncMock()
    client.nats_request.return_value = {
        "service": "webqueue",
        "command": "quote_queue_item",
        "success": True,
        "data": {"status": "quoted", "code": "A7K2", "cost_z": 100},
    }
    app.state.client = client
    actor = CheckoutActor(
        username="Alice",
        bot="FaxHeadroom",
        channel="Channel-Z",
        domain="cytu.be",
        event_id="live-source",
        event_time=int(time.time()),
    )
    ticket = sign_context(SECRET, actor, "quote_queue_item", {"item_token": "film1"})
    headers = {"Authorization": "Bearer " + TOKEN, CONTEXT_HEADER: ticket}
    with TestClient(app) as http:
        yield http, client, headers


def test_scoped_authenticated_http_becomes_owner_nats_command(checkout):
    http, client, headers = checkout
    result = http.post(
        "/api/v1/checkout/quote_queue_item",
        json={"arguments": {"item_token": "film1"}},
        headers=headers,
    )
    assert result.status_code == 200
    assert result.json()["code"] == "A7K2"
    assert result.headers["cache-control"] == "no-store"
    client.nats_request.assert_awaited_once_with(
        "kryten.webqueue.command",
        {
            "command": "quote_queue_item",
            "arguments": {"item_token": "film1"},
            "actor_context": headers[CONTEXT_HEADER],
        },
        timeout=15,
    )


def test_general_api_key_and_unsigned_or_modified_actions_are_rejected(checkout):
    http, client, headers = checkout
    body = {"arguments": {"item_token": "film1"}}
    assert (
        http.post(
            "/api/v1/checkout/quote_queue_item",
            json=body,
            headers={**headers, "Authorization": "Bearer general-api-key"},
        ).status_code
        == 401
    )
    assert (
        http.post(
            "/api/v1/checkout/quote_queue_item",
            json=body,
            headers={"Authorization": "Bearer " + TOKEN},
        ).status_code
        == 403
    )
    assert (
        http.post(
            "/api/v1/checkout/quote_queue_item",
            json={"arguments": {"item_token": "other"}},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        http.post(
            "/api/v1/checkout/confirm_queue_quote",
            json={"arguments": {"code": "A7K2"}},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        http.post(
            "/api/v1/checkout/quote_queue_item",
            json={"arguments": {"item_token": "film1", "username": "Bob"}},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        http.post(
            "/api/v1/checkout/quote_queue_item",
            json={**body, "username": "Bob"},
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        http.get(
            "/api/v1/economy/balance/Alice",
            headers={"Authorization": "Bearer " + TOKEN},
        ).status_code
        == 401
    )
    client.nats_request.assert_not_called()


def test_unknown_owner_outcome_never_becomes_success(checkout):
    http, client, headers = checkout
    client.nats_request.side_effect = TimeoutError()
    response = http.post(
        "/api/v1/checkout/quote_queue_item",
        json={"arguments": {"item_token": "film1"}},
        headers=headers,
    )
    assert response.status_code == 503
    assert "token" not in response.text
