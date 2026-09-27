"""Low-level transport shared by every API module.

Responsibilities:

* attach ``Authorization: Zoho-oauthtoken <token>``;
* ask for JSON (``resfmt=JSON`` or ``type=json`` depending on the endpoint);
* retry transient failures, and refresh the token once on a 401;
* unwrap Zoho's envelope and turn body-level error codes into exceptions.

Every documented Campaigns API sample passes parameters in the query string,
even for POST, so that is what we do too. Values that are ``None`` are
dropped; everything else is stringified.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Literal

import httpx

from .auth import TokenManager
from .config import ZohoSettings
from .exceptions import ZohoAPIError, ZohoRateLimitError

log = logging.getLogger(__name__)

FormatParam = Literal["resfmt", "type"]

# Zoho signals success with code "0" on most endpoints and "200" on a few
# (createCampaign, sendcampaign, coupon/*, custom/add, merge/create).
_OK_CODES = {"0", "200"}
_RETRYABLE_STATUS = {500, 502, 503, 504}


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


class ZohoHTTP:
    def __init__(self, settings: ZohoSettings, tokens: TokenManager, client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._tokens = tokens
        self._client = client or httpx.Client(timeout=settings.timeout_seconds)
        self._base = settings.api_base_url

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------

    def request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        params: dict[str, Any] | None = None,
        *,
        fmt_param: FormatParam = "resfmt",
    ) -> dict[str, Any]:
        """Call ``/api/v1.1/<path>`` and return the unwrapped JSON payload.

        Raises :class:`ZohoAPIError` (or a subclass) when Zoho reports an
        error, whether via HTTP status or via the body's ``code``/``status``.
        """
        query: dict[str, str] = {fmt_param: "JSON" if fmt_param == "resfmt" else "json"}
        for key, value in (params or {}).items():
            if value is not None:
                query[key] = _stringify(value)

        url = f"{self._base}/{path.lstrip('/')}"
        attempts = self._settings.max_retries + 1
        refreshed_once = False
        last_exc: Exception | None = None

        for attempt in range(attempts):
            headers = {"Authorization": f"Zoho-oauthtoken {self._tokens.get_access_token()}"}
            try:
                resp = self._client.request(method, url, params=query, headers=headers)
            except httpx.HTTPError as exc:
                last_exc = exc
                log.warning("Zoho %s %s transport error (attempt %d/%d): %s", method, path, attempt + 1, attempts, exc)
                self._backoff(attempt)
                continue

            if resp.status_code == 401 and not refreshed_once:
                # Token was revoked or expired early: refresh once and retry.
                refreshed_once = True
                self._tokens.invalidate()
                continue

            if resp.status_code == 429:
                raise ZohoRateLimitError("Zoho API rate limit hit", http_status=429, uri=path, payload=_safe_json(resp))

            if resp.status_code in _RETRYABLE_STATUS and attempt < attempts - 1:
                log.warning("Zoho %s %s returned HTTP %d, retrying", method, path, resp.status_code)
                self._backoff(attempt)
                continue

            return self._parse(resp, path)

        raise ZohoAPIError(f"Zoho {method} {path} failed after {attempts} attempts: {last_exc}", uri=path)

    def get(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        return self.request("GET", path, params, **kw)

    def post(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        return self.request("POST", path, params, **kw)

    # ------------------------------------------------------------------

    @staticmethod
    def _backoff(attempt: int) -> None:
        time.sleep(min(2**attempt * 0.5, 4.0))

    @staticmethod
    def _parse(resp: httpx.Response, path: str) -> dict[str, Any]:
        payload = _safe_json(resp)
        if payload is None:
            raise ZohoAPIError(
                f"Non-JSON response from Zoho (HTTP {resp.status_code}): {resp.text[:300]}",
                http_status=resp.status_code,
                uri=path,
            )

        # A handful of endpoints wrap the body in {"response": {...}}.
        if isinstance(payload, dict) and set(payload) == {"response"} and isinstance(payload["response"], dict):
            payload = payload["response"]
        if not isinstance(payload, dict):
            raise ZohoAPIError(
                "Unexpected non-object JSON from Zoho", http_status=resp.status_code, uri=path, payload=payload
            )

        code = payload.get("code")
        code_str = str(code) if code is not None else None
        status = str(payload.get("status", "")).lower()
        failed = resp.status_code >= 400 or status == "error" or (code_str is not None and code_str not in _OK_CODES)
        if failed:
            message = str(payload.get("message") or payload.get("error") or "Zoho API error")
            raise ZohoAPIError(
                message,
                code=code_str,
                http_status=resp.status_code,
                uri=str(payload.get("uri") or payload.get("url") or path),
                payload=payload,
            )
        return payload


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None
