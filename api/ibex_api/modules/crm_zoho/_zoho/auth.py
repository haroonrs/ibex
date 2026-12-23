"""OAuth 2.0 token management against Zoho Accounts.

Zoho access tokens live for one hour. This module keeps one in memory (and
optionally on disk), refreshes it with the refresh token when it is about to
expire, and offers the one-time grant-code exchange used to bootstrap a
refresh token.

Reference: https://www.zoho.com/accounts/protocol/oauth/web-apps/access-token.html
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import ZohoSettings
from .exceptions import ZohoAuthError

# Refresh a little early so a token never expires mid-request.
_EXPIRY_SKEW_SECONDS = 120


@dataclass
class TokenResponse:
    """Body of a successful ``/oauth/v2/token`` call."""

    access_token: str
    expires_in: int
    token_type: str = "Bearer"
    api_domain: str | None = None
    refresh_token: str | None = None
    scope: str | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> TokenResponse:
        return cls(
            access_token=payload["access_token"],
            expires_in=int(payload.get("expires_in", 3600)),
            token_type=payload.get("token_type", "Bearer"),
            api_domain=payload.get("api_domain"),
            refresh_token=payload.get("refresh_token"),
            scope=payload.get("scope"),
        )


@dataclass
class _CachedToken:
    access_token: str
    expires_at: float  # epoch seconds

    def is_valid(self) -> bool:
        return time.time() < self.expires_at - _EXPIRY_SKEW_SECONDS


def _post_token(http: httpx.Client, accounts_base_url: str, data: dict[str, str]) -> TokenResponse:
    url = f"{accounts_base_url}/oauth/v2/token"
    try:
        resp = http.post(url, data=data)
    except httpx.HTTPError as exc:
        raise ZohoAuthError(f"Token request to {url} failed: {exc}") from exc

    try:
        payload = resp.json()
    except ValueError:
        raise ZohoAuthError(f"Non-JSON token response (HTTP {resp.status_code}): {resp.text[:200]}") from None

    # Zoho returns HTTP 200 with {"error": "invalid_code"} on failure.
    if resp.status_code >= 400 or "error" in payload or "access_token" not in payload:
        err = payload.get("error", f"http_{resp.status_code}")
        raise ZohoAuthError(f"Zoho token endpoint returned error '{err}'", error=err, payload=payload)
    return TokenResponse.from_payload(payload)


def exchange_grant_code(
    settings: ZohoSettings,
    code: str,
    *,
    redirect_uri: str | None = None,
    http: httpx.Client | None = None,
) -> TokenResponse:
    """Trade a one-time grant code for access + refresh tokens.

    For a Self Client generated in the API console no ``redirect_uri`` is
    needed; for a web-app client it must match the registered URI exactly.
    The returned ``refresh_token`` is what belongs in ``ZOHO_REFRESH_TOKEN``.
    """
    data = {
        "grant_type": "authorization_code",
        "client_id": settings.client_id,
        "client_secret": settings.client_secret.get_secret_value(),
        "code": code,
    }
    if redirect_uri:
        data["redirect_uri"] = redirect_uri
    own_client = http is None
    http = http or httpx.Client(timeout=settings.timeout_seconds)
    try:
        return _post_token(http, settings.accounts_base_url, data)
    finally:
        if own_client:
            http.close()


class TokenManager:
    """Thread-safe provider of a currently valid access token."""

    def __init__(self, settings: ZohoSettings, http: httpx.Client | None = None) -> None:
        self._settings = settings
        self._http = http or httpx.Client(timeout=settings.timeout_seconds)
        self._lock = threading.Lock()
        self._cached: _CachedToken | None = None
        self._cache_file: Path | None = settings.token_cache_file
        if settings.access_token:
            # Static token: never expires from our point of view.
            self._cached = _CachedToken(settings.access_token.get_secret_value(), float("inf"))
        else:
            self._load_cache_file()

    # -- public -------------------------------------------------------------

    def get_access_token(self) -> str:
        cached = self._cached
        if cached and cached.is_valid():
            return cached.access_token
        with self._lock:
            # Another thread may have refreshed while we waited for the lock.
            if self._cached and self._cached.is_valid():
                return self._cached.access_token
            return self._do_refresh().access_token

    def invalidate(self) -> None:
        """Drop the cached token so the next call forces a refresh.

        Called by the HTTP layer when Zoho rejects a token that we believed
        was still valid (e.g. revoked server-side).
        """
        if self._settings.access_token:
            return  # nothing we can do about a static token
        with self._lock:
            self._cached = None

    def refresh(self) -> TokenResponse:
        """Force a refresh regardless of cache state and return the raw response."""
        with self._lock:
            return self._do_refresh()

    def close(self) -> None:
        self._http.close()

    # -- internals ----------------------------------------------------------

    def _do_refresh(self) -> TokenResponse:
        settings = self._settings
        if settings.access_token:
            raise ZohoAuthError("Static ZOHO_ACCESS_TOKEN was rejected and cannot be refreshed")
        assert settings.refresh_token is not None  # guaranteed by the settings validator
        token = _post_token(
            self._http,
            settings.accounts_base_url,
            {
                "grant_type": "refresh_token",
                "client_id": settings.client_id,
                "client_secret": settings.client_secret.get_secret_value(),
                "refresh_token": settings.refresh_token.get_secret_value(),
            },
        )
        self._cached = _CachedToken(token.access_token, time.time() + token.expires_in)
        self._save_cache_file()
        return token

    def _load_cache_file(self) -> None:
        if not self._cache_file or not self._cache_file.exists():
            return
        try:
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
            cached = _CachedToken(str(data["access_token"]), float(data["expires_at"]))
        except (ValueError, KeyError, TypeError, OSError):
            return  # corrupt cache: ignore, we'll just refresh
        if cached.is_valid():
            self._cached = cached

    def _save_cache_file(self) -> None:
        if not self._cache_file or not self._cached:
            return
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            self._cache_file.write_text(
                json.dumps({"access_token": self._cached.access_token, "expires_at": self._cached.expires_at}),
                encoding="utf-8",
            )
        except OSError:
            pass  # the cache is best-effort
