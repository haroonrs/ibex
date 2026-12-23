"""Entry point: :class:`ZohoCampaignsClient`.

Typical use from another service::

    from ibex_api.modules.crm_zoho._zoho.client import ZohoCampaignsClient

    client = ZohoCampaignsClient()          # reads ZOHO_* from env / .env
    lists = client.lists.all()
    client.lists.subscribe(lists[0].listkey, "lead@example.com", first_name="Ada")
    campaigns = client.campaigns.recent()

One client per process is the intended pattern: it owns a connection pool and
the cached OAuth token. It is safe to share across threads.
"""

from __future__ import annotations

from typing import Self

import httpx

from .auth import TokenManager, TokenResponse, exchange_grant_code
from .campaigns import CampaignsAPI
from .config import ZohoSettings
from .crm import CRMAPI
from .http import ZohoHTTP
from .lists import ListsAPI


class ZohoCampaignsClient:
    def __init__(
        self,
        settings: ZohoSettings | None = None,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        """Build a client.

        ``settings`` defaults to :class:`ZohoSettings` loaded from the
        environment. ``http_client`` lets callers (and tests) inject a
        pre-configured ``httpx.Client`` - e.g. one with a mock transport.
        """
        self.settings = settings or ZohoSettings()
        self._own_http = http_client is None
        self._httpx = http_client or httpx.Client(timeout=self.settings.timeout_seconds)
        self.tokens = TokenManager(self.settings, http=self._httpx)
        self._transport = ZohoHTTP(self.settings, self.tokens, client=self._httpx)

        self.campaigns = CampaignsAPI(self._transport, default_topic_id=self.settings.default_topic_id)
        self.lists = ListsAPI(self._transport)
        self.crm = CRMAPI(self.settings, self.tokens, self._httpx)

    # -- auth helpers -------------------------------------------------------

    def access_token(self) -> str:
        """Current valid access token (refreshing if needed)."""
        return self.tokens.get_access_token()

    def exchange_grant_code(self, code: str, *, redirect_uri: str | None = None) -> TokenResponse:
        """One-time bootstrap: turn a grant code into a refresh token. See ``auth.exchange_grant_code``."""
        return exchange_grant_code(self.settings, code, redirect_uri=redirect_uri, http=self._httpx)

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        if self._own_http:
            self._httpx.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
