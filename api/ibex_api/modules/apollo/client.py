"""A thin client for the Apollo.io REST API (https://docs.apollo.io).

Only the calls the Apollo module needs. People search, lists and saved contacts
are free; ``bulk_match`` (revealing emails) costs Apollo credits, so it is only
called for people a person has picked.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_API_URL = "https://api.apollo.io/api/v1"
# Apollo's documented limits: bulk_match takes at most 10 people a call, and
# searches page through at most 100 results a page and 500 pages.
BULK_MATCH_SIZE = 10
MAX_PER_PAGE = 100
MAX_PAGE = 500


class ApolloError(Exception):
    """Apollo rejected a call or could not be reached."""

    def __init__(self, message: str, *, status: int = 502, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class ApolloNotConfigured(Exception):
    """APOLLO_API_KEY is not set."""


@dataclass(frozen=True)
class ApolloSettings:
    api_key: str
    api_url: str = DEFAULT_API_URL
    timeout_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> ApolloSettings:
        key = (os.environ.get("APOLLO_API_KEY") or "").strip()
        if not key:
            raise ApolloNotConfigured("APOLLO_API_KEY is not configured on the API")
        return cls(
            api_key=key,
            api_url=(os.environ.get("APOLLO_API_URL") or DEFAULT_API_URL).strip().rstrip("/"),
            timeout_seconds=float(os.environ.get("APOLLO_TIMEOUT_SECONDS") or 30),
        )


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300] or response.reason_phrase
    if isinstance(body, dict):
        details = body.get("error_details")
        if isinstance(details, dict) and details.get("message"):
            return str(details["message"])
        for key in ("error", "message", "error_message"):
            if body.get(key):
                return str(body[key])
    return response.text[:300]


class ApolloClient:
    def __init__(self, settings: ApolloSettings, *, http: httpx.Client | None = None) -> None:
        self.settings = settings
        self._http = http or httpx.Client(timeout=settings.timeout_seconds)

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"x-api-key": self.settings.api_key, "Cache-Control": "no-cache"}
        try:
            response = self._http.request(
                method, f"{self.settings.api_url}/{path}", headers=headers, **kwargs
            )
        except httpx.HTTPError as e:
            raise ApolloError(f"Apollo is unreachable: {e}") from e
        if response.status_code == 429:
            retry = response.headers.get("retry-after")
            retry_after = int(retry) if retry and retry.isdigit() else None
            wait = f" Try again in {retry_after} seconds." if retry_after else " Try again shortly."
            raise ApolloError(
                f"Apollo rate limit reached: {_error_message(response)}.{wait}",
                status=429,
                retry_after=retry_after,
            )
        if response.status_code in (401, 403):
            raise ApolloError(
                f"Apollo refused the API key (HTTP {response.status_code}): {_error_message(response)}"
            )
        if response.status_code >= 400:
            raise ApolloError(f"Apollo returned HTTP {response.status_code}: {_error_message(response)}")
        try:
            return response.json()
        except ValueError as e:
            raise ApolloError("Apollo returned a response that is not JSON") from e

    def search_people(self, filters: dict[str, Any], page: int, per_page: int) -> dict[str, Any]:
        """``POST mixed_people/api_search``. Free; returns no emails or phones,
        and last names are obscured. Filters go in the query string."""
        params: list[tuple[str, str | int]] = [("page", page), ("per_page", per_page)]
        for name, value in filters.items():
            if isinstance(value, list):
                params.extend((f"{name}[]", item) for item in value)
            elif value not in (None, ""):
                params.append((name, value))
        return self._request("POST", "mixed_people/api_search", params=params)

    def bulk_match(self, person_ids: list[str]) -> dict[str, Any]:
        """``POST people/bulk_match`` for up to 10 Apollo person ids. Costs credits.
        Personal emails and phone numbers are not requested (phones cost 8 more
        credits each and need a webhook)."""
        if not 0 < len(person_ids) <= BULK_MATCH_SIZE:
            raise ValueError(f"bulk_match takes 1 to {BULK_MATCH_SIZE} people")
        return self._request(
            "POST",
            "people/bulk_match",
            params={"reveal_personal_emails": "false", "reveal_phone_number": "false"},
            json={"details": [{"id": person_id} for person_id in person_ids]},
        )

    def contact_lists(self) -> list[dict[str, Any]]:
        """``GET labels``: the account's lists. Free."""
        result = self._request("GET", "labels")
        return result if isinstance(result, list) else []

    def search_contacts(
        self, label_ids: list[str], keywords: str | None, page: int, per_page: int
    ) -> dict[str, Any]:
        """``POST contacts/search``: contacts saved in the Apollo account. Free."""
        body: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "sort_by_field": "contact_updated_at",
            "sort_ascending": False,
        }
        if label_ids:
            body["contact_label_ids"] = label_ids
        if keywords:
            body["q_keywords"] = keywords
        return self._request("POST", "contacts/search", json=body)
