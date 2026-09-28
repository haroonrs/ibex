"""Low-level Bitrix24 REST client (OAuth access-token auth)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import httpx

from .auth import BitrixOAuth
from .errors import BitrixError

# Bitrix24 returns these when the per-portal request rate (~2 req/s) is exceeded.
_RETRYABLE_ERRORS = {"QUERY_LIMIT_EXCEEDED", "OPERATION_TIME_LIMIT"}
# Access token lapsed early or was revoked: refresh once and repeat the call.
_TOKEN_ERRORS = {"expired_token", "invalid_token"}


class BitrixClient:
    """Calls Bitrix24 REST methods, obtaining an OAuth access token before the first call.

    Requests are ``POST <client_endpoint>/<method>`` with a JSON body carrying the access token
    as ``auth``. The token is reused until it expires (or Bitrix answers ``expired_token``),
    then refreshed via ``auth``.
    """

    def __init__(
        self,
        auth: BitrixOAuth,
        *,
        timeout: float = 30.0,
        max_retries: int = 5,
        transport: httpx.BaseTransport | None = None,
    ):
        self.auth = auth
        self.max_retries = max_retries
        self._http = httpx.Client(timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> BitrixClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a REST method and return the full response body (result, total, next, time)."""
        token_retried = False
        for attempt in range(self.max_retries + 1):
            tokens = self.auth.get_tokens()
            url = f"{tokens.client_endpoint.rstrip('/')}/{method}"
            response = self._http.post(
                url,
                json={**(params or {}), "auth": tokens.access_token},
                headers={"Accept": "application/json"},
            )
            try:
                body = response.json()
            except ValueError:
                response.raise_for_status()
                raise BitrixError("INVALID_RESPONSE", response.text[:200], response.status_code)

            if "error" in body:
                code = str(body["error"])
                if code in _TOKEN_ERRORS and not token_retried:
                    token_retried = True
                    self.auth.invalidate(tokens.access_token)
                    continue
                if code in _RETRYABLE_ERRORS and attempt < self.max_retries:
                    time.sleep(min(2**attempt * 0.5, 10))
                    continue
                raise BitrixError(code, body.get("error_description", ""), response.status_code)

            response.raise_for_status()
            return body
        raise AssertionError("unreachable")

    def list_items(
        self,
        entity_type_id: int,
        *,
        filter: dict[str, Any] | None = None,
        select: list[str] | None = None,
        limit: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield every matching item of ``crm.item.list`` (entityTypeId 1 = leads).

        Paginates by id (order by id, ``>id`` filter, start 0) rather than ``start`` offsets,
        so records added or removed mid-export don't cause skips or duplicates.
        """
        select = list(select or ["*"])
        if "*" not in select and "id" not in select:
            select.insert(0, "id")  # needed for pagination
        last_id = 0
        yielded = 0
        while True:
            body = self.call(
                "crm.item.list",
                {
                    "entityTypeId": entity_type_id,
                    "select": select,
                    "filter": {**(filter or {}), ">id": last_id},
                    "order": {"id": "ASC"},
                    "start": 0,
                },
            )
            items = (body.get("result") or {}).get("items") or []
            for item in items:
                yield item
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
            if len(items) < 50:  # Bitrix page size is fixed at 50
                return
            last_id = int(items[-1]["id"])
