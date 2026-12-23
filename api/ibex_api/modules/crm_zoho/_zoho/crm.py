"""Private Zoho CRM v8 record read, search, and upsert API."""

from __future__ import annotations

from typing import Any, Literal

import httpx

from .auth import TokenManager
from .config import ZohoSettings
from .exceptions import ZohoAPIError, ZohoRateLimitError

CRM_MODULES = Literal["Leads", "Contacts"]
CRM_RECORD_BATCH_SIZE = 100
CRM_MAX_PER_PAGE = 200
# Zoho search returns at most this many records per criteria (page * per_page).
CRM_SEARCH_MAX_RECORDS = 2000


class CRMAPI:
    def __init__(self, settings: ZohoSettings, tokens: TokenManager, client: httpx.Client) -> None:
        self._settings = settings
        self._tokens = tokens
        self._client = client

    def upsert_records(
        self,
        module: CRM_MODULES,
        records: list[dict[str, Any]],
        *,
        duplicate_check_fields: list[str],
    ) -> list[dict[str, Any]]:
        """Insert new records or update the existing record matched on ``duplicate_check_fields``.

        Scopes: ``ZohoCRM.modules.<module>.CREATE`` and ``ZohoCRM.modules.<module>.WRITE``.
        """
        if len(records) > CRM_RECORD_BATCH_SIZE:
            raise ValueError(f"Zoho CRM accepts at most {CRM_RECORD_BATCH_SIZE} records per request")
        if not records:
            return []

        payload = self.upsert(module, {"data": records, "duplicate_check_fields": duplicate_check_fields})
        results = payload.get("data")
        if not isinstance(results, list) or len(results) != len(records):
            raise ZohoAPIError(
                "Zoho CRM response did not contain one result per submitted record",
                uri=f"/crm/v8/{module}/upsert",
                payload=payload,
            )
        return [self._record_result(result) for result in results]

    def get_records(
        self,
        module: CRM_MODULES,
        *,
        fields: str,
        page: int | None = None,
        per_page: int | None = None,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        """Return the Zoho CRM list-records response for the requested fields.

        Scope: ``ZohoCRM.modules.<module>.READ``.
        """
        if per_page is not None and not 1 <= per_page <= CRM_MAX_PER_PAGE:
            raise ValueError(f"per_page must be between 1 and {CRM_MAX_PER_PAGE}")
        params = _query(fields=fields, page=page, per_page=per_page, page_token=page_token)
        return self._request("GET", module, params=params)

    def search_records(
        self,
        module: CRM_MODULES,
        *,
        criteria: str,
        fields: str,
        page: int | None = None,
        per_page: int | None = None,
    ) -> dict[str, Any]:
        """Return the Zoho CRM search response for ``criteria`` (Zoho caps a search at 2000 records).

        Scope: ``ZohoCRM.modules.<module>.READ``.
        """
        if per_page is not None and not 1 <= per_page <= CRM_MAX_PER_PAGE:
            raise ValueError(f"per_page must be between 1 and {CRM_MAX_PER_PAGE}")
        params = _query(criteria=criteria, fields=fields, page=page, per_page=per_page)
        return self._request("GET", f"{module}/search", params=params)

    def upsert(self, module: CRM_MODULES, payload: dict[str, Any]) -> dict[str, Any]:
        """Forward an upsert payload and preserve Zoho's response envelope."""
        records = payload.get("data")
        if isinstance(records, list) and len(records) > CRM_RECORD_BATCH_SIZE:
            raise ValueError(f"Zoho CRM accepts at most {CRM_RECORD_BATCH_SIZE} records per request")
        return self._request("POST", f"{module}/upsert", body=payload)

    def _request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._settings.crm_api_base_url}/crm/v8/{path}"
        refreshed = False
        while True:
            headers = {"Authorization": f"Zoho-oauthtoken {self._tokens.get_access_token()}"}
            try:
                response = self._client.request(method, url, params=params, json=body, headers=headers)
            except httpx.HTTPError as exc:
                raise ZohoAPIError(f"Zoho CRM request failed: {exc}", uri=url) from exc

            if response.status_code == 401 and not refreshed:
                refreshed = True
                self._tokens.invalidate()
                continue
            if response.status_code == 429:
                raise ZohoRateLimitError("Zoho CRM API rate limit hit", http_status=429, uri=url)
            if response.status_code == 204:
                # Zoho answers an empty list or search result with 204 No Content.
                return {"data": [], "info": {"count": 0, "more_records": False}}

            try:
                payload = response.json()
            except ValueError as exc:
                raise ZohoAPIError(
                    f"Non-JSON response from Zoho CRM (HTTP {response.status_code})",
                    http_status=response.status_code,
                    uri=url,
                ) from exc
            if response.status_code >= 400:
                details = payload if isinstance(payload, dict) else {}
                raise ZohoAPIError(
                    str(details.get("message") or details.get("code") or "Zoho CRM API error"),
                    code=details.get("code"),
                    http_status=response.status_code,
                    uri=url,
                    payload=payload,
                )
            if not isinstance(payload, dict):
                raise ZohoAPIError("Unexpected non-object JSON from Zoho CRM", http_status=response.status_code, uri=url)
            return payload

    @staticmethod
    def _record_result(result: Any) -> dict[str, Any]:
        if not isinstance(result, dict):
            return {"status": "failed", "error": "Invalid Zoho CRM record response"}

        details = result.get("details")
        details = details if isinstance(details, dict) else {}
        status = str(result.get("status", "")).lower()
        outcome: dict[str, Any] = {
            "status": "success" if status == "success" else "failed",
            "code": result.get("code"),
            "message": result.get("message"),
        }
        if result.get("action"):
            outcome["action"] = result["action"]
        if details.get("id") is not None:
            outcome["id"] = str(details["id"])
        if status != "success":
            outcome["error"] = result.get("message") or result.get("code") or "Zoho CRM rejected the record"
        return outcome

def _query(**params: Any) -> dict[str, str]:
    return {key: str(value) for key, value in params.items() if value is not None}
