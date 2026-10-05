"""Private Zoho CRM v8 record upsert API."""

from __future__ import annotations

from typing import Any, Literal

import httpx

from .auth import TokenManager
from .config import ZohoSettings
from .exceptions import ZohoAPIError, ZohoRateLimitError

CRM_MODULES = Literal["Leads"]
CRM_RECORD_BATCH_SIZE = 100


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

        url = f"{self._settings.crm_api_base_url}/crm/v8/{module}/upsert"
        body = {"data": records, "duplicate_check_fields": duplicate_check_fields}
        refreshed = False
        while True:
            headers = {"Authorization": f"Zoho-oauthtoken {self._tokens.get_access_token()}"}
            try:
                response = self._client.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                raise ZohoAPIError(f"Zoho CRM request failed: {exc}", uri=url) from exc

            if response.status_code == 401 and not refreshed:
                refreshed = True
                self._tokens.invalidate()
                continue
            if response.status_code == 429:
                raise ZohoRateLimitError("Zoho CRM API rate limit hit", http_status=429, uri=url)

            try:
                payload = response.json()
            except ValueError as exc:
                raise ZohoAPIError(
                    f"Non-JSON response from Zoho CRM (HTTP {response.status_code})",
                    http_status=response.status_code,
                    uri=url,
                ) from exc
            if response.status_code >= 400:
                raise ZohoAPIError(
                    str(payload.get("message") or payload.get("code") or "Zoho CRM API error"),
                    code=payload.get("code"),
                    http_status=response.status_code,
                    uri=url,
                    payload=payload,
                )

            results = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(results, list) or len(results) != len(records):
                raise ZohoAPIError(
                    "Zoho CRM response did not contain one result per submitted record",
                    http_status=response.status_code,
                    uri=url,
                    payload=payload,
                )
            return [self._record_result(result) for result in results]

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