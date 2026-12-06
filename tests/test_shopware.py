"""Shopware Admin API client: credentials and token requests (no network)."""

from __future__ import annotations

import json

import httpx
import pytest

from competitor_catalog.shopware import ShopwareAuthError, ShopwareClient, ShopwareCredentials

ENV = ("SHOPWARE_URL", "SHOPWARE_CLIENT_ID", "SHOPWARE_CLIENT_SECRET", "SHOPWARE_ADMIN_USER", "SHOPWARE_ADMIN_PASSWORD")


@pytest.fixture
def env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)

    def set_env(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return set_env


def test_credentials_from_env(env):
    assert ShopwareCredentials.from_env() is None
    env(SHOPWARE_URL="http://shop:8000/", SHOPWARE_ADMIN_USER="admin")
    assert ShopwareCredentials.from_env() is None  # no password
    env(SHOPWARE_ADMIN_PASSWORD="hunter2-zz")
    login = ShopwareCredentials.from_env()
    assert login.url == "http://shop:8000" and login.username == "admin"
    assert "hunter2-zz" not in repr(login)
    env(SHOPWARE_CLIENT_ID="SWIA", SHOPWARE_CLIENT_SECRET="secret")
    integration = ShopwareCredentials.from_env()  # the integration wins
    assert integration.client_id == "SWIA" and integration.username == ""
    assert "secret" not in repr(integration)


def client_for(credentials: ShopwareCredentials, seen: list[dict], status: int = 200) -> ShopwareClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/token":
            seen.append(json.loads(request.content))
            if status != 200:
                return httpx.Response(status, json={"errors": [{"code": "x", "detail": "bad login"}]})
            return httpx.Response(200, json={"access_token": "t", "expires_in": 600})
        assert request.headers["Authorization"] == "Bearer t"
        return httpx.Response(200, json={"data": []})

    return ShopwareClient(credentials, transport=httpx.MockTransport(handler))


def test_token_requests_of_both_kinds():
    seen: list[dict] = []
    with client_for(ShopwareCredentials("http://shop", client_id="SWIA", client_secret="s"), seen) as client:
        client.search("product")
        client.search("product")  # the token is reused
    assert seen == [{"grant_type": "client_credentials", "client_id": "SWIA", "client_secret": "s"}]

    seen.clear()
    with client_for(ShopwareCredentials("http://shop", username="admin", password="pw"), seen) as client:
        client.search("product")
    assert seen == [
        {
            "grant_type": "password",
            "client_id": "administration",
            "scopes": "write",
            "username": "admin",
            "password": "pw",
        }
    ]


def test_refused_login_is_an_auth_error():
    with client_for(ShopwareCredentials("http://shop", username="admin", password="no"), [], status=401) as client:
        with pytest.raises(ShopwareAuthError, match="bad login"):
            client.search("product")
