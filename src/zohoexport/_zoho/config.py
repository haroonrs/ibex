"""Settings loaded from the environment / ``.env``.

Every value can be supplied as an environment variable prefixed with
``ZOHO_`` (e.g. ``ZOHO_CLIENT_ID``). A ``.env`` file in the working directory
is read automatically; explicit environment variables win over it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .exceptions import ZohoConfigError

Region = Literal["us", "eu", "in", "au", "jp", "uk", "ca", "sa", "cn"]

# Zoho hosts every product per data centre. The accounts host issues OAuth
# tokens; the campaigns host serves the Campaigns API. Source of truth for the
# accounts side is https://accounts.zoho.com/oauth/serverinfo.
REGION_HOSTS: dict[str, tuple[str, str]] = {
    "us": ("https://accounts.zoho.com", "https://campaigns.zoho.com"),
    "eu": ("https://accounts.zoho.eu", "https://campaigns.zoho.eu"),
    "in": ("https://accounts.zoho.in", "https://campaigns.zoho.in"),
    "au": ("https://accounts.zoho.com.au", "https://campaigns.zoho.com.au"),
    "jp": ("https://accounts.zoho.jp", "https://campaigns.zoho.jp"),
    "uk": ("https://accounts.zoho.uk", "https://campaigns.zoho.uk"),
    "ca": ("https://accounts.zohocloud.ca", "https://campaigns.zohocloud.ca"),
    "sa": ("https://accounts.zoho.sa", "https://campaigns.zoho.sa"),
    "cn": ("https://accounts.zoho.com.cn", "https://campaigns.zoho.com.cn"),
}

CRM_API_HOSTS: dict[str, str] = {
    "us": "https://www.zohoapis.com",
    "eu": "https://www.zohoapis.eu",
    "in": "https://www.zohoapis.in",
    "au": "https://www.zohoapis.com.au",
    "jp": "https://www.zohoapis.jp",
    "uk": "https://www.zohoapis.eu",
    "ca": "https://www.zohoapis.ca",
    "sa": "https://www.zohoapis.sa",
    "cn": "https://www.zohoapis.com.cn",
}


class ZohoSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ZOHO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # OAuth client registered at https://api-console.zoho.com (a "Self Client"
    # is the simplest fit for server-to-server use).
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")

    # Long-lived refresh token obtained once via Zoho's grant-code exchange.
    refresh_token: SecretStr | None = None

    # Optional static access token. If set, it is used as-is and never
    # refreshed - handy for one-off scripts and tests, not for production.
    access_token: SecretStr | None = None

    # Data centre the Zoho org lives in. Overridable host-by-host below.
    region: Region = "us"
    accounts_url: str | None = None
    campaigns_url: str | None = None
    crm_api_url: str | None = None

    # Orgs on Zoho's newer "topic management" must pass ``topicId`` when
    # creating a campaign. Set once here instead of on every call.
    default_topic_id: str | None = None

    # HTTP behaviour
    timeout_seconds: float = 30.0
    max_retries: int = Field(default=2, ge=0)

    # Persist the access token across process restarts so we don't burn
    # Zoho's quota of 10 token refreshes per 10 minutes on every boot.
    token_cache_file: Path | None = None

    @property
    def accounts_base_url(self) -> str:
        return (self.accounts_url or REGION_HOSTS[self.region][0]).rstrip("/")

    @property
    def campaigns_base_url(self) -> str:
        return (self.campaigns_url or REGION_HOSTS[self.region][1]).rstrip("/")

    @property
    def api_base_url(self) -> str:
        return f"{self.campaigns_base_url}/api/v1.1"

    @property
    def crm_api_base_url(self) -> str:
        return (self.crm_api_url or CRM_API_HOSTS[self.region]).rstrip("/")

    @model_validator(mode="after")
    def _check_credentials(self) -> ZohoSettings:
        if self.access_token:
            return self
        refresh = self.refresh_token.get_secret_value() if self.refresh_token else ""
        missing = [
            name
            for name, value in (
                ("ZOHO_CLIENT_ID", self.client_id),
                ("ZOHO_CLIENT_SECRET", self.client_secret.get_secret_value()),
                ("ZOHO_REFRESH_TOKEN", refresh),
            )
            if not value
        ]
        if missing:
            raise ZohoConfigError(
                "Missing Zoho credentials: "
                + ", ".join(missing)
                + ". Provide them in .env / the environment, or set ZOHO_ACCESS_TOKEN for a static token."
            )
        return self
