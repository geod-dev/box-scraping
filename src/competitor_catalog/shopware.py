"""Client of the Shopware 6 Admin API (the shop in ``shop/`` of the repository).

Authentication (``SHOPWARE_URL`` = the shop URL), either:

* an *integration* (Shopware admin > Settings > System > Integrations, with the administrator
  role): its access key id and secret, sent as OAuth client credentials
  (``SHOPWARE_CLIENT_ID`` / ``SHOPWARE_CLIENT_SECRET``). Preferred: it can be revoked alone;
* or an administrator login (``SHOPWARE_ADMIN_USER`` / ``SHOPWARE_ADMIN_PASSWORD``), the OAuth
  password grant of the administration. The all-in-one deployment uses it, so the scraper is
  connected to the shop without a manual step.

The token lasts 10 minutes and is renewed transparently.

Writes go through the sync API (``POST /api/_action/sync``): one request upserts many records
of several entities, in one database transaction. Records carry ids chosen by the caller
(:func:`stable_id`), so writing the same data twice updates instead of duplicating.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

# Namespace of the ids derived by stable_id (any fixed UUID; changing it would duplicate everything).
ID_NAMESPACE = uuid.UUID("5d0c6f1e-7a43-4c1b-9a0e-3c2b8f6a9d11")


def stable_id(*parts: object) -> str:
    """Shopware id (32 hex chars) derived from ``parts``: the same parts always give the same id."""
    return uuid.uuid5(ID_NAMESPACE, "|".join(str(p) for p in parts)).hex


class ShopwareError(Exception):
    """A request the Admin API refused or could not answer."""

    def __init__(self, message: str, *, status_code: int | None = None, errors: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.errors = errors or []


class ShopwareAuthError(ShopwareError):
    """The credentials were refused: retrying is useless."""


class ShopwareNotConfigured(ShopwareError):
    pass


@dataclass(frozen=True)
class ShopwareCredentials:
    url: str
    client_id: str = ""  # integration access key id
    client_secret: str = ""
    username: str = ""  # or an administrator login
    password: str = ""

    @classmethod
    def from_env(cls) -> ShopwareCredentials | None:
        """None without SHOPWARE_URL, or without an integration (SHOPWARE_CLIENT_ID and
        SHOPWARE_CLIENT_SECRET) and an administrator login (SHOPWARE_ADMIN_USER and
        SHOPWARE_ADMIN_PASSWORD). The integration wins when both are set."""
        url = (os.environ.get("SHOPWARE_URL") or "").strip().rstrip("/")
        client_id = (os.environ.get("SHOPWARE_CLIENT_ID") or "").strip()
        secret = os.environ.get("SHOPWARE_CLIENT_SECRET") or ""
        username = (os.environ.get("SHOPWARE_ADMIN_USER") or "").strip()
        password = os.environ.get("SHOPWARE_ADMIN_PASSWORD") or ""
        if not url:
            return None
        if client_id and secret:
            return cls(url=url, client_id=client_id, client_secret=secret)
        if username and password:
            return cls(url=url, username=username, password=password)
        return None

    def token_request(self) -> dict[str, str]:
        if self.client_id:
            return {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
        return {
            "grant_type": "password",
            "client_id": "administration",
            "scopes": "write",
            "username": self.username,
            "password": self.password,
        }

    def __repr__(self) -> str:  # never print the secret
        who = f"client_id={self.client_id!r}" if self.client_id else f"username={self.username!r}"
        return f"ShopwareCredentials(url={self.url!r}, {who})"


def _error_text(response: httpx.Response) -> tuple[str, list[dict[str, Any]]]:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500], []
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors:
        parts = []
        for e in errors[:5]:
            if isinstance(e, dict):
                pointer = (e.get("source") or {}).get("pointer") if isinstance(e.get("source"), dict) else None
                parts.append(
                    f"{e.get('code') or e.get('status')}: {e.get('detail') or e.get('title')}"
                    + (f" ({pointer})" if pointer else "")
                )
        return "; ".join(parts) or str(errors)[:500], [e for e in errors if isinstance(e, dict)]
    return str(body)[:500], []


class ShopwareClient:
    def __init__(
        self,
        credentials: ShopwareCredentials,
        *,
        timeout_seconds: float = 120.0,
        max_attempts: int = 3,
        transport: httpx.BaseTransport | None = None,
    ):
        self.credentials = credentials
        self.max_attempts = max(1, max_attempts)
        self.http = httpx.Client(
            base_url=credentials.url,
            timeout=httpx.Timeout(timeout_seconds, connect=10),
            transport=transport,
            headers={"Accept": "application/json"},
        )
        self._token: str | None = None
        self._token_expires = 0.0
        self.requests = 0

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> ShopwareClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ transport
    def _authenticate(self) -> str:
        if self._token and time.monotonic() < self._token_expires - 30:
            return self._token
        response = self.http.post(
            "/api/oauth/token",
            json=self.credentials.token_request(),
        )
        self.requests += 1
        if response.status_code in (400, 401, 403):
            message, errors = _error_text(response)
            raise ShopwareAuthError(
                f"Shopware refused the credentials: {message}", status_code=response.status_code, errors=errors
            )
        if response.status_code >= 400:
            message, errors = _error_text(response)
            raise ShopwareError(
                f"token request failed: HTTP {response.status_code}: {message}",
                status_code=response.status_code,
                errors=errors,
            )
        body = response.json()
        self._token = body["access_token"]
        self._token_expires = time.monotonic() + float(body.get("expires_in") or 600)
        return self._token

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """One API call; retried on network errors and HTTP 5xx/429, re-authenticated once on 401."""
        extra_headers = kwargs.pop("headers", {})
        last: Exception | None = None
        reauthenticated = False
        attempt = 0
        while attempt < self.max_attempts:
            attempt += 1
            headers = {**extra_headers, "Authorization": f"Bearer {self._authenticate()}"}
            self.requests += 1
            try:
                response = self.http.request(method, path, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                last = ShopwareError(f"{method} {path}: {type(exc).__name__}: {exc}")
                time.sleep(min(2**attempt, 10))
                continue
            if response.status_code == 401 and not reauthenticated:
                self._token = None
                reauthenticated = True
                attempt -= 1
                continue
            if response.status_code == 429 or response.status_code >= 500:
                message, errors = _error_text(response)
                last = ShopwareError(
                    f"{method} {path}: HTTP {response.status_code}: {message}",
                    status_code=response.status_code,
                    errors=errors,
                )
                time.sleep(min(2**attempt, 10))
                continue
            if response.status_code >= 400:
                message, errors = _error_text(response)
                cls = ShopwareAuthError if response.status_code in (401, 403) else ShopwareError
                raise cls(
                    f"{method} {path}: HTTP {response.status_code}: {message}",
                    status_code=response.status_code,
                    errors=errors,
                )
            if response.status_code == 204 or not response.content:
                return None
            return response.json()
        assert last is not None
        raise last

    # ------------------------------------------------------------------ helpers
    def search(self, entity: str, criteria: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """``POST /api/search/<entity>`` -> the records (plain JSON)."""
        body = self.request("POST", f"/api/search/{entity.replace('_', '-')}", json=criteria or {})
        return list((body or {}).get("data") or [])

    def existing_ids(self, entity: str, ids: Iterable[str]) -> set[str]:
        ids = sorted(set(ids))
        found: set[str] = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            body = self.request(
                "POST",
                f"/api/search-ids/{entity.replace('_', '-')}",
                json={"ids": chunk, "limit": len(chunk)},
            )
            found.update((body or {}).get("data") or [])
        return found

    def sync(self, operations: Sequence[dict[str, Any]]) -> Any:
        """Runs the operations (``{"entity", "action": "upsert"|"delete", "payload"}``) in one
        transaction. Empty payloads are skipped. Indexing is queued (the worker does it)."""
        ops = [op for op in operations if op.get("payload")]
        if not ops:
            return None
        return self.request(
            "POST",
            "/api/_action/sync",
            json=ops,
            headers={"indexing-behavior": "use-queue-indexing", "fail-on-error": "true"},
        )

    def upload_media_from_url(self, media_id: str, url: str, *, file_name: str, extension: str) -> None:
        """Shopware downloads ``url`` itself into the (already created) media ``media_id``."""
        self.request(
            "POST",
            f"/api/_action/media/{media_id}/upload",
            params={"extension": extension, "fileName": file_name},
            json={"url": url},
        )
