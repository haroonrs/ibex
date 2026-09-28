"""Bitrix24 OAuth 2.0: exchange the refresh token for an access token."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .errors import BitrixAuthError

DEFAULT_OAUTH_URL = "https://oauth.bitrix.info/oauth/token/"

# Refresh a little before the stated expiry so a token doesn't lapse mid-export.
_EXPIRY_MARGIN_SECONDS = 60


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    expires_at: float
    client_endpoint: str  # REST base, e.g. https://<portal>.bitrix24.com/rest/
    raw: dict[str, Any]


class BitrixOAuth:
    """Holds OAuth credentials and hands out a valid access token.

    Bitrix rotates the refresh token on every refresh and invalidates the old one, so
    ``on_refresh`` must persist ``TokenSet.refresh_token`` (see ``config.persist_refresh_token``),
    otherwise the next process start will fail with ``invalid_grant``.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        *,
        client_endpoint: str | None = None,
        oauth_url: str | None = None,
        on_refresh: Callable[[TokenSet], None] | None = None,
        http: httpx.Client | None = None,
    ):
        missing = [n for n, v in [("client_id", client_id), ("client_secret", client_secret),
                                  ("refresh_token", refresh_token)] if not v]
        if missing:
            raise ValueError(f"Missing OAuth settings: {', '.join(missing)}")
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        # REST base URL; if not given, taken from the token response.
        self.client_endpoint = client_endpoint
        self.oauth_url = oauth_url or DEFAULT_OAUTH_URL
        self.on_refresh = on_refresh
        self._http = http or httpx.Client(timeout=30.0)
        self._tokens: TokenSet | None = None
        self._lock = threading.Lock()

    def get_tokens(self) -> TokenSet:
        """Return a valid token set, calling the OAuth server first if there is none yet."""
        with self._lock:
            if self._tokens is None or time.time() >= self._tokens.expires_at:
                self._refresh_locked()
            assert self._tokens is not None
            return self._tokens

    def invalidate(self, access_token: str) -> None:
        """Mark ``access_token`` as expired (e.g. after an ``expired_token`` 401)."""
        with self._lock:
            if self._tokens is not None and self._tokens.access_token == access_token:
                self._tokens.expires_at = 0

    def _refresh_locked(self) -> None:
        response = self._http.get(
            self.oauth_url,
            params={
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
            },
        )
        try:
            body = response.json()
        except ValueError:
            raise BitrixAuthError(
                "INVALID_RESPONSE", f"{self.oauth_url}: {response.text[:200]}", response.status_code
            )
        if not isinstance(body, dict) or "error" in body or "access_token" not in body:
            body = body if isinstance(body, dict) else {}
            description = body.get("error_description") or ""
            raise BitrixAuthError(
                str(body.get("error", "NO_ACCESS_TOKEN")),
                f"{description} (token URL: {self.oauth_url})".strip(),
                response.status_code,
            )

        endpoint = self.client_endpoint or body.get("client_endpoint")
        if not endpoint:
            raise BitrixAuthError("NO_CLIENT_ENDPOINT", "set BITRIX_CLIENT_ENDPOINT")
        expires_in = int(body.get("expires_in", 3600))
        self._tokens = TokenSet(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token") or self.refresh_token,
            expires_at=time.time() + expires_in - _EXPIRY_MARGIN_SECONDS,
            client_endpoint=endpoint,
            raw=body,
        )
        self.refresh_token = self._tokens.refresh_token
        if self.on_refresh:
            self.on_refresh(self._tokens)
