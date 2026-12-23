from __future__ import annotations


class BitrixError(Exception):
    """Error returned by the Bitrix24 REST API."""

    def __init__(self, code: str, description: str = "", status_code: int | None = None):
        self.code = code
        self.description = description
        self.status_code = status_code
        super().__init__(f"{code}: {description}" if description else code)


class BitrixAuthError(BitrixError):
    """The OAuth server rejected the token refresh (bad credentials, revoked or reused refresh token)."""
