"""Exception hierarchy for the Zoho Campaigns client.

Zoho Campaigns almost always answers HTTP 200 and signals failure inside the
body (``status: "error"`` plus a numeric ``code``), so most errors surface as
:class:`ZohoAPIError` rather than as transport failures.
"""

from __future__ import annotations

from typing import Any


class ZohoError(Exception):
    """Base class for every error raised by this package."""


class ZohoConfigError(ZohoError):
    """Required configuration (env vars) is missing or inconsistent."""


class ZohoAuthError(ZohoError):
    """OAuth token could not be obtained or refreshed."""

    def __init__(self, message: str, *, error: str | None = None, payload: Any = None) -> None:
        super().__init__(message)
        self.error = error
        self.payload = payload


class ZohoAPIError(ZohoError):
    """Zoho returned an error response for an API call.

    ``code`` is Zoho's own numeric error code (e.g. ``2501`` for an invalid
    list key) and ``http_status`` is the transport status code.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | int | None = None,
        http_status: int | None = None,
        uri: str | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code) if code is not None else None
        self.http_status = http_status
        self.uri = uri
        self.payload = payload

    def __str__(self) -> str:
        parts = [super().__str__()]
        if self.code is not None:
            parts.append(f"code={self.code}")
        if self.http_status is not None:
            parts.append(f"http={self.http_status}")
        if self.uri:
            parts.append(f"uri={self.uri}")
        return " ".join(parts)


class ZohoRateLimitError(ZohoAPIError):
    """The per-endpoint call quota was exceeded (Zoho locks the endpoint for ~30 min)."""
