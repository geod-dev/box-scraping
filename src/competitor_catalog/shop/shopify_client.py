"""Transport of the Shopify Admin GraphQL API: authentication, throttling and retries.

Credentials (environment, never committed):

* ``SHOPIFY_STORE``: the store, ``my-store`` or ``my-store.myshopify.com``;
* ``SHOPIFY_ACCESS_TOKEN``: Admin API token of a custom app installed on the store, **or**
  ``SHOPIFY_CLIENT_ID`` + ``SHOPIFY_CLIENT_SECRET`` of an app of the Dev Dashboard in the same
  organization as the store (client credentials grant: tokens of 24 h, renewed here);
* ``SHOPIFY_API_VERSION``: optional, defaults to :data:`API_VERSION`.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from competitor_catalog.shop.model import ShopAuthError, ShopError

API_VERSION = "2026-10"
TOKEN_RENEWAL_MARGIN_SECONDS = 300
MAX_WAIT_SECONDS = 30.0
STORE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def store_handle(value: str | None) -> str | None:
    """``https://My-Store.myshopify.com/`` -> ``my-store``; None when it is not a store name."""
    text = (value or "").strip().lower()
    text = re.sub(r"^https?://", "", text).split("/")[0].removesuffix(".myshopify.com")
    return text if STORE_RE.match(text) else None


@dataclass(frozen=True)
class ShopifyCredentials:
    store: str
    access_token: str | None = field(default=None, repr=False)
    client_id: str | None = None
    client_secret: str | None = field(default=None, repr=False)
    api_version: str = API_VERSION

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> ShopifyCredentials | None:
        """The credentials of the environment, or None when the shop is not configured."""
        store = store_handle(env.get("SHOPIFY_STORE"))
        token = (env.get("SHOPIFY_ACCESS_TOKEN") or "").strip() or None
        client_id = (env.get("SHOPIFY_CLIENT_ID") or "").strip() or None
        client_secret = (env.get("SHOPIFY_CLIENT_SECRET") or "").strip() or None
        if store is None or not (token or (client_id and client_secret)):
            return None
        version = (env.get("SHOPIFY_API_VERSION") or "").strip() or API_VERSION
        return cls(store, token, client_id, client_secret, version)

    @property
    def base_url(self) -> str:
        return f"https://{self.store}.myshopify.com"


class ShopifyClient:
    """Runs GraphQL documents against one store. Network errors, 5xx answers and throttled
    requests are retried; refused credentials or permissions raise :class:`ShopAuthError`,
    other errors :class:`ShopError`."""

    def __init__(
        self,
        credentials: ShopifyCredentials,
        *,
        timeout_seconds: float = 60.0,
        max_attempts: int = 4,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.credentials = credentials
        self.max_attempts = max(1, max_attempts)
        self.requests = 0
        self._sleep = sleep
        self._clock = clock
        self._token = credentials.access_token
        self._token_expires_at: float | None = None
        self._http = httpx.Client(
            base_url=credentials.base_url,
            timeout=httpx.Timeout(timeout_seconds, connect=10),
            transport=transport,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ShopifyClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def execute(self, query: str, variables: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Runs one document and returns its ``data``."""
        path = f"/admin/api/{self.credentials.api_version}/graphql.json"
        body = {"query": query, "variables": dict(variables or {})}
        error: ShopError = ShopError("no attempt")
        renewed = False
        wait = 0.0  # before the next attempt, set by the failed one
        for attempt in range(1, self.max_attempts + 1):
            if attempt > 1 and wait:
                self._sleep(wait)
            wait = min(2.0**attempt, MAX_WAIT_SECONDS)
            try:
                response = self._http.post(path, json=body, headers={"X-Shopify-Access-Token": self._access_token()})
            except httpx.TransportError as exc:
                error = ShopError(f"shop unreachable: {type(exc).__name__}: {exc}")
                continue
            self.requests += 1
            if response.status_code == 401 and self.credentials.client_id and not renewed:
                self._token, renewed, wait = None, True, 0.0  # expired client-credentials token
                continue
            if response.status_code in (401, 402, 403, 423):  # bad token, unpaid, missing scope, locked
                raise ShopAuthError(f"HTTP {response.status_code}: {_error_text(response)}")
            if response.status_code == 429 or response.status_code >= 500:
                error = ShopError(f"HTTP {response.status_code}: {_error_text(response)}")
                wait = _retry_after(response) or wait
                continue
            if response.status_code >= 400:
                raise ShopError(f"HTTP {response.status_code}: {_error_text(response)}")
            payload = response.json()
            errors = payload.get("errors")
            if not errors:
                return payload.get("data") or {}
            codes = {(e.get("extensions") or {}).get("code") for e in errors if isinstance(e, dict)}
            message = _messages(errors)
            if "THROTTLED" in codes:
                error = ShopError(f"throttled: {message}")
                wait = _throttle_wait(payload)
                continue
            if "ACCESS_DENIED" in codes:
                raise ShopAuthError(message)
            raise ShopError(message)
        raise error

    def _access_token(self) -> str:
        expired = self._token_expires_at is not None and self._clock() >= self._token_expires_at
        if self._token and not expired:
            return self._token
        if not (self.credentials.client_id and self.credentials.client_secret):
            raise ShopAuthError("no Shopify access token")
        try:
            response = self._http.post(
                "/admin/oauth/access_token",
                json={
                    "client_id": self.credentials.client_id,
                    "client_secret": self.credentials.client_secret,
                    "grant_type": "client_credentials",
                },
            )
        except httpx.TransportError as exc:
            raise ShopError(f"shop unreachable: {type(exc).__name__}: {exc}") from exc
        self.requests += 1
        if response.status_code != 200:
            raise ShopAuthError(f"token refused, HTTP {response.status_code}: {_error_text(response)}")
        data = response.json()
        self._token = str(data["access_token"])
        lifetime = float(data.get("expires_in") or 0)
        self._token_expires_at = self._clock() + lifetime - TOKEN_RENEWAL_MARGIN_SECONDS if lifetime else None
        return self._token


def _messages(errors: Any) -> str:
    if isinstance(errors, str):
        return errors
    if isinstance(errors, dict):
        return json.dumps(errors, ensure_ascii=False)[:500]
    return "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errors)[:500]


def _error_text(response: httpx.Response) -> str:
    try:
        return _messages(response.json().get("errors") or response.text)
    except ValueError:
        return response.text[:300]


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return min(float(response.headers["Retry-After"]), MAX_WAIT_SECONDS)
    except (KeyError, ValueError):
        return None


def _throttle_wait(payload: dict[str, Any]) -> float:
    """Seconds until the bucket holds the cost of the refused query again."""
    cost = (payload.get("extensions") or {}).get("cost") or {}
    status = cost.get("throttleStatus") or {}
    try:
        missing = float(cost["requestedQueryCost"]) - float(status["currentlyAvailable"])
        return min(max(missing / float(status["restoreRate"]), 1.0), MAX_WAIT_SECONDS)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 1.0
